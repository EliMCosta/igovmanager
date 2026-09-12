from __future__ import annotations

from django.utils.translation import gettext

from core.jobs import job_handler

from .reconciliation import reconcile_all_tasks
from .services import emit_deadline_alerts


@job_handler("work.reconcile")
def reconcile_work(payload: dict) -> dict:
    result = reconcile_all_tasks()
    if result["failures"]:
        raise RuntimeError(gettext("Reconciliation of failed tasks: {value0}").format(value0=f"{result}"))
    return result


@job_handler("work.deadline_alerts")
def work_deadline_alerts(payload: dict) -> dict:
    return emit_deadline_alerts()


@job_handler("work.okr_reminders")
def work_okr_reminders(payload: dict) -> dict:
    from .project_services import emit_okr_reminders

    return emit_okr_reminders()
