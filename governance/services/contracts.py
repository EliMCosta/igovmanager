from __future__ import annotations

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
from core.unit_scope import active_unit_scope, partition_query, remember_collection
from governance.models import (
    Contract,
    ContractAssignmentRole,
    ContractPhase,
    ContractStatus,
    GovernanceSettings,
    MeasurementState,
    ObligationStatus,
    RenewalState,
    Supplier,
)
from governance.services.attention import RECENT_EXPIRY_DAYS, _with_contract_renewal_state
from governance.services.review_support import notify, record_transition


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
    if contract.status in {ContractStatus.WILL_NOT_RENEW, ContractStatus.CLOSED}:
        return RenewalState.NO_RENEWAL
    if not contract.current_end_date:
        return RenewalState.NO_DATE
    if contract.current_end_date < today:
        return RenewalState.EXPIRED
    if contract.status == ContractStatus.NEW_PROCUREMENT:
        return RenewalState.NEW_PROCUREMENT
    if contract.status == ContractStatus.RENEWING or contract.renewal_started_at:
        return RenewalState.RENEWING
    days = (contract.current_end_date - today).days
    if days <= settings.urgent_renewal_days:
        return RenewalState.URGENT
    if days <= settings.start_renewal_days:
        return RenewalState.START
    return RenewalState.ON_TRACK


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
            for assignment in contract.assignments.filter(
                active=True,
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
    (ContractStatus.RENEWING, pgettext_lazy("contract status tab", "Renewal")),
    (ContractStatus.NEW_PROCUREMENT, pgettext_lazy("contract status tab", "New procurement")),
    (ContractStatus.WILL_NOT_RENEW, pgettext_lazy("contract status tab", "Will not renew")),
    (ContractStatus.CLOSED, pgettext_lazy("contract status tab", "Closed")),
    (ContractStatus.SUSPENDED, pgettext_lazy("contract status tab", "Suspended")),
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
        queryset = queryset.filter(status=contract_status)
    if focus in {"active", "action-required", "critical-action"}:
        queryset = queryset.filter(active=True)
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
        queryset = queryset.filter(Q(active=True) | recently_expired)
        if state:
            queryset = queryset.filter(active=True).exclude(recently_expired)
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
                    "There is {value0} open performance review.",
                    "There are {value0} open performance reviews.",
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


@transaction.atomic
def close_contract(*, actor, contract: Contract, reason: str) -> Contract:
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
    previous = contract.status
    previous_phase = contract.phase
    contract.status = ContractStatus.CLOSED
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
