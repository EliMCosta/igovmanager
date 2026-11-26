from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from babel.dates import format_skeleton
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import (
    get_language,
    gettext,
    gettext_lazy,
    ngettext,
    ngettext_lazy,
    pgettext,
    pgettext_lazy,
    to_locale,
)

from core.issues import Issue
from core.localization import format_money, organization_settings
from core.models import AuditEvent, CapabilityCode, Notification, NotificationSeverity
from core.module_access import current_availability
from core.permissions import (
    authorized_queryset,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    unit_tree_scope,
)
from core.review import notify, record_transition
from core.unit_scope import active_unit_scope, partition_query, remember_collection
from governance.acquisition_models import AcquisitionConsumption
from governance.models import (
    CONTRACT_EXPIRED_STATUS,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractPerformanceReview,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    EvaluationState,
    FinancialEntry,
    FinancialEntryType,
    GovernanceSettings,
    ICTPlanRevision,
    MeasurementState,
    ObligationStatus,
    PlanningAction,
    PlanningBudgetItem,
    PlanningDemand,
    PlanningProcurementAllocation,
    ProcurementLot,
    RenewalState,
    Service,
    Supplier,
    SupplierEvaluation,
    action_lineage,
    budget_item_lineage,
    contract_effective_status,
    contract_expired_q,
    current_budget_item,
    net_financial_amount,
    successor_action_ids,
)
from governance.models.contracts import InstrumentType, instruments_in_value_order
from governance.services import planning_tactical
from governance.services.attention import RECENT_EXPIRY_DAYS, _with_contract_renewal_state
from work.project_services import lock_graph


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


def scoped_suppliers(user, *capabilities):
    # The supplier registry is common to every supplier reader; contract
    # inspectors (and the holders of `capabilities`, e.g. supplier evaluators)
    # see only the suppliers with contracts in their units.
    capabilities = (CapabilityCode.CONTRACTS_INSPECT, *capabilities)
    if has_action_capability(user, CapabilityCode.SUPPLIERS_MANAGE, "read") or any(
        globally_scoped(user, capability=capability) for capability in capabilities
    ):
        unit_ids = None
    else:
        unit_ids = set().union(
            *(permitted_unit_ids(user, capability=capability) for capability in capabilities)
        )
    return suppliers_for_units(unit_ids, active_unit_scope(user))


def contract_renewal_state(contract, settings=None, today=None) -> str:
    # Within a request or job the settings are read once (organization_settings), not once per contract.
    settings = settings or organization_settings()
    today = today or timezone.localdate()
    if contract.status == ContractStatus.CLOSED:
        return RenewalState.NO_RENEWAL
    # Not renewing still leaves an expired contract to close.
    if contract.current_end_date and contract.current_end_date < today:
        return RenewalState.EXPIRED
    if contract.renewal_decision == ContractRenewalDecision.WILL_NOT_RENEW:
        return RenewalState.NO_RENEWAL
    if not contract.current_end_date:
        return RenewalState.NO_DATE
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


def addendum_variation_warning(contract: Contract) -> str | None:
    """Warn when cumulative contractual addenda exceed 25% of the initial contract value (Law 14.133/2021, art. 125)."""
    ordered = list(instruments_in_value_order(contract.instruments.all()))
    original = next(
        (
            item
            for item in ordered
            if item.instrument_type == InstrumentType.ORIGINAL and item.value is not None
        ),
        None,
    )
    if original is None or not original.value or original.value <= 0:
        return None
    baseline = original.value
    contract_start = original.start_date
    current_end = original.end_date
    increase_ratio = Decimal("0")
    reduction_ratio = Decimal("0")
    previous = None
    for item in ordered:
        if item.value is not None and previous is not None and previous > 0:
            if item.instrument_type == InstrumentType.APOSTILLE:
                baseline = baseline * item.value / previous
            elif item.instrument_type == InstrumentType.ADDENDUM:
                delta = item.value - previous
                if (
                    delta > 0
                    and contract_start
                    and current_end
                    and item.end_date
                    and item.end_date > current_end
                    and (current_end - contract_start).days > 0
                ):
                    prev_days = Decimal((current_end - contract_start).days)
                    ext_days = Decimal((item.end_date - current_end).days)
                    years_prev = current_end.year - contract_start.year
                    years_ext = item.end_date.year - current_end.year
                    if (
                        years_prev > 0
                        and years_ext > 0
                        and (contract_start.month, contract_start.day) == (current_end.month, current_end.day)
                        and (current_end.month, current_end.day) == (item.end_date.month, item.end_date.day)
                    ):
                        renewal_allowance = previous * Decimal(years_ext) / Decimal(years_prev)
                    else:
                        renewal_allowance = previous * ext_days / prev_days
                    applied_renewal = min(delta, renewal_allowance)
                    baseline += baseline * applied_renewal / previous
                    delta -= applied_renewal
                if baseline > 0:
                    if delta > 0:
                        increase_ratio += delta / baseline
                    elif delta < 0:
                        reduction_ratio += -delta / baseline
        if item.instrument_type != InstrumentType.APOSTILLE and item.end_date:
            current_end = max(current_end, item.end_date) if current_end else item.end_date
        if item.value is not None:
            previous = item.value
    if increase_ratio > Decimal("0.25") or reduction_ratio > Decimal("0.25"):
        return gettext(
            "Cumulative contract addenda exceed 25% of the initial contract value "
            "(Law 14.133/2021, art. 125; verify legal exception such as 50% for reform)."
        )
    return None


# Every designated role hears about the renewal: whoever has the renewal task also gets the term alerts and
# the renewal flow's notices (docs/workflows/governance.md).
RENEWAL_RECIPIENT_ROLES = (
    ContractAssignmentRole.MANAGER,
    ContractAssignmentRole.INSPECTOR,
    ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR,
    ContractAssignmentRole.REQUESTER_INSPECTOR,
    ContractAssignmentRole.SECTORAL_INSPECTOR,
    ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
)


def _can_read_contract(user, contract) -> bool:
    unit_id = str(contract.unit_id or "")
    return any(
        has_action_capability(user, capability, "read", unit_id=unit_id)
        for capability in (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)
    )


def renewal_fallback_managers(unit_id, memo=None) -> set:
    """The unit's contract managers, who take a renewal no designation reaches; ``memo`` caches per unit."""
    from work.permissions import eligible_users

    if memo is not None and unit_id in memo:
        return memo[unit_id]
    managers = set(eligible_users({unit_id}, capability=CapabilityCode.CONTRACTS_MANAGE, action="update"))
    if memo is not None:
        memo[unit_id] = managers
    return managers


@unit_tree_scope()
def current_renewal_recipients(contract, today=None, *, fallbacks=None) -> set:
    """Who is told about and handles the contract's renewal: the term alerts, the renewal flow and the task.

    Current designations whose user is active and can still read the contract; when none reaches anyone
    (names only, deactivated accounts, access withdrawn), the contract managers of its unit.
    """
    from work.permissions import eligible_users

    units = {contract.unit_id}
    # As _can_read_contract: the contract page's read rule, technical accounts included once designated.
    capabilities = (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT)
    prefetched = getattr(contract, "_prefetched_objects_cache", {}).get("assignments")
    if prefetched is not None and fallbacks is not None:
        # A batch over many contracts: the prefetched designations against each unit's readers, read once.
        key = ("readers", contract.unit_id)
        if key not in fallbacks:
            fallbacks[key] = {
                user.pk: user
                for capability in capabilities
                for user in eligible_users(units, capability=capability, people_only=False)
            }
        today = today or timezone.localdate()
        designated = {
            fallbacks[key][row.user_id]
            for row in prefetched
            if row.user_id in fallbacks[key] and row.role in RENEWAL_RECIPIENT_ROLES and row.is_current(today)
        }
        return designated or renewal_fallback_managers(contract.unit_id, fallbacks)
    readers = Q()
    for capability in capabilities:
        readers |= Q(user__in=eligible_users(units, capability=capability, people_only=False))
    designated = (
        ContractAssignment.objects.current(today)
        .filter(readers, contract=contract, role__in=RENEWAL_RECIPIENT_ROLES)
        .select_related("user")
    )
    return {row.user for row in designated} or renewal_fallback_managers(contract.unit_id, fallbacks)


def is_renewal_recipient(user, contract, today=None, *, fallbacks=None) -> bool:
    """``user in current_renewal_recipients(contract)``, without the lookup for a designee who reads it.

    Reads ``contract.assignments.all()`` (prefetch it); ``fallbacks`` caches each unit's contract managers
    and readers.
    """
    today = today or timezone.localdate()
    if (
        user.is_active
        and any(
            row.user_id == user.pk and row.role in RENEWAL_RECIPIENT_ROLES and row.is_current(today)
            for row in contract.assignments.all()
        )
        and _can_read_contract(user, contract)
    ):
        return True
    return user in current_renewal_recipients(contract, today, fallbacks=fallbacks)


@transaction.atomic
@unit_tree_scope()
def schedule_renewal_alerts() -> dict:
    today = timezone.localdate()
    settings = GovernanceSettings.load()
    created = 0
    contracts = (
        _with_contract_renewal_state(
            Contract.objects.filter(active=True, current_end_date__isnull=False),
            today=today,
            settings=settings,
        )
        .exclude(_dashboard_renewal_state=RenewalState.NO_RENEWAL)
        .prefetch_related("assignments")
    )
    due, memo = [], {}
    for contract in contracts:
        days = (contract.current_end_date - today).days
        crossed = sorted(value for value in settings.alert_days if 0 <= days <= value)
        milestone = crossed[0] if crossed else (0 if days < 0 else None)
        if milestone is None:
            continue
        for recipient in current_renewal_recipients(contract, today, fallbacks=memo):
            dedup_key = (
                f"renewal:{contract.pk}:{contract.current_end_date.isoformat()}:{milestone}:{recipient.pk}"
            )
            due.append((contract, days, recipient, dedup_key))
    # notify() keeps an existing key as it is: only the new ones are sent.
    sent = set(
        Notification.objects.filter(dedup_key__in=[key for *_, key in due]).values_list(
            "dedup_key", flat=True
        )
    )
    for contract, days, recipient, dedup_key in due:
        if dedup_key not in sent:
            notification = notify(
                recipient,
                key=dedup_key,
                title=(
                    format_lazy(
                        ngettext_lazy(
                            "Contract {value0} expired {value1} day ago",
                            "Contract {value0} expired {value1} days ago",
                            abs(days),
                        ),
                        value0=contract.display_number,
                        value1=abs(days),
                    )
                    if days < 0
                    else format_lazy(
                        ngettext_lazy(
                            "Contract {value0} expires in {value1} day",
                            "Contract {value0} expires in {value1} days",
                            days,
                        ),
                        value0=contract.display_number,
                        value1=days,
                    )
                ),
                message=contract.object,
                link=reverse("management:contract-detail", kwargs={"pk": contract.pk}),
                severity=NotificationSeverity.CRITICAL
                if days <= settings.urgent_renewal_days
                else NotificationSeverity.WARNING,
            )
            created += int(notification is not None)
    return {"created": created, "date": today.isoformat()}


def notify_assignment(assignment, actor) -> None:
    """Tell the designated user, once per person and designation, where the contract is."""
    contract = assignment.contract
    notify(
        assignment.user,
        key=f"contract-assignment:{assignment.pk}:{assignment.user_id}",
        title=format_lazy(
            gettext_lazy("Designation on contract {value0}: {value1}"),
            value0=contract.display_number,
            value1=ContractAssignmentRole(assignment.role).label,
        ),
        message=contract.object,
        link=reverse("management:contract-detail", kwargs={"pk": contract.pk}),
        actor=actor,
    )


def open_renewal_demands(contract):
    """Demands for the contract's current renewal, for any reader: renewals repeat, a settled one is an earlier one."""
    return PlanningDemand.objects.filter(source_contract=contract).exclude(
        state__in=["SATISFIED", "WITHDRAWN"]
    )


def planning_demands_open() -> bool:
    """Whether the planning module takes the renewal demand (its route answers 403 otherwise)."""
    return current_availability().route_enabled("management:planning-value-refer")


def renewal_planners(contract):
    """Planning managers of the contract unit who may register its renewal demand."""
    from governance.services.planning_value import can_refer
    from work.permissions import eligible_users

    if not planning_demands_open():
        return []
    managers = eligible_users({contract.unit_id}, capability=CapabilityCode.PLANNING_MANAGE, action="update")
    return [user for user in managers if can_refer(user, contract, "source_contract")]


REQUEST_ACTION = "RENEWAL_PLANNING_REQUESTED"
# The demand planning registers depends on the decision: a renewal, or the new procurement replacing it.
PLANNED_DECISIONS = {ContractRenewalDecision.RENEW, ContractRenewalDecision.NEW_PROCUREMENT}


def renewal_planning_request(contract):
    """The audit event of the request for this term's renewal demand, if a manager made one."""
    if contract.current_end_date is None:
        return None
    return (
        AuditEvent.objects.filter(
            object_type=contract._meta.label_lower,
            object_id=str(contract.pk),
            action=f"WORKFLOW_{REQUEST_ACTION}",
            metadata__term_end=contract.current_end_date.isoformat(),
        )
        .order_by("-id")
        .first()
    )


@transaction.atomic
def request_renewal_planning(contract, actor):
    """A contract manager without planning access asks the unit's planners for the renewal demand."""
    from core.forms import person_label

    lock_graph()
    contract = Contract.objects.select_for_update().get(pk=contract.pk)
    if contract.is_closed or not has_action_capability(
        actor, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=str(contract.unit_id)
    ):
        raise PermissionDenied
    if contract.renewal_decision not in PLANNED_DECISIONS:
        raise ValidationError(gettext("Record the renewal decision before requesting planning."))
    if open_renewal_demands(contract).exists():
        raise ValidationError(gettext("The renewal demand is already registered."))
    if renewal_planning_request(contract) is not None:
        raise ValidationError(gettext("Planning was already requested for this term."))
    planners = renewal_planners(contract)
    if not planners:
        raise ValidationError(gettext("No planning manager of this unit can register the renewal demand."))
    record_transition(
        contract,
        actor,
        REQUEST_ACTION,
        metadata={
            "term_end": contract.current_end_date.isoformat() if contract.current_end_date else "",
            "planners": ", ".join(person_label(planner) for planner in planners),
        },
    )
    new_procurement = contract.renewal_decision == ContractRenewalDecision.NEW_PROCUREMENT
    for planner in planners:
        # An action request on the contract: registering its demand settles it (renewal_demand_registered).
        notify(
            planner,
            # Once per planner and contract term: asking again for the same term does not repeat it.
            key=f"planning-renewal-request:{contract.pk}:{contract.current_end_date}:{planner.pk}",
            title=format_lazy(
                gettext_lazy("New procurement planning requested: {value0}")
                if new_procurement
                else gettext_lazy("Renewal planning requested: {value0}"),
                value0=contract.display_number,
            ),
            message=format_lazy(
                gettext_lazy("{value0} asks for the new procurement demand of this contract.")
                if new_procurement
                else gettext_lazy("{value0} asks for the renewal demand of this contract."),
                value0=person_label(actor),
            ),
            link=reverse("management:contract-detail", kwargs={"pk": contract.pk}),
            actor=actor,
            about=contract,
        )
    return planners


def planning_request_trail(contract):
    """The trail of this term's planning request (when, from whom) while it awaits its demand (R5-FIN-02)."""
    from core.localization import format_date

    request = renewal_planning_request(contract)
    if request is None or open_renewal_demands(contract).exists():
        return None
    return Issue(
        gettext("Planning requested on {value0} from {value1}.").format(
            value0=format_date(timezone.localdate(request.occurred_at)),
            value1=request.metadata.get("planners", ""),
        )
    )


def renewal_demand_registered(contract, demand, actor):
    """The demand answers the planning request, and the renewal recipients learn where it stands."""
    from core.forms import person_label
    from core.review import request_subject, settle_requests

    settle_requests(request_subject(contract))
    new_procurement = contract.renewal_decision == ContractRenewalDecision.NEW_PROCUREMENT
    for recipient in current_renewal_recipients(contract):
        notify(
            recipient,
            key=f"contract-renewal-demand:{demand.pk}:{recipient.pk}",
            title=format_lazy(
                gettext_lazy("New procurement demand registered: {value0}")
                if new_procurement
                else gettext_lazy("Renewal demand registered: {value0}"),
                value0=contract.display_number,
            ),
            message=format_lazy(
                gettext_lazy("{value0} registered the demand “{value1}”; the contract page follows it."),
                value0=person_label(actor),
                value1=demand.title,
            ),
            link=reverse("management:contract-detail", kwargs={"pk": contract.pk}),
            actor=actor,
        )


# Tab labels agree with the plural "contracts" noun in gendered languages.
CONTRACT_STATUS_TABS = [
    (ContractStatus.NORMAL, pgettext_lazy("contract status tab", "Active")),
    (CONTRACT_EXPIRED_STATUS, pgettext_lazy("contract status tab", "Expired, closure pending")),
    (ContractStatus.SUSPENDED, pgettext_lazy("contract status tab", "Suspended")),
    (ContractStatus.CLOSED, pgettext_lazy("contract status tab", "Closed")),
]


def contract_search_q(query: str) -> Q:
    """The contract list's search: number, object or supplier name."""
    return Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)


def contracts_with_status(queryset, status: str, today):
    """Contracts in an effective status (CONTRACT_STATUS_TABS): an active one past its end is expired."""
    return queryset.annotate(_effective_status=contract_effective_status(today)).filter(
        _effective_status=status
    )


def contracts_expiring_within(queryset, days: int, today):
    """Contracts whose current term ends between today and ``days`` from now."""
    return queryset.filter(current_end_date__gte=today, current_end_date__lte=today + timedelta(days=days))


def filter_contracts(queryset, actor, params, *, today=None):
    """Shared contract-list/export filters over an already authorized queryset."""

    from core.list_filters import (
        filter_field,
        filter_options,
        filter_values,
        query_params,
        status_tabs_context,
    )
    from governance.services.dashboard import _critical_contracts_requiring_action

    params = query_params(params)
    today = today or timezone.localdate()
    queryset = _with_contract_renewal_state(queryset, today=today, settings=GovernanceSettings.load())
    query = params.get("q", "").strip()
    state = params.get("state", "").strip()
    horizon = params.get("horizon", "").strip()
    focus = params.get("focus", "").strip()
    if "status" not in params and (
        RenewalState.EXPIRED in filter_values(params, "state")
        or any(value.startswith("expired-") for value in filter_values(params, "horizon"))
    ):
        # An expired contract is not 'Active': asking for the expired ones must not meet the default tab.
        params = params.copy()
        params["status"] = ""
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
        queryset = queryset.filter(contract_search_q(query))
    if status_tabs["status_filter_invalid"]:
        queryset = queryset.none()
    elif contract_status:
        queryset = filter_options(
            queryset,
            params,
            "status",
            contract_status,
            lambda rows, value: contracts_with_status(rows, value, today) if value else rows,
        )
    recent_start = today - timedelta(days=RECENT_EXPIRY_DAYS)
    recently_expired = Q(current_end_date__gte=recent_start, current_end_date__lt=today)

    def _filter_focus(queryset, focus):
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
        if focus == "renewals":
            queryset = queryset.filter(active=True)
            if state:
                queryset = queryset.exclude(recently_expired)
        return queryset

    queryset = filter_options(
        queryset,
        params,
        "focus",
        focus,
        _filter_focus,
        allowed=("active", "renewals", "action-required", "critical-action"),
    )

    queryset = filter_field(
        queryset, params, "state", "_dashboard_renewal_state", default=state, allowed=RenewalState.values
    )

    def _filter_horizon(queryset, horizon):
        if horizon == "expired-recent":
            queryset = queryset.filter(current_end_date__gte=recent_start, current_end_date__lt=today)
        elif horizon == "expired-older":
            queryset = queryset.filter(current_end_date__lt=recent_start)
        elif horizon:
            queryset = contracts_expiring_within(queryset, int(horizon), today)
        return queryset

    queryset = filter_options(
        queryset,
        params,
        "horizon",
        horizon,
        _filter_horizon,
        allowed=("90", "180", "365", "expired-recent", "expired-older"),
    )
    from core.list_filters import filter_snapshot

    effective_filters = filter_snapshot(params, {"q", "state", "horizon", "focus", "status"})
    if "q" in effective_filters:
        effective_filters["q"] = query
    for name, allowed in (
        ("state", RenewalState.values),
        ("horizon", ("90", "180", "365", "expired-recent", "expired-older")),
        ("focus", ("active", "renewals", "action-required", "critical-action")),
    ):
        if name in effective_filters:
            values = filter_values(params, name, allowed=allowed)
            effective_filters[name] = values if len(values) > 1 else (values[0] if values else "")
    if "status" not in effective_filters:
        effective_filters["status"] = contract_status
    return queryset, {
        "query": query,
        "state": state,
        "horizon": horizon,
        "focus": focus,
        "status_tabs": status_tabs,
        "contract_status": contract_status,
        "effective_filters": effective_filters,
    }


def close_contract_warnings(contract: Contract) -> list[Issue]:
    """Non-blocking warnings shown before closing a contract."""
    warnings: list[Issue] = []
    detail = reverse("management:contract-detail", args=[contract.pk])
    pending = contract.obligations.filter(status=ObligationStatus.PENDING).count()
    if pending:
        warnings.append(
            Issue(
                ngettext(
                    "There is {value0} pending obligation.",
                    "There are {value0} pending obligations.",
                    pending,
                ).format(value0=pending),
                url=f"{detail}#contract-obligations",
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
                ).format(value0=open_reviews),
                url=f"{detail}#contract-monitoring",
            )
        )
    committed, settled = contract.committed_amount, contract.settled_amount
    if committed > settled:
        warnings.append(
            Issue(
                gettext("A committed amount of {value0} is not yet recognized.").format(
                    value0=format_money(committed - settled)
                ),
                url=f"{detail}#contract-financial",
            )
        )
    unpaid = settled - contract.paid_amount
    if unpaid > 0:
        warnings.append(
            Issue(
                gettext("There is a recognized amount not yet paid of {value0}.").format(
                    value0=format_money(unpaid)
                ),
                url=f"{detail}#contract-financial",
            )
        )
    pending_receipts = AcquisitionConsumption.objects.filter(
        item__contract=contract,
        reversal_of__isnull=True,
        reversal__isnull=True,
        acceptance__isnull=True,
    ).count()
    if pending_receipts:
        warnings.append(
            Issue(
                ngettext(
                    "There is {value0} provisional receipt awaiting definitive acceptance.",
                    "There are {value0} provisional receipts awaiting definitive acceptance.",
                    pending_receipts,
                ).format(value0=pending_receipts),
                url=f"{reverse('management:acquisition-items')}?contract={contract.pk}",
            )
        )
    return warnings


def recognized_by_review(entries) -> dict:
    """Net recognized obligation per monitoring record in ``entries`` (reversals subtract)."""
    entries = list(entries)
    types = {entry.pk: entry.entry_type for entry in entries}
    totals: dict = {}
    for entry in entries:
        if entry.performance_review_id is None:
            continue
        if entry.entry_type == FinancialEntryType.SETTLEMENT:
            sign = 1
        elif entry.entry_type == FinancialEntryType.REVERSAL and (
            types.get(entry.reversal_of_id) == FinancialEntryType.SETTLEMENT
        ):
            sign = -1
        else:
            continue
        totals[entry.performance_review_id] = totals.get(entry.performance_review_id, Decimal("0")) + sign * (
            entry.amount
        )
    return totals


def month_text(period) -> str:
    """A month as it reads mid-sentence ("September 2026", "setembro de 2026")."""
    return format_skeleton("yMMMM", period, locale=to_locale(get_language() or "en"))


# Where the ledger entry is tied to a monitoring record (FinancialEntryForm uses the same label).
MONITORING_FIELD = gettext_lazy("Contract execution monitoring")


def unlinked_settlement_warning(contract_id, period) -> str | None:
    """Obligations of the month recorded without a monitoring: the one linked to it may repeat them."""
    entries = FinancialEntry.objects.filter(
        contract_id=contract_id, accrual_period=period, performance_review__isnull=True
    )
    recorded = net_financial_amount(entries, FinancialEntryType.SETTLEMENT)
    if recorded <= 0:
        return None
    references = entries.filter(entry_type=FinancialEntryType.SETTLEMENT).values_list("reference", flat=True)
    return gettext(
        "A recognized obligation of {value0} for {value1} was already recorded without the monitoring "
        "({value2}). If it is the same one, reverse it and record the obligation linked to this "
        "monitoring under “{value3}”."
    ).format(
        value0=format_money(recorded),
        value1=month_text(period),
        value2=", ".join(references),
        value3=MONITORING_FIELD,
    )


def unrecognized_review_warning(contract_id, period) -> str | None:
    """A manual obligation for a month whose approved monitoring is still to recognize may repeat it."""
    if period is None:
        return None
    reviews = ContractPerformanceReview.objects.filter(
        contract_id=contract_id,
        state=MeasurementState.APPROVED,
        period_end__year=period.year,
        period_end__month=period.month,
    )
    for review in reviews:
        pending = review.accepted_amount - recognized_by_review(review.financial_entries.all()).get(
            review.pk, Decimal("0")
        )
        if pending > 0:
            return gettext(
                "The approved monitoring of {value0} still has {value1} to recognize. If this obligation "
                "recognizes it, reverse it and record the obligation linked to that monitoring under “{value2}”."
            ).format(value0=month_text(period), value1=format_money(pending), value2=MONITORING_FIELD)
    return None


CONTRACT_STEPS = (
    gettext_lazy("Register"),
    gettext_lazy("Execute and monitor"),
    pgettext_lazy("workflow stage", "Close"),
)


def contract_next_action(contract: Contract, user=None) -> dict:
    """What the contract needs next; an incomplete record lists each gap with where to fill it.

    With ``user``, a gap links only where that reader can act, and the renewal steps say whom they wait for.
    """
    manager = next(
        (
            item.name
            for item in contract.assignments.all()
            if item.role == ContractAssignmentRole.MANAGER and item.is_current()
        ),
        None,
    ) or gettext("Contract managers of {value0}").format(value0=contract.unit)
    unit_id = str(contract.unit_id)

    def can(capability, action, unit=unit_id):
        return user is None or has_action_capability(user, capability, action, unit_id=unit)

    def link(url, capability, action=None, unit=unit_id):
        return url if can(capability, action or "update", unit) else None

    if contract.is_closed:
        # Nobody acts on a closed contract until it is reopened.
        return {"action": gettext("Contract closed"), "responsible": "", "step": 4}
    issues = contract.quality_issues()
    if issues:
        inspect = (CapabilityCode.CONTRACTS_INSPECT, "create")
        targets = {
            "instrument": (
                gettext("Add the original instrument: {value0}"),
                link(reverse("management:instrument-create", args=[contract.pk]), *inspect),
            ),
            "assignment": (
                gettext("Designate the people responsible: {value0}"),
                link(reverse("management:assignment-create", args=[contract.pk]), *inspect),
            ),
            "record": (
                gettext("Complete the contract data: {value0}"),
                link(
                    reverse("management:contract-edit", args=[contract.pk]), CapabilityCode.CONTRACTS_MANAGE
                ),
            ),
            "supplier": (
                gettext("Complete the supplier data: {value0}"),
                link(
                    reverse("management:supplier-edit", args=[contract.supplier_id]),
                    CapabilityCode.SUPPLIERS_MANAGE,
                    unit="",
                )
                if contract.supplier_id
                else "",
            ),
        }
        items = []
        for section, (text, url) in targets.items():
            names = [str(issue) for issue in issues if issue.section == section]
            if names:
                items.append(Issue(text.format(value0=", ".join(names)), url=url))
        return {
            "action": gettext("Complete the contract record"),
            "responsible": manager,
            "step": 1,
            "pending": items,
        }
    state = contract.renewal_state

    def with_trail(pending):
        # A planning request made for this term shows on every branch, not only a new procurement's (R5-FIN-02).
        trail = planning_request_trail(contract)
        return [*pending, trail] if trail else pending

    # Every renewal step is the manager's: whoever cannot take it is told whom it waits for (no dead links).
    renewal = {"responsible": manager, "step": 2, "can_act": can(CapabilityCode.CONTRACTS_MANAGE, "update")}
    if state == RenewalState.EXPIRED:
        return {"action": gettext("Close the expired contract"), **renewal, "step": 3}
    # A hand-typed or imported renewal start without the Renew decision records it first, like the flow card says.
    undecided_renewal = False
    if state == RenewalState.RENEWING and contract.renewal_decision != ContractRenewalDecision.RENEW:
        from work.flows import running_run

        undecided_renewal = running_run("contract-renewal", contract.pk) is None
    if state in {RenewalState.START, RenewalState.URGENT} or undecided_renewal:
        pending = []
        recent = contract.supplier_evaluations.filter(
            period_end__gte=timezone.localdate() - timedelta(days=365)
        )
        # As Contract.clean: only a period that has ended can back the decision.
        approved = recent.filter(
            state=EvaluationState.APPROVED, period_end__lte=timezone.localdate()
        ).exists()
        # One already under way is the one to finish: point to it and whose turn it is, not to a new one.
        ongoing = (
            None
            if approved
            else recent.exclude(state=EvaluationState.APPROVED)
            .select_related("evaluator", "reviewer")
            .order_by("-period_end", "-created_at")
            .first()
        )
        if ongoing is not None:
            from core.forms import person_label
            from core.localization import format_date
            from core.permissions import scope_queryset

            text = {
                EvaluationState.DRAFT: gettext("Evaluation of {value0}–{value1} in draft with {value2}"),
                EvaluationState.REVIEW: gettext(
                    "Evaluation of {value0}–{value1} awaiting review by {value2}"
                ),
                EvaluationState.RETURNED: gettext(
                    "Evaluation of {value0}–{value1} returned to {value2} for correction"
                ),
            }[ongoing.state]
            turn = ongoing.reviewer if ongoing.state == EvaluationState.REVIEW else ongoing.evaluator
            issue = Issue(
                text.format(
                    value0=format_date(ongoing.period_start),
                    value1=format_date(ongoing.period_end),
                    value2=person_label(turn) if turn else gettext("its reviewer"),
                ),
                url=reverse("management:supplier-evaluation-detail", args=[ongoing.pk])
                if user is None
                or scope_queryset(SupplierEvaluation.objects.filter(pk=ongoing.pk), user).exists()
                else None,
            )
            # Whoever may open the evaluation (its reviewer, too) reaches it, decider or not.
            issue.linked = bool(issue.url)
            pending.append(issue)
        elif not approved:
            # Contract.clean() refuses a decision without it: ask for it before the decision form.
            pending.append(
                Issue(
                    gettext("An approved performance evaluation from the last 12 months"),
                    url=link(
                        reverse("management:supplier-evaluation-create")
                        + "?"
                        + urlencode(
                            {
                                "contract": contract.pk,
                                "supplier": contract.supplier_id,
                                "unit": contract.unit_id,
                            }
                        ),
                        CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
                        "create",
                    ),
                )
            )
        pending.append(
            Issue(
                gettext("Record renewal decision"),
                url=reverse("management:contract-edit", args=[contract.pk]) + "#id_renewal_decision_section",
            )
        )
        return {"action": gettext("Record the renewal decision"), **renewal, "pending": with_trail(pending)}
    if state == RenewalState.RENEWING:
        from work.flow_types import get_flow_type
        from work.flows import completed_for, has_default, running_run

        run = running_run("contract-renewal", contract.pk)
        if run is not None:
            return {
                "action": gettext("Carry out the renewal flow"),
                **renewal,
                "pending": with_trail([Issue(gettext("Open flow"), url=run.url)]),
            }
        # The configured flow (price research, legal opinion…) comes before the addendum it prepares,
        # as long as starting it is allowed: a hand-typed term outside the window falls through.
        if (
            has_default("contract-renewal", contract)
            and get_flow_type("contract-renewal").startable(contract)
            and not completed_for("contract-renewal", contract.pk, contract.current_end_date)
        ):
            return {
                "action": gettext("Start the renewal flow"),
                **renewal,
                "pending": with_trail(
                    [
                        Issue(
                            gettext("Start flow"),
                            url=reverse("management:flow-run-start", args=["contract-renewal", contract.pk]),
                        )
                    ]
                ),
            }
        return {
            "action": gettext("Formalize the renewal instrument"),
            **renewal,
            "pending": with_trail(
                [
                    Issue(
                        gettext("Add an addendum that extends the term"),
                        url=reverse("management:instrument-create", args=[contract.pk])
                        + "?instrument_type=ADDENDUM",
                    )
                ]
            ),
        }
    if state == RenewalState.NEW_PROCUREMENT:
        from core.forms import person_label
        from governance.services.planning_value import can_refer

        demand = open_renewal_demands(contract).select_related("owner").first()
        if demand is not None:
            return _new_procurement_follow_up(contract, demand, user)
        if planning_demands_open() and not planning_tactical.contract_is_planned(contract):
            # The replacement is planned before it is procured: the missing step is its demand,
            # unless the plan already lists the contract (a "covered" contract in the tactical plan).
            can_register = user is not None and can_refer(user, contract, "source_contract")
            request = None if can_register else renewal_planning_request(contract)
            planners = [] if can_register or request else renewal_planners(contract)
            action = {"action": gettext("Register the new procurement demand"), **renewal}
            if can_register:
                hint = gettext("Use “Register new procurement demand” at the top of the page.")
            elif request is not None:
                # Asked already: the step waits for the planners, and nobody asks twice.
                return {
                    **action,
                    "responsible": request.metadata.get("planners", ""),
                    "can_act": False,
                    "pending": [planning_request_trail(contract)],
                }
            elif planners:
                hint = gettext(
                    "Use “Request new procurement planning” at the top of the page: it notifies {value0}."
                ).format(value0=", ".join(person_label(planner) for planner in planners))
            else:
                hint = gettext("No planning manager of this unit can register the new procurement demand.")
            can_act = can_register or renewal["can_act"]
            return {
                **action,
                # A planner who takes the step is the one in charge of it, not the contract manager.
                "responsible": person_label(user) if can_register else manager,
                "can_act": can_act,
                "pending": [Issue(hint)] if can_act else [],
            }
    return {
        "action": gettext("Monitor obligations, measurements and payments"),
        "responsible": manager,
        "step": 2,
    }


def _new_procurement_follow_up(contract, demand, user):
    """After a "new procurement" decision, the demand (and its procurement) is the contract's next stop.

    Who may open planning records gets links; anyone else reads where they stand and who is in charge.
    """
    from core.forms import person_label
    from core.localization import format_date
    from governance.models import PlanningProcurement
    from governance.services.planning_value import visible, visible_demands

    sees_demand = user is None or visible_demands(user).filter(pk=demand.pk).exists()
    pending = [
        Issue(
            gettext("Demand “{value0}”: {value1}").format(
                value0=demand.title, value1=demand.get_state_display()
            )
            if sees_demand
            else gettext("New procurement demand: {value0}").format(value0=demand.get_state_display()),
            url=reverse("management:planning-value-detail", args=["needs", demand.pk])
            if sees_demand
            else None,
        )
    ]
    procurement = (
        PlanningProcurement.objects.filter(demand=demand)
        .exclude(state="CANCELLED")
        .order_by("-created_at")
        .first()
    )
    if procurement is not None:
        sees_procurement = (
            user is None or visible(user, PlanningProcurement).filter(pk=procurement.pk).exists()
        )
        pending.append(
            Issue(
                gettext("Procurement “{value0}”: {value1}").format(
                    value0=procurement.title, value1=procurement.get_state_display()
                )
                if sees_procurement
                else gettext("Procurement: {value0}").format(value0=procurement.get_state_display()),
                url=reverse("management:planning-value-detail", args=["procurements", procurement.pk])
                if sees_procurement
                else None,
            )
        )
    pending.append(
        Issue(
            gettext("Deadline: the current term ends on {value0}.").format(
                value0=format_date(contract.current_end_date)
            )
        )
    )
    return {
        "action": gettext("Follow the new procurement"),
        "responsible": person_label(demand.owner),
        "step": 2,
        # Planning carries the step: readers of the demand follow it through links, others as text.
        "can_act": sees_demand,
        "pending": pending,
    }


def ensure_contract_open(contract: Contract) -> None:
    """Closed contracts are read-only until reopened; only their ledger keeps settling (FinancialEntry.clean)."""
    if contract.is_closed:
        raise ValidationError(gettext("A closed contract is read-only; reopen it to make changes."))


@transaction.atomic
def close_contract(
    *, actor, contract: Contract, reason: str, objectives: str, lessons_learned: str, report_url: str = ""
) -> Contract:
    lock_graph()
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
    from core.review import request_subject, settle_requests
    from work.flows import cancel_for_subject

    cancel_for_subject("contract-renewal", contract.pk, actor=actor, reason=reason)
    # Nobody acts on a closed contract until it is reopened: its open action requests are settled.
    settle_requests(request_subject(contract))
    return contract


def last_close(contract: Contract):
    """The audit event of the contract's latest closing, or None (e.g. closed directly by the CSV import)."""
    return (
        AuditEvent.objects.filter(
            object_type=contract._meta.label_lower, object_id=str(contract.pk), action="WORKFLOW_CLOSE"
        )
        .order_by("-occurred_at")
        .first()
    )


@transaction.atomic
def reopen_contract(*, actor, contract: Contract, reason: str) -> Contract:
    lock_graph()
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
    closing = last_close(contract)
    restored_phase = closing.metadata.get("previous_phase") if closing else None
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


def contract_budget_items(contract, fiscal_year=None):
    """Plan budget items in force that a contract may charge: those of the actions it serves.

    An action serves a contract while the revision in force lists the contract on it, and for good once
    the action, in any revision, funds a procurement with a lot awarded to the contract. A tactical plan
    out of force keeps its latest revision as the reference until another is approved.
    """
    awarded = PlanningAction.objects.filter(
        procurement_allocations__procurement__lots__contract=contract
    ).values_list("pk", flat=True)
    latest_superseded = ICTPlanRevision.objects.filter(
        plan_id=OuterRef("plan_revision__plan_id"), state="SUPERSEDED"
    ).order_by("-revision")
    items = (
        PlanningBudgetItem.objects.filter(
            Q(plan_revision__state="APPROVED")
            | Q(
                plan_revision__plan__kind="TACTICAL",
                plan_revision__plan__current_revision__isnull=True,
                plan_revision_id=Subquery(latest_superseded.values("pk")[:1]),
            )
        )
        .filter(
            Q(action_id__in=PlanningAction.objects.filter(contracts=contract).values("pk"))
            | Q(action_id__in=successor_action_ids(awarded))
        )
        .exclude(plan_revision__plan__kind="STRATEGIC")
    )
    return items.filter(fiscal_year=fiscal_year) if fiscal_year else items


def _current_budget_items(items) -> set:
    """``{current_budget_item(item) for item in items}``, with one walk to the later revisions for all."""
    stale = [item for item in items if item.action_id and item.plan_revision.state != "APPROVED"]
    current = {item for item in items if item not in stale}
    later, seen = {}, {item.action_id for item in stale}
    frontier = set(seen)
    while frontier:
        rows = list(
            PlanningAction.objects.filter(predecessor_action_id__in=frontier).values_list(
                "pk", "predecessor_action_id"
            )
        )
        for pk, previous in rows:
            later.setdefault(previous, set()).add(pk)
        frontier = {pk for pk, _previous in rows} - seen
        seen |= frontier
    # In the default order, as current_budget_item's first().
    approved = (
        list(PlanningBudgetItem.objects.filter(action_id__in=seen, plan_revision__state="APPROVED"))
        if stale
        else []
    )
    for item in stale:
        successors = frontier = {item.action_id}
        while frontier:
            frontier = set().union(*(later.get(pk, ()) for pk in frontier)) - successors
            successors = successors | frontier
        current.add(
            next(
                (
                    candidate
                    for candidate in approved
                    if candidate.action_id in successors
                    and candidate.fiscal_year == item.fiscal_year
                    and candidate.category == item.category
                ),
                item,
            )
        )
    return current


def contract_execution_items(contract, fiscal_year=None):
    """Plan budget items a contract may recognize obligations and payments on: those it may charge, and those
    in force where it keeps net commitments made while a revision listed it on the action."""
    from governance.services.finance import net_by

    committed = (
        PlanningBudgetItem.objects.filter(
            financial_entries__contract=contract, financial_entries__entry_type=FinancialEntryType.COMMITMENT
        )
        .distinct()
        .select_related("plan_revision")
    )
    if fiscal_year:
        committed = committed.filter(fiscal_year=fiscal_year)
    # The contract's net commitments on each item's history, from one ledger query.
    lineages = budget_item_lineages(_current_budget_items(list(committed)))
    net = net_by(
        FinancialEntry.objects.filter(contract=contract, budget_item__in=set().union(*lineages.values())),
        FinancialEntryType.COMMITMENT,
        "budget_item_id",
    )
    open_items = {
        pk
        for pk, lineage in lineages.items()
        if sum((net.get(line, Decimal(0)) for line in lineage), Decimal(0)) > 0
    }
    return PlanningBudgetItem.objects.filter(
        Q(pk__in=contract_budget_items(contract, fiscal_year).values("pk")) | Q(pk__in=open_items)
    )


def item_totals(item, *, contract=None, until=None, user=None) -> dict:
    """Net committed, recognized and paid contract amounts charged to a budget item and its history.

    With ``user``, only the entries that user may read: for display. Without, the whole ledger: for checks.
    """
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


def _action_lineages(items):
    """The action history of each item's action (``action_lineage``), one query per revision of depth."""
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

    return predecessors, lineage


def budget_item_lineages(items) -> dict:
    """``budget_item_lineage(item)`` ids for each item, in a few queries instead of several per item."""
    items = list(items)
    predecessors, lineage = _action_lineages(items)
    lines = {}
    for pk, action_id, fiscal_year, category in PlanningBudgetItem.objects.filter(
        action_id__in=predecessors
    ).values_list("pk", "action_id", "fiscal_year", "category"):
        lines.setdefault((action_id, fiscal_year, category), set()).add(pk)
    return {
        item.pk: set().union(
            *(
                lines.get((action_id, item.fiscal_year, item.category), ())
                for action_id in lineage(item.action_id)
            )
        )
        if item.action_id
        else {item.pk}
        for item in items
    }


def committed_by_item(items) -> dict:
    """``item_totals(item)["committed"]`` for each item, in a few queries instead of several per item."""
    from governance.services.finance import net_by

    items = list(items)
    predecessors, lineage = _action_lineages(items)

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
    charged = (
        PlanningBudgetItem.objects.filter(financial_entries__contract=contract)
        .select_related("action")
        .distinct()
    )
    items = {current_budget_item(item) for item in charged} | set(contract_budget_items(contract))
    rows = []
    for item in sorted(
        items, key=lambda item: (item.fiscal_year, item.action.code if item.action_id else "", item.category)
    ):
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

    allocations = PlanningProcurementAllocation.objects.filter(budget_item__in=budget_item_lineage(item))
    allocations = (
        allocations.filter(procurement_id__in=procurements)
        if procurements is not None
        else allocations.filter(procurement__state__in=["SELECTION", "CONTRACTED"])
    )
    return allocations.aggregate(total=Sum("amount"))["total"] or Decimal("0")


def projecting_procurements(item, *, excluding_contract=None):
    """Procurements past supplier selection that project on ``item`` and its history, but those that
    awarded a lot to ``excluding_contract``."""
    allocations = PlanningProcurementAllocation.objects.filter(
        budget_item__in=budget_item_lineage(item), procurement__state__in=["SELECTION", "CONTRACTED"]
    )
    if excluding_contract is not None:
        allocations = allocations.exclude(procurement__lots__contract=excluding_contract)
    return allocations.values("procurement_id")


def uncovered_committed(item, *, procurements=None, exclude=None) -> Decimal:
    """Net commitments on ``item`` and its history outside the projection of procurements past supplier
    selection (or the given ones): their awarded contracts commit within what they projected."""
    lineage = budget_item_lineage(item)
    if procurements is None:
        procurements = projecting_procurements(item)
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
    among budget items for the item's fiscal year: the item's annual amount is then the only limit.
    """
    procurements = set(
        ProcurementLot.objects.filter(contract=contract).values_list("procurement_id", flat=True)
    )
    allocations = PlanningProcurementAllocation.objects.filter(
        procurement_id__in=procurements, action_id__in=action_lineage(item.action)
    )
    relevant = set(allocations.values_list("procurement_id", flat=True))
    if (
        not relevant
        or allocations.filter(budget_item__isnull=True, fiscal_year=item.fiscal_year).exists()
    ):
        return None
    contracts = set(
        ProcurementLot.objects.filter(procurement_id__in=relevant, contract__isnull=False).values_list(
            "contract_id", flat=True
        )
    )
    return projected_amount(item, procurements=relevant), contracts
