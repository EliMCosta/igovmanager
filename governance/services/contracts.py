from __future__ import annotations

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy

from core.models import CapabilityCode, Notification, NotificationSeverity
from core.permissions import globally_scoped, has_action_capability, permitted_unit_ids
from core.unit_scope import active_unit_scope
from governance.models import (
    Contract,
    ContractAssignmentRole,
    ContractStatus,
    GovernanceSettings,
    RenewalState,
    Supplier,
)
from governance.services.attention import _with_contract_renewal_state
from governance.services.review_support import notify


def suppliers_for_units(unit_ids, scope):
    queryset = Supplier.objects.all()
    if unit_ids is None and scope is None:
        return queryset
    contracts = Contract.objects.all()
    if unit_ids is not None:
        contracts = contracts.filter(unit_id__in=unit_ids)
    if scope is not None:
        contracts = contracts.filter(scope.query())
    return queryset.filter(pk__in=contracts.values("supplier_id"))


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
    if (
        contract.status in {ContractStatus.RENEWING, ContractStatus.NEW_PROCUREMENT}
        or contract.renewal_started_at
    ):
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
