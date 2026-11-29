from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.utils.module_loading import autodiscover_modules
from django.utils.translation import gettext, gettext_lazy

JobHandler = Callable[[dict[str, Any]], dict[str, Any] | None]
handlers: dict[str, JobHandler] = {}


def job_handler(name: str):
    def decorator(function: JobHandler) -> JobHandler:
        if name in handlers:
            raise RuntimeError(gettext("Handler already registered for {value0}").format(value0=f"{name}"))

        @wraps(function)
        def localized_handler(payload):
            from core.localization import organization_locale, snapshot_locale

            context = snapshot_locale(payload["_locale"]) if "_locale" in payload else organization_locale()
            with context:
                return function(payload)

        handlers[name] = localized_handler
        return localized_handler

    return decorator


def load_handlers() -> None:
    autodiscover_modules("jobs")


# What each queued job does, in words for the people following the queue.
JOB_TYPE_LABELS = {
    "acquisition.compatibility": gettext_lazy("Acquisition catalog compatibility check"),
    "acquisition.import": gettext_lazy("Acquisition catalog import"),
    "acquisition.item_compatibility": gettext_lazy("Acquisition item compatibility check"),
    "architecture.schedule_reviews": gettext_lazy("Architecture review scheduling"),
    "bpms.date_starts": gettext_lazy("Process date starts"),
    "bpms.http": gettext_lazy("Process HTTPS call"),
    "bpms.purge": gettext_lazy("Process data purge"),
    "bpms.reproject": gettext_lazy("Process schedule projection"),
    "bpms.signal": gettext_lazy("Process instance step"),
    "bpms.start_timers": gettext_lazy("Process timer starts"),
    "compliance.catalog.import": gettext_lazy("Control catalog import"),
    "compliance.catalog.install_xlsx": gettext_lazy("SCF workbook installation"),
    "compliance.catalog.validate": gettext_lazy("Control catalog validation"),
    "compliance.catalog.validate_xlsx": gettext_lazy("SCF workbook validation"),
    "compliance.report.generate": gettext_lazy("Compliance report generation"),
    "compliance.schedule": gettext_lazy("Compliance schedule"),
    "contract.import_batch": gettext_lazy("Contract import"),
    "contract.renewal_alerts": gettext_lazy("Contract renewal alerts"),
    "contract.stage_import": gettext_lazy("Contract import validation"),
    "export.generate": gettext_lazy("Export generation"),
    "export.purge": gettext_lazy("Expired export cleanup"),
    "glpi.governance_update": gettext_lazy("GLPI update"),
    "glpi.process_webhook": gettext_lazy("GLPI notification processing"),
    "glpi.reconcile_mapping": gettext_lazy("GLPI conflict reconciliation"),
    "glpi.sync_connection": gettext_lazy("GLPI synchronization"),
    "grc.report.generate": gettext_lazy("GRC report generation"),
    "grc.report.schedule": gettext_lazy("Scheduled GRC reports"),
    "guiding_document.schedule_alerts": gettext_lazy("Guiding document alerts"),
    "notification.digest": gettext_lazy("Notification digest"),
    "notification.email": gettext_lazy("Notification email"),
    "planning.generate_artifacts": gettext_lazy("Planning document generation"),
    "planning.schedule_alerts": gettext_lazy("Planning alerts"),
    "process_monitoring.maintain": gettext_lazy("Process monitoring maintenance"),
    "process_monitoring.alerts": gettext_lazy("Alerts for work past its target"),
    "release.dispatch": gettext_lazy("Release dispatch"),
    "risk.schedule_reviews": gettext_lazy("Risk review scheduling"),
    "service_management.collect_evidence": gettext_lazy("Service evidence collection"),
    "service_management.reviews": gettext_lazy("Service reviews"),
    "service_management.rollback": gettext_lazy("Service change rollback"),
    "work.deadline_alerts": gettext_lazy("Task deadline alerts"),
    "work.reconcile": gettext_lazy("Task reconciliation"),
    "work.routines": gettext_lazy("Recurring tasks"),
}


def job_type_label(job_type: str) -> str:
    return str(JOB_TYPE_LABELS.get(job_type, job_type))


def visible_jobs(user):
    """The queue a user follows: every job with the queue grant, else the integration jobs they configure."""
    from core.models import BackgroundJob, CapabilityCode
    from core.permissions import has_action_capability

    if has_action_capability(user, CapabilityCode.JOBS_VIEW, "read", unit_id=""):
        return BackgroundJob.objects.all()
    if has_action_capability(
        user, CapabilityCode.SETTINGS_INTEGRATIONS_VIEW, "read", unit_id=""
    ) or has_action_capability(user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "read", unit_id=""):
        # Integration settings holders follow their synchronizations without reading the rest of the queue.
        return BackgroundJob.objects.filter(job_type__startswith="glpi.")
    return BackgroundJob.objects.none()
