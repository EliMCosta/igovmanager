from __future__ import annotations

from core.jobs import job_handler

from .reconciliation import reconcile_all_tasks
from .services import emit_deadline_alerts


@job_handler("work.reconcile")
def reconcile_work(payload: dict) -> dict:
    result = reconcile_all_tasks()
    if result["failures"]:
        raise RuntimeError(f"Reconciliação de tarefas concluída com falhas: {result}")
    return result


@job_handler("work.deadline_alerts")
def work_deadline_alerts(payload: dict) -> dict:
    return emit_deadline_alerts()
