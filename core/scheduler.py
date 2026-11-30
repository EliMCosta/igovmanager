from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from django.db import connection, transaction
from django.utils import timezone

from core.localization import organization_locale
from core.models import SCHEDULER_LOCK, BackgroundJob

logger = logging.getLogger(__name__)
# The local time from which the daily bpms.date_starts job runs; the process page says it.
DATE_STARTS_AT = time(0, 0)


def schedule_periodic_jobs() -> int:
    # The day of the daily keys and the midnight of date starts are the organization's, as the handlers' are.
    with organization_locale():
        return _schedule_periodic_jobs()


@transaction.atomic
def _schedule_periodic_jobs() -> int:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [SCHEDULER_LOCK])
            if not cursor.fetchone()[0]:
                return 0
    from governance.services.releases import schedule_releases

    try:
        with transaction.atomic():
            schedule_releases()
    except Exception:
        # Release scheduling must not block the other daily jobs.
        logger.exception("Release scheduling failed.")
    today = timezone.localdate().isoformat()
    # UTC offsets are multiples of 15 minutes, so each local midnight is picked up within one slot.
    _, was_created = BackgroundJob.enqueue(
        "work.routines", unique_key=f"work-routines:{int(timezone.now().timestamp() // 900)}", priority=44
    )
    created = int(was_created)
    _, was_created = BackgroundJob.enqueue(
        "service_management.reviews", unique_key=f"service-management-reviews:{today}", priority=44
    )
    created += int(was_created)
    # Hourly: recovers operations whose process event was not recorded live and refreshes reconciliation.
    _, was_created = BackgroundJob.enqueue(
        "process_monitoring.maintain",
        unique_key=f"process-monitoring:{int(timezone.now().timestamp() // 3600)}",
        priority=47,
    )
    created += int(was_created)
    # Every minute: starts the instances of the timer start events that are due.
    _, was_created = BackgroundJob.enqueue(
        "bpms.start_timers",
        unique_key=f"bpms-start-timers:{int(timezone.now().timestamp() // 60)}",
        priority=45,
    )
    created += int(was_created)
    _, was_created = BackgroundJob.enqueue(
        "process_monitoring.alerts", unique_key=f"process-monitoring-alerts:{today}", priority=43
    )
    created += int(was_created)
    # Daily: finished process instances lose their data once the retention period has passed.
    _, was_created = BackgroundJob.enqueue("bpms.purge", unique_key=f"bpms-purge:{today}", priority=49)
    created += int(was_created)
    # Daily: the planned steps of running lists of steps move with the day.
    _, was_created = BackgroundJob.enqueue(
        "bpms.reproject", unique_key=f"bpms-reproject:{today}", priority=41
    )
    created += int(was_created)
    # Daily: starts the instances of the record date events (days before or after a date) that are due.
    _, was_created = BackgroundJob.enqueue(
        "bpms.date_starts",
        unique_key=f"bpms-date-starts:{today}",
        priority=45,
        run_at=timezone.make_aware(datetime.combine(timezone.localdate(), DATE_STARTS_AT)),
    )
    created += int(was_created)
    # Daily: an export past its one-day expiry loses its file.
    _, was_created = BackgroundJob.enqueue("export.purge", unique_key=f"export-purge:{today}", priority=49)
    created += int(was_created)
    # Daily: remove aged completed jobs (BPMS jobs retain their own BPMS_RETENTION_DAYS window).
    _, was_created = BackgroundJob.enqueue(
        "core.purge_jobs", unique_key=f"core-purge-jobs:{today}", priority=49
    )
    created += int(was_created)
    _, was_created = BackgroundJob.enqueue(
        "contract.renewal_alerts",
        unique_key=f"contract-renewal-alerts:{today}",
        priority=40,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "notification.digest",
        unique_key=f"notification-digest:{today}",
        priority=48,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "planning.schedule_alerts",
        unique_key=f"planning-alerts:{today}",
        priority=43,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "risk.schedule_reviews",
        unique_key=f"risk-reviews:{today}",
        priority=43,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "guiding_document.schedule_alerts",
        unique_key=f"guiding-document-alerts:{today}",
        priority=42,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "architecture.schedule_reviews",
        unique_key=f"architecture-reviews:{today}",
        priority=43,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "compliance.schedule",
        unique_key=f"compliance-schedule:{today}",
        priority=45,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "work.reconcile",
        unique_key=f"work-reconcile:{today}",
        priority=44,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "work.deadline_alerts",
        unique_key=f"work-deadline-alerts:{today}",
        priority=46,
    )
    created += int(was_created)

    _, was_created = BackgroundJob.enqueue(
        "grc.report.schedule", unique_key=f"grc-reports:{today}", priority=45
    )
    created += int(was_created)

    from core.admission import AdmissionLimited
    from integrations.models import GLPIConnection
    from integrations.services import check_sync_admission

    now = timezone.now()
    for item in GLPIConnection.objects.filter(enabled=True):
        with transaction.atomic():
            item = GLPIConnection.objects.select_for_update().get(pk=item.pk)
            try:
                active = check_sync_admission(item)
            except AdmissionLimited:
                continue
            if active:
                continue
            slot = int(now.timestamp() // (item.sync_interval_minutes * 60))
            _, was_created = BackgroundJob.enqueue(
                "glpi.sync_connection",
                {"connection_id": str(item.pk)},
                unique_key=f"glpi-sync:{item.pk}:{slot}",
                priority=80,
                run_at=now + timedelta(seconds=5),
            )
            created += int(was_created)
    return created
