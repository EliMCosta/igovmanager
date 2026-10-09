"""Actionable GRC responsibilities in the existing task inbox."""

from django.apps import apps

from work.adapters import SourceTaskSpec
from work.models import TERMINAL_TASK_STATUSES, Task
from work.services import close_source_task, upsert_source_task

# Open states in which a grc-pending task for that model may legitimately stay open.
# Derived from every pending_task/finish_task call site (dispositions, procedures,
# grc_reports, institutional_risks, findings, diligences): anything outside these states
# (or a deleted row) means the task is stale. A dict holds the open-row lookups instead.
PENDING = {
    "compliance.findingdisposition": ("PENDING",),
    "compliance.controltestrevision": ("REVIEW",),
    "compliance.controlexception": ("REQUESTED",),
    "governance.grcreport": ("DRAFT", "REVIEW", "RETURNED"),
    "governance.planningexecutionauthorization": ("PENDING",),
    "governance.risktreatmentreferral": ("PENDING",),
    "governance.processmodelrevision": ("REVIEW",),
    "governance.processcycle": ("ANALYZE", "DESIGN", "IMPLEMENT", "MEASURE", "DEFERRED"),
    "compliance.findingresponse": ("SUBMITTED",),
    "compliance.externalauditdiligenceresponse": ("SUBMITTED",),
    "compliance.findingdeadlineextension": ("REQUESTED",),
    "compliance.externalauditdiligenceextension": ("REQUESTED",),
    # Having no owner is not a state: the task to assign one stays open while it is empty.
    "compliance.compliancefinding": {"owner__isnull": True},
    # An acceptance awaiting the second line (risks.acceptance_awaits_decision); the residual and
    # policy limits are not lookups, so record_risk_snapshot closes the task when they clear it.
    "governance.governancerisk": {
        "response": "ACCEPT",
        "acceptance_approved_at__isnull": True,
        "status__in": ("OPEN", "TREATING", "MONITORING"),
    },
}

_STATE_FIELDS = ("state", "decision", "outcome", "status")


def _state_field(model) -> str:
    return next(name for name in _STATE_FIELDS if hasattr(model, name))


def pending_task(
    instance,
    *,
    assignee=None,
    required_capability=None,
    title,
    url,
    unit_id=None,
    due_date=None,
    kind="EXECUTE",
    description="",
):
    if assignee is None and required_capability is None:
        return None
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=instance._meta.label_lower,
            source_object_id=str(instance.pk),
            responsibility_key="grc-pending",
            title=title,
            description=description,
            unit_id=str(unit_id) if unit_id else None,
            assignee_id=assignee.pk if assignee else None,
            required_capability_id=required_capability if assignee is None else None,
            source_url=url,
            due_date=due_date,
            kind=kind,
            domain="GRC",
        )
    )
    return task


def finish_task(instance, *, cancelled=False, actor=None) -> bool:
    return close_source_task(
        source_key=f"{instance._meta.label_lower}:{instance.pk}:grc-pending", cancelled=cancelled, actor=actor
    )


def close_stale() -> int:
    """Close open grc-pending tasks whose source row is gone or left its PENDING states."""
    closed = 0
    for source_type, open_states in PENDING.items():
        tasks = list(
            Task.objects.filter(source_type=source_type, source_key__endswith=":grc-pending").exclude(
                status__in=TERMINAL_TASK_STATUSES
            )
        )
        if not tasks:
            continue
        model = apps.get_model(source_type)
        if not isinstance(open_states, dict):
            open_states = {f"{_state_field(model)}__in": open_states}
        live_ids = {
            str(pk)
            for pk in model.objects.filter(
                pk__in=[task.source_object_id for task in tasks], **open_states
            ).values_list("pk", flat=True)
        }
        for task in tasks:
            if task.source_object_id in live_ids:
                continue
            if close_source_task(source_key=task.source_key):
                closed += 1
    return closed
