from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from core.models import BackgroundJob, Notification, NotificationSeverity
from core.permissions import globally_scoped, permitted_unit_ids
from governance.models import Contract, ContractAssignmentRole, GovernanceSettings, RenewalState, Supplier


def scoped_suppliers(user):
    queryset = Supplier.objects.all()
    if globally_scoped(user):
        return queryset
    return queryset.filter(contracts__unit_id__in=permitted_unit_ids(user)).distinct()


def dashboard_summary(queryset=None) -> dict:
    source = Contract.objects.all() if queryset is None else queryset
    contracts = list(source.select_related("supplier", "unit"))
    return {
        "count": len(contracts),
        "current_value": sum((item.current_value or 0 for item in contracts), 0),
        "value_at_risk": sum((item.value_at_risk for item in contracts), 0),
        "expired": sum(item.renewal_state == RenewalState.EXPIRED for item in contracts),
        "action_required": sum(
            item.renewal_state
            in {RenewalState.START, RenewalState.URGENT, RenewalState.EXPIRED, RenewalState.NO_DATE}
            for item in contracts
        ),
        "quality_issues": sum(bool(item.quality_issues()) for item in contracts),
    }


@transaction.atomic
def schedule_renewal_alerts() -> dict:
    today = timezone.localdate()
    settings = GovernanceSettings.load()
    created = 0
    for contract in Contract.objects.filter(active=True, current_end_date__isnull=False).prefetch_related(
        "assignments__user"
    ):
        days = (contract.current_end_date - today).days
        crossed = sorted(value for value in settings.alert_days if 0 <= days <= value)
        milestone = crossed[0] if crossed else (0 if days < 0 else None)
        if milestone is None:
            continue
        recipients = {
            assignment.user
            for assignment in contract.assignments.filter(
                active=True,
                role__in=[ContractAssignmentRole.MANAGER, ContractAssignmentRole.INSPECTOR],
                user__isnull=False,
            )
        }
        for recipient in recipients:
            dedup_key = (
                f"renewal:{contract.pk}:{contract.current_end_date.isoformat()}:{milestone}:{recipient.pk}"
            )
            notification, was_created = Notification.objects.get_or_create(
                dedup_key=dedup_key,
                defaults={
                    "recipient": recipient,
                    "title": (
                        f"Contrato {contract.display_number} está vencido há {abs(days)} dias"
                        if days < 0
                        else f"Contrato {contract.display_number} vence em {days} dias"
                    ),
                    "message": contract.object,
                    "severity": NotificationSeverity.CRITICAL if days <= 90 else NotificationSeverity.WARNING,
                    "link": f"/gestao/contratos/{contract.pk}/",
                },
            )
            if was_created:
                BackgroundJob.enqueue(
                    "notification.email",
                    {"notification_id": str(notification.pk)},
                    unique_key=f"email:{dedup_key}",
                )
                created += 1
    return {"created": created, "date": today.isoformat()}
