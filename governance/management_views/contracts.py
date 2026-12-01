from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    F,
    Max,
    Prefetch,
    Q,
    Sum,
)
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.text import format_lazy, slugify
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.exceptions import LifecyclePermissionDenied
from core.forms import person_label
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import format_date, format_money
from core.models import AuditEvent, CapabilityCode, OrganizationUnit
from core.module_access import current_availability
from core.navigation import navigation_read_required
from core.permissions import (
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    is_access_administrator,
    scope_queryset,
)
from core.review import reviewer_queryset
from core.unit_scope import scope_label
from governance.forms import (
    ContractAssignmentForm,
    ContractForm,
    ContractInstrumentForm,
    ContractObligationForm,
    ContractPerformanceReviewForm,
    FinancialEntryForm,
    WorkflowPreparerReassignForm,
)
from governance.management_views.common import (
    _action_capabilities,
    _check_action_unit,
    _error_message,
    _form_error_message,
    _limit_form_units,
    _page,
    _posted_reason,
    _posted_reassignment,
    _posted_reviewer,
    _workflow_actions,
    capabilities_required,
)
from governance.models import (
    Contract,
    ContractInstrument,
    ContractPerformanceReview,
    ContractRenewalDecision,
    ContractStatus,
    FinancialEntry,
    FinancialEntryType,
    GovernanceSettings,
    IndicatorMeasurement,
    InstrumentType,
    MeasurementState,
    ProcurementLot,
    RenewalState,
    Supplier,
    SupplierEvaluation,
    instruments_in_value_order,
)
from governance.services import planning_value
from governance.services.contracts import (
    CONTRACT_STEPS,
    PLANNED_DECISIONS,
    addendum_variation_warning,
    close_contract,
    close_contract_warnings,
    contract_budget_rows,
    contract_execution_items,
    contract_next_action,
    ensure_contract_open,
    filter_contracts,
    financial_warnings,
    last_close,
    notify_assignment,
    open_renewal_demands,
    recognized_by_review,
    renewal_planners,
    renewal_planning_request,
    reopen_contract,
    request_renewal_planning,
    scoped_suppliers,
    unlinked_settlement_warning,
    unrecognized_review_warning,
)
from governance.services.dashboard import (
    _with_contract_renewal_state,
)
from governance.services.export_registry import can_export
from governance.services.finance import (
    default_fiscal_year,
    early_execution_warning,
    mark_fully_reversed,
    payee_key,
)
from governance.services.institutional_risks import visible_risks as risks_visible_to
from governance.services.oversight import (
    approve_contract_review,
    contract_monitoring_snapshot,
    discard_contract_review,
    eligible_review_measurements,
    indicators_missing_review_measurement,
    reassign_contract_preparer,
    reassign_contract_review,
    return_contract_review,
    submit_contract_review,
    visible_contract_reviews,
)
from governance.services.planning_access import hidden_action_ids, visible_indicator_measurements_for_units
from work import flows
from work.project_services import lock_graph

CONTRACT_SORT_FIELDS = {"end": "current_end_date", "value": "current_value"}


def forbidden_contract_url(request: HttpRequest) -> str:
    match = request.resolver_match
    if match and match.route.startswith("manage/portfolio/contracts/<uuid:pk>/"):
        pk = match.kwargs["pk"]
        if scope_queryset(Contract.objects.all(), request.user).filter(pk=pk).exists():
            return reverse("management:contract-detail", args=[pk])
    return ""


@navigation_read_required("contracts")
def contract_list(request: HttpRequest) -> HttpResponse:
    today = timezone.localdate()
    renewal_settings = GovernanceSettings.load()
    queryset = _with_contract_renewal_state(
        scope_queryset(
            Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"), request.user
        ),
        today=today,
        settings=renewal_settings,
    )

    queryset, selected_filters = filter_contracts(queryset, request.user, request.GET, today=today)
    query, state, horizon, focus = (selected_filters[key] for key in ("query", "state", "horizon", "focus"))
    status_tabs = selected_filters["status_tabs"]
    contract_status = selected_filters["contract_status"]
    summary_value = queryset.aggregate(value=Sum("current_value"))["value"]
    queryset = apply_sort(queryset, request, CONTRACT_SORT_FIELDS)
    page = _page(request, queryset)
    focus_labels = {
        "active": gettext("active contracts"),
        "renewals": gettext("Contracts not closed"),
        "action-required": gettext("active contracts requiring renewal action"),
        "critical-action": gettext("critical contracts requiring action"),
    }
    horizon_labels = {
        "90": gettext("Expires within 90 days"),
        "180": gettext("Expires within 180 days"),
        "365": gettext("Expires within 365 days"),
        "expired-recent": gettext("Expired in the last 30 days"),
        "expired-older": gettext("Expired more than 30 days ago"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:contract-list"),
        total=page.paginator.count,
        filter_id="contract-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Number, object or supplier"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("active", gettext("Active contracts")),
                    ("action-required", gettext("Contracts requiring action")),
                    ("critical-action", gettext("Critical contracts requiring action")),
                ],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "state",
                gettext("Term and renewal"),
                state,
                RenewalState.choices,
                empty_label=gettext("All statuses"),
            ),
            choice_filter(
                "horizon",
                gettext("Term of validity"),
                horizon,
                [
                    ("90", gettext("Next 90 days")),
                    ("180", gettext("Next 180 days")),
                    ("365", gettext("Next 365 days")),
                    ("expired-recent", gettext("Expired in the last 30 days")),
                    ("expired-older", gettext("Expired more than 30 days ago")),
                ],
                empty_label=gettext("All expiry dates"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            focus_labels.get(focus),
            dict(RenewalState.choices).get(state),
            horizon_labels.get(horizon),
        ],
    )
    export_allowed = can_export(request.user, "CONTRACTS")
    statuses = dict(status_tabs["status_filter_choices"])
    export_status = ", ".join(
        statuses[value] for value in status_tabs["status_filter_values"] if value in statuses
    )
    export_count = (
        authorized_queryset(
            queryset,
            request.user,
            roles=action_capability_candidates(CapabilityCode.CONTRACTS_MANAGE, "export"),
        ).count()
        if export_allowed
        else 0
    )
    return render(
        request,
        "management/contract_list.html",
        {
            "page": page,
            "query": query,
            "state": state,
            "horizon": horizon,
            "focus": focus,
            "contract_status": contract_status,
            "filter_summary": summary_value,
            "filter_summary_label": gettext("Current value of the set"),
            "filter_summary_format": "currency",
            "has_filter_summary": bool(query or focus or state or horizon),
            "can_export": export_allowed and not status_tabs["status_filter_invalid"],
            "export_count": export_count,
            "export_scope_label": scope_label(request),
            "export_status_label": export_status or gettext("All statuses"),
            "awardable_lots": (
                planning_value.awardable_lots(request.user).select_related("procurement")
                if current_availability().route_enabled("management:planning-lot-command")
                else ()
            ),
            **status_tabs,
            **filters,
        },
        status=400 if status_tabs["status_filter_invalid"] else 200,
    )


def _require_open(contract) -> None:
    # Web pages answer 403 for a closed contract; the API answers 400 from the same rule.
    try:
        ensure_contract_open(contract)
    except ValidationError as exc:
        raise LifecyclePermissionDenied(exc.messages[0]) from exc


def _previous_renewal_addendum(contract):
    """Name the addendum that increased the current term, preserving later value-only changes."""
    if contract.renewal_decision != ContractRenewalDecision.UNDECIDED or not contract.current_end_date:
        return None
    # Match Contract.recalculate's term ordering, including undated instruments.
    dated = sorted(
        (item for item in contract.instruments.all() if item.end_date),
        key=lambda item: (
            item.instrument_type == InstrumentType.ADDENDUM,
            item.sequence,
            item.signed_at or item.start_date or date.min,
            item.created_at,
        ),
    )
    previous_end = renewal = None
    for item in dated:
        if (
            item.instrument_type == InstrumentType.ADDENDUM
            and previous_end is not None
            and item.end_date > previous_end
        ):
            renewal = item
        previous_end = item.end_date
    return renewal if renewal and renewal.end_date == contract.current_end_date else None


def _lot_for_contract(request: HttpRequest):
    """The open procurement lot a new contract is being created for (``?lot=``), if visible."""
    from governance import planning_value_models as value_models

    lot_pk = request.GET.get("lot", "").strip()
    # Without the planning modules the award page is unavailable: create a plain contract.
    if not lot_pk or not current_availability().route_enabled("management:planning-lot-command"):
        return None
    lots = planning_value.visible(request.user, value_models.ProcurementLot) | planning_value.awardable_lots(
        request.user
    )
    try:
        return (
            lots.distinct()
            .select_related("procurement__demand")
            .filter(state=value_models.ProcurementLot.State.OPEN, procurement__state="SELECTION")
            .get(pk=lot_pk)
        )
    except (ObjectDoesNotExist, ValidationError, ValueError):
        return None


def _can_award_with(user, lot, contract) -> bool:
    if not planning_value.awardable_lots(user).filter(pk=lot.pk).exists():
        try:
            planning_value.require(user, lot)
        except PermissionDenied:
            return False
    return planning_value.award_contracts(user, lot).filter(pk=contract.pk).exists()


@capabilities_required(CapabilityCode.CONTRACTS_MANAGE, action="create")
def contract_create(request: HttpRequest) -> HttpResponse:
    from governance.services.finance import _is_uuid

    lot = _lot_for_contract(request)
    initial = {}
    if lot:
        procurement = lot.procurement
        initial = {
            "unit": procurement.demand.unit_id,
            "year": timezone.localdate().year,
            "object": f"{procurement.title} — {lot.title}",
            # The procurement plan item is not the administrative process number this field asks for.
            "document_url": procurement.external_url,
        }
    saving = request.method == "POST"
    with transaction.atomic():
        if saving:
            lock_graph()
            supplier_id = request.POST.get("supplier", "").strip()
            if supplier_id and _is_uuid(supplier_id):
                Supplier.objects.select_for_update().filter(pk=supplier_id).first()
        form = ContractForm(request.POST or None, initial=initial, user=request.user)
        _limit_form_units(
            form,
            request.user,
            CapabilityCode.CONTRACTS_MANAGE,
            action="create",
        )
        if saving and form.is_valid():
            contract = form.save()
            if lot and _can_award_with(request.user, lot, contract):
                # Back to the award, with the new contract selected.
                messages.success(request, gettext("Contract created. The lot still needs to be awarded."))
                return redirect(
                    f"{reverse('management:planning-lot-command', args=[lot.pk, 'award'])}?contract={contract.pk}"
                )
            messages.success(request, gettext("Contract created."))
            if lot:
                messages.info(
                    request,
                    gettext("The lot award doesn't offer this contract: check its unit and your permissions."),
                )
            return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request,
        "management/contract_from_lot.html" if lot else "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New contract"),
            "submit_label": gettext_lazy("Save and return to lot award") if lot else None,
            "origin_lot": lot,
            "cancel_url": (
                reverse("management:planning-lot-command", args=[lot.pk, "award"])
                if lot
                else reverse("management:contract-list")
            ),
        },
    )


def _monitoring_changes(review):
    if not review.return_snapshot:
        return None  # This return predates the comparison.
    current = contract_monitoring_snapshot(review)
    changes = []
    for name, after in current.items():
        before = review.return_snapshot.get(name)
        if name not in review.return_snapshot or before == after:
            continue
        field = review._meta.get_field(name)
        if name in {"evidence_url", "measurements"}:
            changes.append({"label": field.verbose_name, "changed": True})
            continue
        if field.choices:
            labels = dict(field.flatchoices)
            before, after = labels.get(before, before), labels.get(after, after)
        elif name in {"period_start", "period_end"}:
            before, after = format_date(date.fromisoformat(before)), format_date(date.fromisoformat(after))
        elif name in {"gross_amount", "deduction_amount", "deduction_override_amount"}:
            before = format_money(Decimal(before)) if before is not None else None
            after = format_money(Decimal(after)) if after is not None else None
        changes.append({"label": field.verbose_name, "before": before, "after": after})
    return changes


@login_required
def contract_detail(request: HttpRequest, pk) -> HttpResponse:
    from governance.management_views.finance import contract_schedule_context

    visible_risks = risks_visible_to(request.user)
    contract = get_object_or_404(
        scope_queryset(
            Contract.objects.select_related("supplier", "unit", "renewal_evaluation").prefetch_related(
                "assignments__user",
                "instruments",
                Prefetch(
                    "financial_entries",
                    # Newest first; entries of one day keep the order they were recorded in.
                    queryset=FinancialEntry.objects.select_related(
                        "budget_item__action", "reversal_of"
                    ).order_by("-occurred_on", "-created_at"),
                ),
                "obligations",
                "indicators",
                Prefetch("risks", queryset=visible_risks),
            ),
            request.user,
        ),
        pk=pk,
    )
    can_view_supplier = scoped_suppliers(request.user).filter(pk=contract.supplier_id).exists()
    can_propose_need = planning_value.can_refer(request.user, contract, "source_contract")
    # Renewals repeat: only an open demand stands for the current one.
    renewal_demand = (
        planning_value.visible_demands(request.user)
        .filter(source_contract=contract)
        .exclude(state__in=["SATISFIED", "WITHDRAWN"])
        .first()
    )
    performance_reviews = list(
        visible_contract_reviews(
            # The related manager reuses the prefetched contract (weighted_attainment reads its indicators).
            contract.performance_reviews.select_related(
                "prepared_by",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
            ).prefetch_related("measurements__indicator"),
            request.user,
            {str(contract.unit_id)},
        )
    )
    _attach_contract_review_workflows(request.user, performance_reviews)
    ledger = list(contract.financial_entries.all())
    from governance.services.financial_access import can_write_entry

    for entry in ledger:
        entry.can_update_financial = can_write_entry(request.user, entry, "update")
        entry.can_reverse_financial = can_write_entry(request.user, entry, "create")
    recognized = recognized_by_review(ledger)
    mark_fully_reversed(ledger)
    for review in performance_reviews:
        review.unrecognized = max(review.accepted_amount - recognized.get(review.pk, Decimal("0")), 0)
        review.needs_attention = (
            not contract.is_closed
            and review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED, MeasurementState.REVIEW}
        ) or (
            review.state == MeasurementState.APPROVED
            and review.recommendation != "REJECT"
            and review.unrecognized > 0
        )
    monitoring_attention = _contract_monitoring_attention(request.user, contract, performance_reviews)
    returned_monitoring = next(
        (row for row in monitoring_attention["mine"] if row["state"] == MeasurementState.RETURNED), None
    )
    focused_review = next(
        (review for review in performance_reviews if str(review.pk) == request.GET.get("monitoring")), None
    )
    open_obligations = [
        item for item in contract.obligations.all() if item.status in {"PENDING", "NONCOMPLIANT"}
    ]
    next_obligation = min(
        (item for item in open_obligations if item.due_date),
        key=lambda item: item.due_date,
        default=None,
    )
    next_action = contract_next_action(contract, request.user)
    primary_monitoring = None
    # Renewal, closure and record-quality steps keep precedence over routine monitoring.
    if (
        next_action["action"] == gettext("Monitor obligations, measurements and payments")
        and monitoring_attention["mine"]
    ):
        first = monitoring_attention["mine"][0]
        if not focused_review or focused_review.pk != first["id"]:
            next_action.update(
                action=first["action"], action_url=first["url"], responsible=first["responsible"]
            )
        primary_monitoring = first
    if returned_monitoring is primary_monitoring:
        returned_monitoring = None
    # Each instrument restates the global value: show what it changed from the previous one.
    previous = current_addendum = original_instrument = None
    today = timezone.localdate()
    for item in instruments_in_value_order(contract.instruments.all()):
        if item.instrument_type == InstrumentType.ORIGINAL:
            original_instrument = item
        elif item.instrument_type == InstrumentType.ADDENDUM and (
            not item.start_date or item.start_date <= today
        ):
            current_addendum = item
        item.value_delta = None
        if item.value is not None:
            if previous is not None:
                item.previous_value, item.value_delta = previous, item.value - previous
            previous = item.value
    supplier_evaluations = list(
        scope_queryset(SupplierEvaluation.objects.filter(contract=contract), request.user).order_by(
            "-period_end"
        )[:11]
    )
    from work.flows import running_run  # the next action's rule for an undecided renewal

    # Inherited read shows child-unit contracts; writing needs the action in their unit.
    can_edit = has_action_capability(
        request.user, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(contract.unit_id)
    )
    return render(
        request,
        "management/contract_detail.html",
        {
            "contract": contract,
            "ledger": ledger,
            "budget_rows": contract_budget_rows(contract),
            "hidden_action_ids": hidden_action_ids(request.user),
            "can_edit": can_edit,
            "can_export_financial_pdf": has_action_capability(
                request.user, CapabilityCode.CONTRACTS_MANAGE, "export", unit_id=str(contract.unit_id)
            ),
            # Closed contracts are read-only, apart from settling their ledger.
            "can_create_records": not contract.is_closed
            and has_action_capability(
                request.user, CapabilityCode.CONTRACTS_INSPECT, "create", unit_id=str(contract.unit_id)
            ),
            "can_update_records": not contract.is_closed
            and has_action_capability(
                request.user, CapabilityCode.CONTRACTS_INSPECT, "update", unit_id=str(contract.unit_id)
            ),
            "can_settle_financial": has_action_capability(
                request.user, CapabilityCode.FINANCIAL_EXECUTE, "create", unit_id=str(contract.unit_id)
            ),
            "can_record_financial": any(
                has_action_capability(request.user, role, "create", unit_id=str(contract.unit_id))
                for role in FINANCIAL_WRITE_ROLES
            ),
            "can_update_financial": any(
                has_action_capability(request.user, role, "update", unit_id=str(contract.unit_id))
                for role in FINANCIAL_WRITE_ROLES
            ),
            "schedule": contract_schedule_context(request, contract),
            "supplier_evaluations": supplier_evaluations[:10],
            "more_supplier_evaluations": len(supplier_evaluations) > 10,
            "performance_reviews": performance_reviews,
            "focused_review": focused_review,
            "next_obligation": next_obligation,
            "overdue_obligations": sum(item.is_overdue for item in open_obligations),
            "returned_monitoring": returned_monitoring,
            "latest_approved_monitoring": max(
                (
                    item
                    for item in performance_reviews
                    if item.approved_at and item.state == MeasurementState.APPROVED
                ),
                key=lambda item: item.approved_at,
                default=None,
            ),
            "original_instrument": original_instrument,
            "current_addendum": current_addendum,
            "current_responsible": [item for item in contract.assignments.all() if item.is_current()],
            "monitoring_changes": _monitoring_changes(focused_review)
            if focused_review
            and focused_review.workflow["can_decide"]
            and focused_review.returned_at
            and focused_review.submitted_at
            and focused_review.submitted_at > focused_review.returned_at
            else None,
            "closing_event": last_close(contract) if contract.is_closed and can_edit else None,
            "pending_performance_reviews": [item for item in performance_reviews if item.needs_attention],
            "historical_performance_reviews": [
                item for item in performance_reviews if not item.needs_attention
            ],
            "next_action": next_action,
            "monitoring_attention": monitoring_attention,
            "primary_monitoring": primary_monitoring,
            "other_monitoring": [
                row
                for row in monitoring_attention["mine"]
                if row not in (primary_monitoring, returned_monitoring)
            ],
            # The decision belongs to its window, until it is recorded.
            "renewal_decision_due": contract.renewal_state in {RenewalState.START, RenewalState.URGENT},
            # The demand for the renewal (or the new procurement) stays open after the decision.
            "renewal_demand_due": contract.renewal_state
            in {RenewalState.START, RenewalState.URGENT, RenewalState.RENEWING, RenewalState.NEW_PROCUREMENT},
            # The flow card sits by the next action only when the flow is a live matter.
            "renewal_flow_first": contract.renewal_state
            in {RenewalState.START, RenewalState.URGENT, RenewalState.RENEWING}
            or flows.has_run("contract-renewal", contract.pk),
            "workflow_steps": CONTRACT_STEPS,
            "can_view_supplier": can_view_supplier,
            "can_prepare_publication": (
                has_action_capability(
                    request.user, CapabilityCode.PUBLICATIONS_PREPARE, "create", unit_id=str(contract.unit_id)
                )
                or has_action_capability(
                    request.user, CapabilityCode.PUBLICATIONS_PREPARE, "update", unit_id=str(contract.unit_id)
                )
            ),
            "can_view_renewal_evaluation": bool(contract.renewal_evaluation_id)
            and authorized_queryset(
                SupplierEvaluation.objects.filter(pk=contract.renewal_evaluation_id), request.user
            ).exists(),
            "can_propose_need": can_propose_need,
            "renewal_demand": renewal_demand,
            # Without planning access the contract manager asks the unit's planners instead.
            "renewal_planners": [person_label(user) for user in renewal_planners(contract)]
            if not (can_propose_need or renewal_demand or contract.is_closed)
            # The demand asked for is a renewal or a new procurement: the decision comes first (R5-FIN-02).
            and contract.renewal_decision in PLANNED_DECISIONS
            and has_action_capability(
                request.user, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(contract.unit_id)
            )
            # The demand may exist where this reader cannot see it: asking for it again is moot.
            and not open_renewal_demands(contract).exists()
            # Asked already for this term: the planners have it, and the next action says when.
            and renewal_planning_request(contract) is None
            else [],
            # After a "new procurement" decision the demand is for the replacement, not a renewal.
            "new_procurement": contract.renewal_decision == ContractRenewalDecision.NEW_PROCUREMENT,
            # A renewal start typed without the Renew decision still waits for it (R5-FIN-04).
            "renewal_undecided": contract.renewal_state == RenewalState.RENEWING
            and contract.renewal_decision != ContractRenewalDecision.RENEW
            and running_run("contract-renewal", contract.pk) is None,
            # An addendum already extended this term and reset the decision for the next cycle:
            # say so, lest "not decided" read as if the last renewal had been lost.
            "previous_renewal_addendum": _previous_renewal_addendum(contract),
            # Not renewing: the renewal flow does not apply (R5-FIN-04).
            "renewal_declined": contract.renewal_decision
            in {ContractRenewalDecision.NEW_PROCUREMENT, ContractRenewalDecision.WILL_NOT_RENEW},
            # The lots awarded to this contract belong to its record, with or without planning access.
            "procurement_lots": ProcurementLot.objects.filter(contract=contract).select_related(
                "procurement"
            ),
            "readable_lot_ids": set(
                planning_value.visible(request.user, ProcurementLot)
                .filter(contract=contract)
                .values_list("pk", flat=True)
            ),
            "close_warnings": close_contract_warnings(contract) if not contract.is_closed else [],
            "financial_warnings": financial_consistency_warnings(contract),
            "is_expired": contract.renewal_state == RenewalState.EXPIRED,
            "close_targets": [(ContractStatus.CLOSED, gettext("Close contract"), True)],
            "close_url": reverse("management:contract-close", args=[contract.pk]),
            "reopen_targets": [(ContractStatus.NORMAL, gettext("Reopen"), True)],
            "reopen_url": reverse("management:contract-reopen", args=[contract.pk]),
        },
    )


@capabilities_required(CapabilityCode.CONTRACTS_MANAGE, action="update")
def contract_edit(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_action_unit(
        request.user,
        contract.unit_id,
        "update",
        CapabilityCode.CONTRACTS_MANAGE,
    )
    if contract.is_closed and request.method != "POST":
        # A lifecycle lock, not missing access: send the manager to the read-only record,
        # where reopening with a reason is offered, instead of a bare 403.
        # A POST keeps the refusal (and its rollback) the service rule gives it.
        messages.warning(request, gettext("A closed contract is read-only; reopen it to make changes."))
        return redirect("management:contract-detail", pk=contract.pk)
    _require_open(contract)
    with transaction.atomic():
        previous_decision = contract.renewal_decision
        if request.method == "POST":
            # Lock, then re-read: the form saves every column, so it binds to the row a close or an
            # addendum committed while this request waited, not to the one loaded above.
            lock_graph()
            contract = Contract.objects.select_for_update().get(pk=contract.pk)
            previous_decision = contract.renewal_decision
            _check_action_unit(request.user, contract.unit_id, "update", CapabilityCode.CONTRACTS_MANAGE)
            _require_open(contract)
        form = ContractForm(request.POST or None, instance=contract, user=request.user)
        _limit_form_units(
            form,
            request.user,
            CapabilityCode.CONTRACTS_MANAGE,
            action="update",
        )
        if request.method == "POST" and form.is_valid():
            contract = form.save()
            if (
                contract.renewal_decision
                in {ContractRenewalDecision.WILL_NOT_RENEW, ContractRenewalDecision.NEW_PROCUREMENT}
                and contract.renewal_decision != previous_decision
            ):
                flows.cancel_for_subject(
                    "contract-renewal",
                    contract.pk,
                    actor=request.user,
                    reason=gettext("Renewal decision changed to not renew."),
                )
            messages.success(request, gettext("Contract up-to-date."))
            return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Edit {value0}"), value0=f"{contract.display_number}"),
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
        },
    )


@capabilities_required(CapabilityCode.CONTRACTS_MANAGE, action="update")
@require_POST
def contract_close(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_action_unit(request.user, contract.unit_id, "update", CapabilityCode.CONTRACTS_MANAGE)
    try:
        close_contract(
            actor=request.user,
            contract=contract,
            reason=_posted_reason(request),
            objectives=request.POST.get("final_objectives", ""),
            lessons_learned=request.POST.get("final_lessons_learned", ""),
            report_url=request.POST.get("final_report_url", ""),
        )
        messages.success(request, gettext("Contract closed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:contract-detail", pk=contract.pk)


@capabilities_required(CapabilityCode.CONTRACTS_MANAGE, action="update")
@require_POST
def contract_renewal_request(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(scope_queryset(Contract.objects.all(), request.user), pk=pk)
    try:
        planners = request_renewal_planning(contract, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(
            request,
            (
                gettext("New procurement planning requested from: {value0}.")
                if contract.renewal_decision == ContractRenewalDecision.NEW_PROCUREMENT
                else gettext("Renewal planning requested from: {value0}.")
            ).format(value0=", ".join(person_label(user) for user in planners)),
        )
    return redirect("management:contract-detail", pk=contract.pk)


@capabilities_required(CapabilityCode.CONTRACTS_MANAGE, action="update")
@require_POST
def contract_reopen(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_action_unit(request.user, contract.unit_id, "update", CapabilityCode.CONTRACTS_MANAGE)
    try:
        reopen_contract(actor=request.user, contract=contract, reason=_posted_reason(request))
        messages.success(request, gettext("Contract reopened."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:contract-detail", pk=contract.pk)


@login_required
@require_POST
def contract_financial_pdf(request: HttpRequest, pk) -> HttpResponse:
    # Per-contract report owned by contracts-register, deliberately not gated on
    # exports-contracts (bulk exports, off in the initial release).
    # ponytail: renders synchronously and unbounded; move to the export pipeline if ledgers grow large.
    from governance.services.contract_report import render_contract_financial_pdf

    contract = get_object_or_404(
        scope_queryset(Contract.objects.select_related("supplier", "unit"), request.user),
        pk=pk,
    )
    if not has_action_capability(
        request.user, CapabilityCode.CONTRACTS_MANAGE, "export", unit_id=str(contract.unit_id)
    ):
        raise PermissionDenied

    raw_number = (
        f"{contract.number}-{contract.year}" if contract.number and contract.year else contract.number
    )
    number = slugify(raw_number.replace("/", "-")) or str(contract.pk)
    filename = f"govtic-contract-{number}-financial.pdf"
    response = HttpResponse(render_contract_financial_pdf(contract), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(True, filename)
    response["Cache-Control"] = "private, no-store"
    AuditEvent.append(
        action="DOWNLOAD",
        object_type=contract._meta.label_lower,
        object_id=str(contract.pk),
        actor=request.user,
        request_id=getattr(request, "request_id", None),
        metadata={"resource": "CONTRACT_FINANCIAL_REPORT", "format": "PDF", "filename": filename},
    )
    return response


def _contract_child(
    request,
    pk,
    form_class,
    label: str,
    child_pk=None,
    *,
    initial=None,
    after_save=None,
    capabilities=(CapabilityCode.CONTRACTS_INSPECT,),
    form_kwargs=None,
):
    contract = get_object_or_404(Contract, pk=pk)
    action = "update" if child_pk else "create"
    _check_action_unit(request.user, contract.unit_id, action, *capabilities)
    model = form_class._meta.model
    # The ledger keeps settling a closed contract; FinancialEntry.clean() limits what it takes.
    if model is not FinancialEntry:
        _require_open(contract)
    child = get_object_or_404(model, pk=child_pk, contract=contract) if child_pk else model(contract=contract)
    if model is FinancialEntry and child_pk:
        from governance.services.financial_access import require_entry_permission

        require_entry_permission(request.user, child, "update")
    form = form_class(
        request.POST or None, instance=child, initial=None if child_pk else initial, **(form_kwargs or {})
    )
    if request.method == "POST" and form.is_valid():
        saved = None
        try:
            with transaction.atomic():
                lock_graph()
                # Re-read under the locks: a close or unit move committed while this request waited is seen.
                contract = Contract.objects.select_for_update().get(pk=contract.pk)
                _check_action_unit(request.user, contract.unit_id, action, *capabilities)
                if model is not FinancialEntry:
                    _require_open(contract)
                if child_pk:
                    form.instance = get_object_or_404(
                        model.objects.select_for_update(), pk=child_pk, contract=contract
                    )
                    if model is FinancialEntry:
                        from governance.services.financial_access import require_entry_permission

                        require_entry_permission(request.user, form.instance, "update")
                    form.full_clean()
                if form.is_valid():
                    child = form.save(commit=False)
                    child.contract = contract
                    child.full_clean()
                    child.save()
                    saved = child
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            if saved is not None:
                messages.success(
                    request,
                    gettext("Original instrument recorded.")
                    if model is ContractInstrument
                    and not child_pk
                    and saved.instrument_type == InstrumentType.ORIGINAL
                    else gettext("Record saved."),
                )
                for warning in after_save(contract, saved) if after_save else []:
                    messages.warning(request, warning)
                return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": (
                format_lazy(gettext_lazy("Edit {value0}"), value0=label.lower())
                if child_pk
                else format_lazy(gettext_lazy("Add {value0}"), value0=label.lower())
            ),
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
        },
    )


@capabilities_required(CapabilityCode.CONTRACTS_INSPECT)
def instrument_create(request: HttpRequest, pk, child_pk=None) -> HttpResponse:
    # The next action links here with ?instrument_type=ADDENDUM; anything that is not a type is ignored.
    requested = request.GET.get("instrument_type", "")
    if requested not in InstrumentType.values and not child_pk:
        # The first instrument of a contract is its original.
        has_original = ContractInstrument.objects.filter(
            contract_id=pk, instrument_type=InstrumentType.ORIGINAL
        ).exists()
        requested = "" if has_original else InstrumentType.ORIGINAL
    initial = {"instrument_type": requested} if requested else None
    if requested and not child_pk:
        # The next free sequence of that type (the original is always zero).
        latest = ContractInstrument.objects.filter(contract_id=pk, instrument_type=requested).aggregate(
            latest=Max("sequence")
        )["latest"]
        initial["sequence"] = 0 if requested == InstrumentType.ORIGINAL else (latest or 0) + 1
    return _contract_child(
        request, pk, ContractInstrumentForm, gettext("Instrument"), child_pk, initial=initial
    )


@capabilities_required(CapabilityCode.CONTRACTS_INSPECT)
def assignment_create(request: HttpRequest, pk, child_pk=None) -> HttpResponse:
    def designated(contract, assignment):
        if assignment.user_id:
            notify_assignment(assignment, request.user)
        return []

    return _contract_child(
        request, pk, ContractAssignmentForm, gettext("Responsible person"), child_pk, after_save=designated
    )


def _settlement_initial(request: HttpRequest, contract_pk) -> dict | None:
    """Prefill a recognized obligation from an approved monitoring record (``?review=``)."""
    review_pk = request.GET.get("review", "").strip()
    if not review_pk:
        return None
    contract = Contract.objects.filter(pk=contract_pk).only("unit_id").first()
    if contract is None:
        return None
    try:
        review = visible_contract_reviews(
            ContractPerformanceReview.objects.filter(contract=contract, state=MeasurementState.APPROVED),
            request.user,
            {str(contract.unit_id)},
        ).get(pk=review_pk)
    except (ContractPerformanceReview.DoesNotExist, ValidationError, ValueError):
        return None
    today = timezone.localdate()
    entries = contract.financial_entries.all()
    # Only what the monitoring accepted and the ledger has not yet recognized is left to record.
    pending = review.accepted_amount - recognized_by_review(entries.filter(performance_review=review)).get(
        review.pk, Decimal("0")
    )
    period = review.period_end.replace(day=1)
    # Suggest the credit the contract is already committed to; with several, the latest one not reversed in full.
    commitment = (
        entries.filter(entry_type=FinancialEntryType.COMMITMENT, appropriation__isnull=False)
        .annotate(reversed=Coalesce(Sum("reversals__amount"), Decimal("0")))
        .filter(amount__gt=F("reversed"))
        .order_by("-occurred_on", "-created_at")
        .first()
    )
    fiscal_year = (
        commitment.fiscal_year
        if commitment
        else default_fiscal_year(
            payee_key(contract.pk, None, None),
            today,
            FinancialEntryType.SETTLEMENT,
            amount=max(pending, Decimal("0")),
        )
    )
    items = list(contract_execution_items(contract, fiscal_year)[:2])
    return {
        "budget_item": items[0].pk if len(items) == 1 else None,
        "appropriation": commitment.appropriation_id if commitment else None,
        "entry_type": FinancialEntryType.SETTLEMENT,
        "performance_review": review.pk,
        "accrual_period": period,
        "amount": max(pending, Decimal("0")) or None,
        "occurred_on": today,
        "fiscal_year": fiscal_year,
        "notes": gettext(
            "Recognized from the approved execution monitoring of {value0}: gross {value1}, deduction {value2}."
        ).format(
            value0=review.period_label,
            value1=format_money(review.gross_amount),
            value2=format_money(review.deduction_amount),
        ),
    }


def financial_consistency_warnings(contract) -> list[str]:
    warnings = financial_warnings(
        contract.committed_amount, contract.settled_amount, contract.paid_amount, contract.available_balance
    )
    if warning := addendum_variation_warning(contract):
        warnings.append(warning)
    return warnings


# Financial permissions are independent of inspection and budget administration.
FINANCIAL_WRITE_ROLES = (CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)


def _financial_saved(contract, entry) -> list[str]:
    warnings = financial_consistency_warnings(contract)
    if entry.entry_type == FinancialEntryType.SETTLEMENT:
        # Either way round, the same month recognized twice is worth a look.
        check = unlinked_settlement_warning if entry.performance_review_id else unrecognized_review_warning
        if warning := check(contract.pk, entry.accrual_period):
            warnings.append(warning)
    if warning := early_execution_warning(entry):
        warnings.append(warning)
    return warnings


@capabilities_required(*FINANCIAL_WRITE_ROLES)
def financial_create(request: HttpRequest, pk, child_pk=None) -> HttpResponse:
    initial = None
    if not child_pk:
        contract = get_object_or_404(Contract, pk=pk)
        if has_action_capability(
            request.user, CapabilityCode.FINANCIAL_EXECUTE, "create", unit_id=str(contract.unit_id)
        ):
            initial = _settlement_initial(request, pk)
            if initial and request.method == "GET":
                if warning := unlinked_settlement_warning(pk, initial["accrual_period"]):
                    messages.warning(request, warning)
    if not child_pk and not initial and (original := request.GET.get("reversal_of", "").strip()):
        # "Reverse" on a ledger row: the form only offers this contract's entries.
        initial = {"entry_type": FinancialEntryType.REVERSAL, "reversal_of": original}
    return _contract_child(
        request,
        pk,
        FinancialEntryForm,
        gettext("Financial entry"),
        child_pk,
        initial=initial,
        after_save=_financial_saved,
        capabilities=FINANCIAL_WRITE_ROLES,
        form_kwargs={"user": request.user},
    )


@capabilities_required(CapabilityCode.CONTRACTS_INSPECT)
def obligation_create(request: HttpRequest, pk, child_pk=None) -> HttpResponse:
    return _contract_child(request, pk, ContractObligationForm, gettext("Obligation"), child_pk)


CONTRACT_WRITE_ROLES = (CapabilityCode.CONTRACTS_INSPECT,)


CONTRACT_REVIEW_ROLES = (CapabilityCode.CONTRACTS_INSPECT_REVIEW,)


def _contract_monitoring_attention(user, contract, reviews):
    """Use the same workflow permissions as the monitoring rows, including financial responsibility."""
    result = {"mine": [], "waiting": []}
    financial = has_action_capability(
        user, CapabilityCode.FINANCIAL_EXECUTE, "create", unit_id=str(contract.unit_id)
    )
    for review in sorted(
        reviews, key=lambda row: (row.state != MeasurementState.RETURNED, row.period_end, str(row.pk))
    ):
        if not review.needs_attention:
            continue
        url = (
            reverse("management:contract-detail", args=[contract.pk])
            + f"?monitoring={review.pk}#monitoring-decision"
        )
        if review.state == MeasurementState.APPROVED:
            action, responsible, can_act = (
                gettext("Record recognized obligation"),
                gettext("Financial operators of this unit"),
                financial,
            )
            if can_act:
                url = reverse("management:financial-create", args=[contract.pk]) + f"?review={review.pk}"
        elif review.state == MeasurementState.REVIEW:
            action, responsible, can_act = (
                gettext("Review execution monitoring"),
                person_label(review.reviewer),
                review.workflow["can_decide"],
            )
        else:
            action = (
                gettext("Correct returned monitoring record")
                if review.state == MeasurementState.RETURNED
                else gettext("Complete execution monitoring")
            )
            responsible, can_act = person_label(review.prepared_by), review.workflow["can_edit"]
            if can_act and review.state == MeasurementState.RETURNED:
                url = reverse("management:contract-review-edit", args=[contract.pk, review.pk])
        result["mine" if can_act else "waiting"].append(
            {
                "id": review.pk,
                "action": action,
                "responsible": responsible,
                "url": url,
                "period_start": review.period_start,
                "period_end": review.period_end,
                "status": review.get_state_display(),
                "state": review.state,
                "updated_at": review.updated_at,
                "reason": review.return_reason if review.state == MeasurementState.RETURNED else "",
            }
        )
    return result


def _attach_contract_review_workflows(user, reviews) -> None:
    writable_units: dict[object, bool] = {}
    for review in reviews:
        unit_id = review.contract.unit_id
        can_write = writable_units.setdefault(
            unit_id,
            any(
                has_action_capability(user, role, "update", unit_id=str(unit_id))
                for role in CONTRACT_WRITE_ROLES
            ),
        )
        review.workflow = _workflow_actions(
            user,
            state=review.state,
            reviewer=review.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=unit_id,
            can_edit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == user.pk
                and can_write
                and not review.contract.is_closed
            ),
            can_submit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == user.pk
                and can_write
                and not review.contract.is_closed
            ),
            exclude_user_ids={review.prepared_by_id},
            approval_action="approve",
        )
        if review.contract.is_closed:
            review.workflow.update(
                can_decide=False,
                can_approve=False,
                can_reassign=False,
                reviewer_choices=(),
            )
        if review.workflow["can_submit"] and not review.workflow["reviewer_choices"]:
            review.workflow.update(can_submit=False, no_reviewer=True)
        # The preparer of a draft or returned record can be handed over by whoever may reassign reviewers.
        review.workflow["can_reassign_preparer"] = bool(
            not review.contract.is_closed
            and review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
            and any(
                has_action_capability(user, role, "reassign", unit_id=str(unit_id))
                for role in CONTRACT_REVIEW_ROLES
            )
        )
        review.workflow["preparer_choices"] = (
            reviewer_queryset(roles=CONTRACT_WRITE_ROLES, unit_id=unit_id, action="update").exclude(
                pk=review.prepared_by_id
            )
            if review.workflow["can_reassign_preparer"]
            else ()
        )


CONTRACT_REVIEW_SORT_FIELDS = {
    "period": "period_start",
    "contract": ("contract__year", "contract__number"),
    "unit": "contract__unit__code",
    "status": "state",
}


@capabilities_required(*CONTRACT_WRITE_ROLES, *CONTRACT_REVIEW_ROLES)
def contract_review_list(request: HttpRequest) -> HttpResponse:
    visible_contracts = scope_queryset(
        Contract.objects.select_related("supplier", "unit"),
        request.user,
    )
    visible_unit_ids = {str(value) for value in visible_contracts.values_list("unit_id", flat=True)}
    reviews = visible_contract_reviews(
        ContractPerformanceReview.objects.filter(
            contract__in=visible_contracts,
        )
        .select_related(
            "contract__supplier",
            "contract__unit",
            "prepared_by",
            "reviewer",
            "submitted_by",
            "returned_by",
            "approved_by",
        )
        .prefetch_related("measurements__indicator"),
        request.user,
        visible_unit_ids,
    )

    selected_state = request.GET.get("state", "").strip()
    selected_unit = request.GET.get("unit", "").strip()
    selected_contract = request.GET.get("contract", "").strip()
    selected_month = request.GET.get("month", "").strip()
    mine_value = request.GET.get("mine")
    default_mine = not is_access_administrator(request.user)
    mine = default_mine if mine_value is None else mine_value == "1"

    if mine:
        reviews = reviews.filter(Q(prepared_by=request.user) | Q(reviewer=request.user))
    if filter_values(request.GET, "state", allowed=MeasurementState.values):
        reviews = reviews.filter(
            state__in=filter_values(request.GET, "state", allowed=MeasurementState.values)
        )
    else:
        selected_state = ""
    if filter_values(request.GET, "unit", allowed=visible_unit_ids):
        reviews = reviews.filter(
            contract__unit_id__in=filter_values(request.GET, "unit", allowed=visible_unit_ids)
        )
    else:
        selected_unit = ""
    selected_contracts = filter_values(
        request.GET, "contract", allowed=(str(pk) for pk in visible_contracts.values_list("pk", flat=True))
    )
    if selected_contracts:
        reviews = reviews.filter(contract_id__in=selected_contracts)
        selected_contract = selected_contracts[-1]
    else:
        selected_contract = ""
    month_match = re.fullmatch(r"(\d{4})-(\d{2})", selected_month)
    if month_match:
        year_num, month_num = int(month_match.group(1)), int(month_match.group(2))
        if 1 <= year_num <= 9999 and 1 <= month_num <= 12:
            # Records whose period overlaps the selected month.
            month_start = date(year_num, month_num, 1)
            month_end = date(year_num, month_num, calendar.monthrange(year_num, month_num)[1])
            reviews = reviews.filter(period_start__lte=month_end, period_end__gte=month_start)
        else:
            selected_month = ""
    else:
        selected_month = ""

    page = _page(request, apply_sort(reviews, request, CONTRACT_REVIEW_SORT_FIELDS))
    _attach_contract_review_workflows(request.user, page.object_list)
    eligible_contracts = (
        scope_queryset(
            visible_contracts,
            request.user,
            roles=_action_capabilities(CONTRACT_WRITE_ROLES, "create"),
        )
        .exclude(status=ContractStatus.CLOSED)
        .order_by("number", "year")
    )
    units = OrganizationUnit.objects.filter(
        pk__in=visible_contracts.values("unit_id"),
        active=True,
    ).order_by("code")
    return render(
        request,
        "management/contract_review_list.html",
        {
            "page": page,
            "contracts": visible_contracts.order_by("number", "year"),
            "eligible_contracts": eligible_contracts,
            "units": units,
            "state_choices": MeasurementState.choices,
            "selected_state": selected_state,
            "selected_unit": selected_unit,
            "selected_contract": selected_contract,
            "selected_month": selected_month,
            "mine": mine,
            "filtered": bool(selected_state or selected_unit or selected_contract or selected_month),
            # The scope parameters and the default "assigned to me" are not filters the reader chose.
            "clearable": bool(selected_state or selected_unit or selected_contract or selected_month)
            or mine != default_mine,
        },
    )


def _parsed_date(value: str):
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _check_review_editable(review, user) -> None:
    if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
        raise PermissionDenied(gettext("Only editable monitoring records can be changed."))
    if review.prepared_by_id != user.pk:
        raise PermissionDenied(gettext("Only those who prepared the monitoring record can change it."))


@capabilities_required(*CONTRACT_WRITE_ROLES)
def contract_review_edit(request: HttpRequest, pk, review_pk=None) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    action = "update" if review_pk else "create"
    _check_action_unit(
        request.user,
        contract.unit_id,
        action,
        *CONTRACT_WRITE_ROLES,
    )
    review = (
        get_object_or_404(
            visible_contract_reviews(
                ContractPerformanceReview.objects.filter(contract=contract),
                request.user,
                {str(contract.unit_id)},
            ),
            pk=review_pk,
        )
        if review_pk
        else None
    )
    _require_open(contract)
    if review:
        _check_review_editable(review, request.user)
    parameters = request.POST if request.method == "POST" else request.GET
    if "period_start" in parameters or "period_end" in parameters:
        period_start = _parsed_date(parameters.get("period_start"))
        period_end = _parsed_date(parameters.get("period_end"))
    elif review:
        period_start, period_end = review.period_start, review.period_end
    else:  # Default to the current calendar month.
        period_start = timezone.localdate().replace(day=1)
        period_end = (period_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    valid_period = bool(period_start and period_end and period_start <= period_end)
    reload_measurements = request.method == "POST" and request.POST.get("action") == "load_measurements"
    initial = {"period_start": period_start, "period_end": period_end}
    if reload_measurements:
        initial.update(
            {name: request.POST.get(name, "") for name in ContractPerformanceReviewForm.base_fields}
        )
        initial["measurements"] = request.POST.getlist("measurements")
    form = ContractPerformanceReviewForm(
        request.POST if request.method == "POST" and not reload_measurements else None,
        instance=review,
        initial=initial,
    )
    measurements_queryset = (
        eligible_review_measurements(contract, period_start, period_end, exclude_review=review)
        if valid_period
        else IndicatorMeasurement.objects.none()
    )
    form.fields["measurements"].queryset = visible_indicator_measurements_for_units(
        measurements_queryset,
        request.user,
        {str(contract.unit_id)},
    ).select_related("indicator")
    if request.method == "GET" and request.GET.get("measurement_options") == "1":
        if not valid_period:
            return JsonResponse({"error": gettext("Select a valid monitoring period.")}, status=400)
        return JsonResponse(
            {
                "options": [
                    {"value": str(item.pk), "label": str(item)}
                    for item in form.fields["measurements"].queryset
                ],
                "unmeasured_indicators": [
                    item.code
                    for item in indicators_missing_review_measurement(
                        contract, period_start, period_end, user=request.user
                    )
                ],
            }
        )
    if request.method == "POST" and not reload_measurements and form.is_valid():
        item = None
        try:
            with transaction.atomic():
                lock_graph()
                contract = Contract.objects.select_for_update().get(pk=contract.pk)
                _check_action_unit(request.user, contract.unit_id, action, *CONTRACT_WRITE_ROLES)
                _require_open(contract)
                if review:
                    # Re-read and validate again: the form saves every column, and a submit committed
                    # while this request waited must not be written back to a draft.
                    form.instance = get_object_or_404(
                        ContractPerformanceReview.objects.select_for_update(),
                        pk=review.pk,
                        contract=contract,
                    )
                    _check_review_editable(form.instance, request.user)
                    form.full_clean()
                if form.is_valid():
                    item = form.save(commit=False)
                    item.contract = contract
                    if review is None:
                        item.prepared_by = request.user
                    item.full_clean()
                    item.save()
                    form.save_m2m()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            if item is not None:
                messages.success(request, gettext("Monitoring record saved as draft."))
                return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request,
        "management/contract_monitoring_form.html",
        {
            "form": form,
            "title": gettext_lazy("Contract execution monitoring"),
            "submit_label": gettext_lazy("Save corrections")
            if review and review.state == MeasurementState.RETURNED
            else gettext_lazy("Save draft"),
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
            "review": review,
            "contract_review_form": True,
            "unmeasured_indicators": (
                indicators_missing_review_measurement(contract, period_start, period_end, user=request.user)
                if valid_period
                else []
            ),
            "deduction_rows": review.deduction_rows() if review else [],
            "navigation_review_label": (
                gettext("Monitoring {value0}").format(value0=review.period_label) if review else ""
            ),
        },
    )


def _contract_review_redirect(request: HttpRequest, review) -> HttpResponse:
    if request.POST.get("return_to") == "list":
        return redirect("management:contract-review-list")
    return redirect("management:contract-detail", pk=review.contract_id)


@capabilities_required(*CONTRACT_WRITE_ROLES, action="update")
@require_POST
def contract_review_submit(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(
        request.user,
        review.contract.unit_id,
        "update",
        *CONTRACT_WRITE_ROLES,
    )
    try:
        reviewer = _posted_reviewer(
            request,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        submit_contract_review(review, request.user, reviewer)
        messages.success(request, gettext("Monitoring record sent to the assigned reviewer."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return _contract_review_redirect(request, review)


@capabilities_required(CapabilityCode.CONTRACTS_INSPECT, action="delete")
@require_POST
def contract_review_delete(request: HttpRequest, pk) -> HttpResponse:
    """Like the API: the preparer discards a draft or returned record, with the grant at the contract's unit."""
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(request.user, review.contract.unit_id, "delete", CapabilityCode.CONTRACTS_INSPECT)
    _require_open(review.contract)
    try:
        discard_contract_review(review, request.user)
    except ValidationError as exc:
        if review.contract.refresh_from_db() or review.contract.is_closed:
            raise LifecyclePermissionDenied(exc.messages[0]) from exc
        messages.error(request, _error_message(exc))
        return redirect("management:contract-detail", pk=review.contract_id)
    messages.success(request, gettext("Monitoring record deleted."))
    return redirect("management:contract-detail", pk=review.contract_id)


@capabilities_required(*CONTRACT_REVIEW_ROLES, action="review")
@require_POST
def contract_review_return(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(
        request.user,
        review.contract.unit_id,
        "review",
        *CONTRACT_REVIEW_ROLES,
    )
    try:
        return_contract_review(review, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Monitoring record returned for correction."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return _contract_review_redirect(request, review)


@capabilities_required(*CONTRACT_REVIEW_ROLES, action="approve")
@require_POST
def contract_review_approve(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(
        request.user,
        review.contract.unit_id,
        "approve",
        *CONTRACT_REVIEW_ROLES,
    )
    try:
        approve_contract_review(review, request.user)
        messages.success(request, gettext("Monitoring record approved and calculation record frozen."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return _contract_review_redirect(request, review)


@login_required
@require_POST
def contract_review_reassign(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(
        request.user,
        review.contract.unit_id,
        "reassign",
        CapabilityCode.CONTRACTS_INSPECT_REVIEW,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        reassign_contract_review(review, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Monitoring record reviewer changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return _contract_review_redirect(request, review)


@login_required
@require_POST
def contract_review_reassign_preparer(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_action_unit(
        request.user,
        review.contract.unit_id,
        "reassign",
        CapabilityCode.CONTRACTS_INSPECT_REVIEW,
    )
    form = WorkflowPreparerReassignForm(
        request.POST,
        preparer_queryset=reviewer_queryset(
            roles=CONTRACT_WRITE_ROLES, unit_id=review.contract.unit_id, action="update"
        ),
    )
    try:
        if not form.is_valid():
            raise ValidationError(_form_error_message(form))
        reassign_contract_preparer(
            review, request.user, form.cleaned_data["preparer"], reason=form.cleaned_data["reason"]
        )
        messages.success(request, gettext("Monitoring record preparer changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return _contract_review_redirect(request, review)
