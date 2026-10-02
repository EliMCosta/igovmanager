from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext, pgettext_lazy

from core.issues import Issue
from core.localization import format_money
from core.models import AuditEvent, CapabilityCode, Notification, NotificationSeverity
from core.permissions import globally_scoped, has_action_capability, permitted_unit_ids
from core.review import notify, record_transition
from core.unit_scope import active_unit_scope, partition_query, remember_collection
from governance.models import (
    CONTRACT_EXPIRED_STATUS,
    Contract,
    ContractAssignmentRole,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    GovernanceSettings,
    MeasurementState,
    ObligationStatus,
    RenewalState,
    Supplier,
    contract_effective_status,
    contract_expired_q,
)
from governance.services.attention import RECENT_EXPIRY_DAYS, _with_contract_renewal_state


def suppliers_for_units(unit_ids, scope):
    queryset = Supplier.objects.all()
    if unit_ids is not None:
        queryset = queryset.filter(pk__in=Contract.objects.filter(unit_id__in=unit_ids).values("supplier_id"))
    if scope is not None:
        remember_collection(queryset, "contracts__unit_id", "supplier")
        queryset = queryset.filter(
            partition_query(scope, "contracts__unit_id", "supplier", scope.content)
        ).distinct()
    return queryset


def scoped_suppliers(user):
    # The supplier registry is common to every supplier reader; contract
    # inspectors see only the suppliers of the contracts they read.
    inspect = CapabilityCode.CONTRACTS_INSPECT
    if has_action_capability(user, CapabilityCode.SUPPLIERS_MANAGE, "read") or globally_scoped(
        user, capability=inspect
    ):
        unit_ids = None
    else:
        unit_ids = permitted_unit_ids(user, capability=inspect)
    return suppliers_for_units(unit_ids, active_unit_scope(user))


def contract_renewal_state(contract, settings=None, today=None) -> str:
    settings = settings or GovernanceSettings.load()
    today = today or timezone.localdate()
    if (
        contract.status == ContractStatus.CLOSED
        or contract.renewal_decision == ContractRenewalDecision.WILL_NOT_RENEW
    ):
        return RenewalState.NO_RENEWAL
    if not contract.current_end_date:
        return RenewalState.NO_DATE
    if contract.current_end_date < today:
        return RenewalState.EXPIRED
    if contract.renewal_decision == ContractRenewalDecision.NEW_PROCUREMENT:
        return RenewalState.NEW_PROCUREMENT
    if contract.renewal_decision == ContractRenewalDecision.RENEW or contract.renewal_started_at:
        return RenewalState.RENEWING
    days = (contract.current_end_date - today).days
    if days <= settings.urgent_renewal_days:
        return RenewalState.URGENT
    if days <= settings.start_renewal_days:
        return RenewalState.START
    return RenewalState.ON_TRACK


def financial_warnings(committed, settled, paid, balance) -> list[str]:
    """Breaks of the commitment, recognized obligation and payment order on one contract's totals."""
    warnings = []
    if settled > committed:
        warnings.append(gettext("Recognized obligations exceed the committed amount."))
    if paid > settled:
        warnings.append(gettext("Payments exceed the recognized obligations."))
    if balance is not None and balance < 0:
        warnings.append(gettext("Commitments exceed the contract value."))
    return warnings


def dashboard_summary(queryset=None) -> dict:
    source = Contract.objects.all() if queryset is None else queryset
    contracts = (
        list(source.select_related("supplier", "unit")) if hasattr(source, "select_related") else list(source)
    )
    settings = GovernanceSettings.load()
    today = timezone.localdate()
    states = {item.pk: contract_renewal_state(item, settings, today) for item in contracts}
    action_states = {
        RenewalState.START,
        RenewalState.URGENT,
        RenewalState.EXPIRED,
        RenewalState.NO_DATE,
    }
    return {
        "count": len(contracts),
        "current_value": sum((item.current_value or 0 for item in contracts), 0),
        "value_at_risk": sum(
            (item.current_value or 0) for item in contracts if states[item.pk] in action_states
        ),
        "expired": sum(states[item.pk] == RenewalState.EXPIRED for item in contracts),
        "action_required": sum(states[item.pk] in action_states for item in contracts),
        "quality_issues": sum(bool(item.quality_issues()) for item in contracts),
        "renewal_states": states,
    }


@transaction.atomic
def schedule_renewal_alerts() -> dict:
    today = timezone.localdate()
    settings = GovernanceSettings.load()
    created = 0
    contracts = _with_contract_renewal_state(
        Contract.objects.filter(active=True, current_end_date__isnull=False), today=today, settings=settings
    ).exclude(_dashboard_renewal_state=RenewalState.NO_RENEWAL)
    for contract in contracts.prefetch_related("assignments__user"):
        days = (contract.current_end_date - today).days
        crossed = sorted(value for value in settings.alert_days if 0 <= days <= value)
        milestone = crossed[0] if crossed else (0 if days < 0 else None)
        if milestone is None:
            continue
        recipients = {
            assignment.user
            for assignment in contract.assignments.current(today).filter(
                role__in=[
                    ContractAssignmentRole.MANAGER,
                    ContractAssignmentRole.INSPECTOR,
                    ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
                ],
                user__isnull=False,
            )
        }
        for recipient in recipients:
            dedup_key = (
                f"renewal:{contract.pk}:{contract.current_end_date.isoformat()}:{milestone}:{recipient.pk}"
            )
            existed = Notification.objects.filter(dedup_key=dedup_key).exists()
            notification = notify(
                recipient,
                key=dedup_key,
                title=(
                    format_lazy(
                        gettext_lazy("Contract {value0} expired {value1} days ago"),
                        value0=contract.display_number,
                        value1=abs(days),
                    )
                    if days < 0
                    else format_lazy(
                        gettext_lazy("Contract {value0} expires in {value1} days"),
                        value0=contract.display_number,
                        value1=days,
                    )
                ),
                message=contract.object,
                link=reverse("management:contract-detail", kwargs={"pk": contract.pk}),
                severity=NotificationSeverity.CRITICAL if days <= 90 else NotificationSeverity.WARNING,
            )
            created += int(notification is not None and not existed)
    return {"created": created, "date": today.isoformat()}


# Tab labels agree with the plural "contracts" noun in gendered languages.
CONTRACT_STATUS_TABS = [
    (ContractStatus.NORMAL, pgettext_lazy("contract status tab", "Active")),
    (CONTRACT_EXPIRED_STATUS, pgettext_lazy("contract status tab", "Expired, closure pending")),
    (ContractStatus.SUSPENDED, pgettext_lazy("contract status tab", "Suspended")),
    (ContractStatus.CLOSED, pgettext_lazy("contract status tab", "Closed")),
]


def filter_contracts(queryset, actor, params, *, today=None):
    """Shared contract-list/export filters over an already authorized queryset."""
    from datetime import timedelta

    from django.db.models import Q
    from django.http import QueryDict

    from core.list_filters import status_tabs_context
    from core.permissions import authorized_queryset
    from governance.models import Service
    from governance.services.dashboard import _critical_contracts_requiring_action

    if not isinstance(params, QueryDict):
        query_params = QueryDict(mutable=True)
        query_params.update(params)
        params = query_params
    today = today or timezone.localdate()
    queryset = _with_contract_renewal_state(queryset, today=today, settings=GovernanceSettings.load())
    query = params.get("q", "").strip()
    state = params.get("state", "").strip()
    horizon = params.get("horizon", "").strip()
    focus = params.get("focus", "").strip()
    status_tabs = status_tabs_context(
        params,
        parameter="status",
        choices=CONTRACT_STATUS_TABS,
        clear_url=reverse("management:contract-list"),
        all_label=pgettext("contract status tab", "All"),
        default=ContractStatus.NORMAL,
        conflicts={
            "focus": {
                "active": "",
                "renewals": "",
                "action-required": "",
                "critical-action": "",
            }
        },
    )
    contract_status = status_tabs["status_filter_selected"]
    if state not in {"", *RenewalState.values}:
        state = ""
    if horizon not in {"", "90", "180", "365", "expired-recent", "expired-older"}:
        horizon = ""
    if focus not in {"", "active", "renewals", "action-required", "critical-action"}:
        focus = ""
    if query:
        queryset = queryset.filter(
            Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)
        )
    if status_tabs["status_filter_invalid"]:
        queryset = queryset.none()
    elif contract_status:
        queryset = queryset.annotate(_effective_status=contract_effective_status(today)).filter(
            _effective_status=contract_status
        )
    if focus in {"active", "action-required", "critical-action"}:
        queryset = queryset.filter(active=True)
    if focus == "active":
        queryset = queryset.exclude(contract_expired_q(today))
    if focus == "action-required":
        queryset = queryset.filter(
            _dashboard_renewal_state__in=[
                RenewalState.START,
                RenewalState.URGENT,
                RenewalState.EXPIRED,
                RenewalState.NO_DATE,
            ]
        )
    elif focus == "critical-action":
        queryset = _critical_contracts_requiring_action(
            queryset,
            services=authorized_queryset(Service.objects.all(), actor),
        )
    recent_start = today - timedelta(days=RECENT_EXPIRY_DAYS)
    recently_expired = Q(current_end_date__gte=recent_start, current_end_date__lt=today)
    if focus == "renewals":
        queryset = queryset.filter(active=True)
        if state:
            queryset = queryset.exclude(recently_expired)
    if state:
        queryset = queryset.filter(_dashboard_renewal_state=state)
    if horizon == "expired-recent":
        queryset = queryset.filter(current_end_date__gte=recent_start, current_end_date__lt=today)
    elif horizon == "expired-older":
        queryset = queryset.filter(current_end_date__lt=recent_start)
    elif horizon:
        queryset = queryset.filter(
            current_end_date__gte=today,
            current_end_date__lte=today + timedelta(days=int(horizon)),
        )
    return queryset, {
        "query": query,
        "state": state,
        "horizon": horizon,
        "focus": focus,
        "status_tabs": status_tabs,
        "contract_status": contract_status,
    }


def close_contract_warnings(contract: Contract) -> list[Issue]:
    """Non-blocking warnings shown before closing a contract."""
    warnings: list[Issue] = []
    pending = contract.obligations.filter(status=ObligationStatus.PENDING).count()
    if pending:
        warnings.append(
            Issue(
                ngettext(
                    "There is {value0} pending obligation.",
                    "There are {value0} pending obligations.",
                    pending,
                ).format(value0=pending)
            )
        )
    open_reviews = contract.performance_reviews.exclude(
        state__in={MeasurementState.APPROVED, MeasurementState.CANCELLED}
    ).count()
    if open_reviews:
        warnings.append(
            Issue(
                ngettext(
                    "There is {value0} open monitoring record.",
                    "There are {value0} open monitoring records.",
                    open_reviews,
                ).format(value0=open_reviews)
            )
        )
    unsettled = contract.committed_amount - contract.paid_amount
    if unsettled > 0:
        warnings.append(
            Issue(gettext("There is an unsettled amount of {value0}.").format(value0=format_money(unsettled)))
        )
    return warnings


def ensure_contract_open(contract: Contract) -> None:
    """Closed contracts are read-only until reopened; only their ledger keeps settling (FinancialEntry.clean)."""
    if contract.is_closed:
        raise ValidationError(gettext("Closed contracts are read-only; reopen it to make changes."))


@transaction.atomic
def close_contract(
    *, actor, contract: Contract, reason: str, objectives: str, lessons_learned: str, report_url: str = ""
) -> Contract:
    contract = Contract.objects.select_for_update().get(pk=contract.pk)
    if not has_action_capability(
        actor, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(contract.unit_id)
    ):
        raise ValidationError(gettext("The user cannot manage contracts in this scope."))
    if contract.status == ContractStatus.CLOSED:
        raise ValidationError(gettext("The contract is already closed."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Please state the reason for closing the contract."))
    objectives, lessons_learned = objectives.strip(), lessons_learned.strip()
    if not objectives or not lessons_learned:
        raise ValidationError(
            gettext("The final report needs the achievement of objectives and the lessons learned.")
        )
    previous = contract.status
    previous_phase = contract.phase
    contract.status = ContractStatus.CLOSED
    contract.final_objectives = objectives
    contract.final_lessons_learned = lessons_learned
    contract.final_report_url = report_url.strip()
    contract.full_clean()
    contract.save()
    record_transition(
        contract,
        actor,
        "CLOSE",
        metadata={"from": previous, "previous_phase": previous_phase, "reason": reason},
    )
    from work.flows import cancel_for_subject

    cancel_for_subject("contract-renewal", contract.pk, actor=actor, reason=reason)
    return contract


@transaction.atomic
def reopen_contract(*, actor, contract: Contract, reason: str) -> Contract:
    contract = Contract.objects.select_for_update().get(pk=contract.pk)
    if not has_action_capability(
        actor, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(contract.unit_id)
    ):
        raise ValidationError(gettext("The user cannot manage contracts in this scope."))
    if contract.status != ContractStatus.CLOSED:
        raise ValidationError(gettext("Only a closed contract can be reopened."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Please state the reason for reopening the contract."))
    contract.status = ContractStatus.NORMAL
    # Closing forces phase to CLOSED (Contract.save); reopening must move it off CLOSED too,
    # otherwise recalculate()'s guard would leave it stuck there. Restore whatever phase the
    # contract was in right before it was closed (recorded on the CLOSE audit event), falling
    # back to Execution when there is none (e.g. a contract closed directly by the CSV import).
    last_close = (
        AuditEvent.objects.filter(
            object_type=contract._meta.label_lower, object_id=str(contract.pk), action="WORKFLOW_CLOSE"
        )
        .order_by("-occurred_at")
        .first()
    )
    restored_phase = last_close.metadata.get("previous_phase") if last_close else None
    if restored_phase not in ContractPhase.values:
        restored_phase = ContractPhase.EXECUTION
    contract.phase = restored_phase
    contract.full_clean()
    contract.save()
    contract.recalculate()
    record_transition(
        contract, actor, "REOPEN", metadata={"reason": reason, "restored_phase": restored_phase}
    )
    return contract


def _successor_action_ids(action_ids) -> set:
    """The actions and every later revision of them."""
    from governance.models import PlanningAction

    seen = frontier = set(action_ids)
    while frontier:
        frontier = (
            set(
                PlanningAction.objects.filter(predecessor_action_id__in=frontier).values_list("pk", flat=True)
            )
            - seen
        )
        seen = seen | frontier
    return seen


def contract_budget_items(contract, fiscal_year=None):
    """Plan budget items in force that a contract may charge: those of the actions it serves.

    An action serves a contract when it lists the contract, or when it funds a procurement
    with a lot awarded to the contract; later plan revisions of that action inherit the link.
    """
    from django.db.models import Q

    from governance.models import PlanningAction, PlanningBudgetItem

    linked = PlanningAction.objects.filter(
        Q(contracts=contract) | Q(procurement_allocations__procurement__lots__contract=contract)
    ).values_list("pk", flat=True)
    items = PlanningBudgetItem.objects.filter(
        action_id__in=_successor_action_ids(linked), plan_revision__state="APPROVED"
    ).exclude(plan_revision__plan__kind="STRATEGIC")
    return items.filter(fiscal_year=fiscal_year) if fiscal_year else items


def current_budget_item(item):
    """The budget item in force that continues ``item`` across plan revisions (itself if none)."""
    from governance.models import PlanningBudgetItem

    if not item.action_id or item.plan_revision.state == "APPROVED":
        return item
    return (
        PlanningBudgetItem.objects.filter(
            action_id__in=_successor_action_ids({item.action_id}),
            plan_revision__state="APPROVED",
            fiscal_year=item.fiscal_year,
            category=item.category,
        ).first()
        or item
    )


def budget_item_lineage(item):
    """``item`` and its earlier revisions: the same action history, fiscal year and category."""
    from governance.models import PlanningBudgetItem
    from governance.services.planning_assurance import action_lineage

    if not item.action_id:
        return PlanningBudgetItem.objects.filter(pk=item.pk)
    return PlanningBudgetItem.objects.filter(
        action_id__in=action_lineage(item.action), fiscal_year=item.fiscal_year, category=item.category
    )


def item_totals(item, *, contract=None, until=None, user=None) -> dict:
    """Net committed, recognized and paid contract amounts charged to a budget item and its history.

    With ``user``, only the entries that user may read: for display. Without, the whole ledger: for checks.
    """
    from governance.models import FinancialEntry, FinancialEntryType, net_financial_amount
    from governance.services.finance import entries_for

    entries = FinancialEntry.objects.filter(budget_item__in=budget_item_lineage(item))
    if user is not None:
        entries = entries.filter(pk__in=entries_for(user).values("pk"))
    if contract is not None:
        entries = entries.filter(contract=contract)
    if until is not None:
        entries = entries.filter(occurred_on__lte=until)
    return {
        "committed": net_financial_amount(entries, FinancialEntryType.COMMITMENT),
        "settled": net_financial_amount(entries, FinancialEntryType.SETTLEMENT),
        "paid": net_financial_amount(entries, FinancialEntryType.PAYMENT),
    }


def committed_by_item(items) -> dict:
    """``item_totals(item)["committed"]`` for each item, in a few queries instead of several per item."""
    from django.db.models import Q

    from governance.models import FinancialEntry, FinancialEntryType, PlanningAction
    from governance.services.finance import net_by

    items = list(items)
    predecessors = {}
    frontier = {item.action_id for item in items if item.action_id}
    while frontier:
        found = dict(
            PlanningAction.objects.filter(pk__in=frontier).values_list("pk", "predecessor_action_id")
        )
        predecessors.update(found)
        frontier = {pk for pk in found.values() if pk and pk not in predecessors}

    def lineage(action_id):
        ids = []
        while action_id and action_id not in ids:
            ids.append(action_id)
            action_id = predecessors.get(action_id)
        return ids

    totals = net_by(
        FinancialEntry.objects.filter(
            Q(budget_item__action_id__in=predecessors)
            | Q(budget_item__in=[item.pk for item in items if not item.action_id])
        ),
        FinancialEntryType.COMMITMENT,
        "budget_item_id",
        "budget_item__action_id",
        "budget_item__fiscal_year",
        "budget_item__category",
    )
    by_line = {}
    for (item_id, action_id, fiscal_year, category), total in totals.items():
        key = (action_id, fiscal_year, category) if action_id else item_id
        by_line[key] = by_line.get(key, Decimal(0)) + total
    return {
        item.pk: sum(
            (
                by_line.get((action_id, item.fiscal_year, item.category), Decimal(0))
                for action_id in lineage(item.action_id)
            ),
            Decimal(0),
        )
        if item.action_id
        else by_line.get(item.pk, Decimal(0))
        for item in items
    }


def contract_budget_rows(contract) -> list[dict]:
    """Plan budget items in force that the contract serves or has charged, with shared and own totals."""
    from governance.models import PlanningBudgetItem

    charged = PlanningBudgetItem.objects.filter(financial_entries__contract=contract).distinct()
    items = {current_budget_item(item) for item in charged} | set(contract_budget_items(contract))
    rows = []
    for item in sorted(items, key=lambda item: (item.fiscal_year, item.action.code, item.category)):
        total = item_totals(item)
        rows.append(
            {
                "item": item,
                "total": total,
                "available": item.planned_amount - total["committed"],
                "own": item_totals(item, contract=contract),
            }
        )
    return rows


def projected_amount(item, *, procurements=None) -> Decimal:
    """Disbursement projected on a budget item and its history by procurements past supplier selection,
    or by the given procurements."""
    from django.db.models import Sum

    from governance.models import PlanningProcurementAllocation

    allocations = PlanningProcurementAllocation.objects.filter(budget_item__in=budget_item_lineage(item))
    allocations = (
        allocations.filter(procurement_id__in=procurements)
        if procurements is not None
        else allocations.filter(procurement__state__in=["SELECTION", "CONTRACTED"])
    )
    return allocations.aggregate(total=Sum("amount"))["total"] or Decimal("0")


def uncovered_committed(item, *, procurements=None, exclude=None) -> Decimal:
    """Net commitments on ``item`` and its history outside the projection of procurements past supplier
    selection (or the given ones): their awarded contracts commit within what they projected."""
    from governance.models import (
        FinancialEntry,
        FinancialEntryType,
        PlanningProcurementAllocation,
        ProcurementLot,
        net_financial_amount,
    )

    lineage = budget_item_lineage(item)
    if procurements is None:
        procurements = PlanningProcurementAllocation.objects.filter(
            budget_item__in=lineage, procurement__state__in=["SELECTION", "CONTRACTED"]
        ).values("procurement_id")
    covered = ProcurementLot.objects.filter(procurement_id__in=procurements, contract__isnull=False).values(
        "contract_id"
    )
    entries = FinancialEntry.objects.filter(budget_item__in=lineage).exclude(contract_id__in=covered)
    if exclude is not None:
        entries = entries.exclude(pk=exclude)
    return net_financial_amount(entries, FinancialEntryType.COMMITMENT)


def procurement_projection(contract, item):
    """The disbursement that the procurements awarded to a contract projected on ``item``, and the
    contracts sharing that projection (every contract awarded a lot of those procurements).

    None when no awarded procurement authorized the item's action, or one still awaits distribution
    among budget items: the item's annual amount is then the only limit.
    """
    from governance.models import PlanningProcurementAllocation, ProcurementLot
    from governance.services.planning_assurance import action_lineage

    procurements = set(
        ProcurementLot.objects.filter(contract=contract).values_list("procurement_id", flat=True)
    )
    allocations = PlanningProcurementAllocation.objects.filter(
        procurement_id__in=procurements, action_id__in=action_lineage(item.action)
    )
    if not procurements or not allocations.exists() or allocations.filter(budget_item__isnull=True).exists():
        return None
    contracts = set(
        ProcurementLot.objects.filter(procurement_id__in=procurements, contract__isnull=False).values_list(
            "contract_id", flat=True
        )
    )
    return projected_amount(item, procurements=procurements), contracts
