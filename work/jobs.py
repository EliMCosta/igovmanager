from __future__ import annotations

import logging

from core.jobs import job_handler
from core.module_access import current_availability

from .reconciliation import reconcile_all_tasks
from .services import emit_deadline_alerts

logger = logging.getLogger(__name__)


@job_handler("work.reconcile")
def reconcile_work(payload: dict) -> dict:
    if not current_availability().enabled("tasks"):
        return {"skipped": "tasks disabled"}
    result = reconcile_all_tasks()
    if result["failures"]:
        # Each failing key is logged with its traceback; the rest of the run stays applied.
        logger.error("Task reconciliation finished with failures: %s", result)
    return result


@job_handler("work.deadline_alerts")
def work_deadline_alerts(payload: dict) -> dict:
    if not current_availability().enabled("tasks"):
        return {"skipped": "tasks disabled"}
    return emit_deadline_alerts()


@job_handler("work.routines")
def recurring_work(payload: dict) -> dict:
    if not current_availability().enabled("tasks"):
        return {"skipped": "tasks disabled"}
    from .routines import generate_all

    return generate_all(payload.get("routine_id"))


@job_handler("work.flows")
def flow_projections(payload: dict) -> dict:
    if not current_availability().enabled("tasks"):
        return {"skipped": "tasks disabled"}
    from .flows import project_all, start_alerts

    return {**project_all(), **start_alerts()}
