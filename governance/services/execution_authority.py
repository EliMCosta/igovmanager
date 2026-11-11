"""Execution policy for module-owned responsibilities, enforced before source writes.

Decisions stay in their owning workflows. External reconciliation records facts rather
than retroactively refusing them; callers can use observed_source_event for that path.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from compliance.models import DiligenceResponseStatus
from work.models import Task, TaskKind

CONTEXT_MODELS = {
    "core.backgroundjob",
    "integrations.externalmapping",
    "governance.planningexecutionauthorization",
    "governance.ictplanrevision",
    "governance.planningfoundationrevision",
    "governance.planningmonitoringperiod",
    "governance.processmodelrevision",
    "governance.processcycle",
    # A referral task asks for a record to be created or linked; the record has its own gate.
    "governance.processdelivery",
    "governance.governancedecision",
    "compliance.controltestrevision",
    "governance.importbatch",
    "compliance.scfcatalogimport",
    "governance.planningaction",
    "governance.planninggoal",
    "governance.planningneed",
    "governance.risktreatmentreferral",
    "governance.risktreatmentaction",
    "governance.planningdemand",
    "governance.ictstrategicobjectiveversion",
    "governance.ictstrategicobjective",
    "compliance.controlexception",
    "compliance.findingdisposition",
    "compliance.compliancefinding",
    "governance.grcreport",
    # Drafting and fixing a publication is editorial work, not execution of a plan action.
    "governance.publication",
    "governance.publicationcorrectionrequest",
    # Each of these runs under its own module gate (require_indicator, require_continuity, the
    # supplier evaluation workflow); the synced task only mirrors that record's review state.
    "governance.indicatormeasurement",
    "governance.continuityplan",
    "governance.continuityexercise",
    "governance.supplierevaluation",
    # The indicator owner's synced task ("no measurement approved", "in attention") only asks for a
    # measurement, whose submission is gated by require_indicator.
    "governance.performanceindicator",
    # Contract renewal, execution monitoring and commitment reinforcement are follow-ups on the contract
    # record itself, not execution of a plan action.
    "governance.contract",
}
# The modules that refuse a record's execution until its work is linked to an authorized plan
# action: guard_source_save fires on their execution states or actual dates, or they call
# require_source_execution (a release's stages). Any other module work (a guiding-document revision,
# a service improvement, a contract obligation) runs free until someone links it, and is then gated
# by its action, like independent work (PROC-03). source_policy applies it: the banner, the task's
# start and the module's own refusal all read that one answer.
GATED_MODELS = {
    "governance.changeassessment",
    "governance.release",
    "governance.releasestage",
    "compliance.controlassessment",
    "compliance.externalauditdiligence",
    "compliance.findingaction",
}
EXECUTION_STATES = {
    "IN_PROGRESS",
    "ACTIVE",
    "IMPLEMENT",
    "IMPLEMENTED",
    "RUNNING",
    "EXECUTING",
    "SUBMITTED",
    "COMPLIANT",
    "NONCOMPLIANT",
    "ANSWERED",
    "COMPLETED",
    "DONE",
    "FULFILLED",
    "RESOLVED",
    "SUCCEEDED",
    "DEPLOYED",
    "CONTRACTED",
}
STARTED_STATES = {"IN_PROGRESS", "ACTIVE", "IMPLEMENT", "RUNNING", "EXECUTING"}
ACTUAL_FIELDS = {
    "actual_value",
    "actual_maturity",
    "actual_start",
    "action_completed_at",
    "performed_on",
    "occurred_on",
    "fulfilled_at",
    "completed_at",
    "implemented_at",
    "resolved_at",
    "executed_at",
}


_external_observation = ContextVar("external_source_observation", default=False)


@contextmanager
def external_observation():
    token = _external_observation.set(True)
    try:
        yield
    finally:
        _external_observation.reset(token)


def source_identity(task):
    model = task.source_snapshot.get("model_label") or task.source_type
    if model == "release":
        model = "governance.release"
    if model == "operation":
        suffix = task.source_key.rsplit(":", 1)[-1] if task.source_key else ""
        model = {
            "dead-job": "core.backgroundjob",
            "glpi-conflict": "integrations.externalmapping",
            "contract-import-confirmation": "governance.importbatch",
            "scf-import-confirmation": "compliance.scfcatalogimport",
        }.get(suffix, model)
    return model.casefold(), task.source_object_id, task.source_key


def source_link_policy(task):
    """Kind a plan link to this responsibility takes."""
    model, _pk, _responsibility = source_identity(task)
    return (
        "CONTEXT"
        if task.kind not in {TaskKind.EXECUTE, TaskKind.ALERT} or model in CONTEXT_MODELS
        else "EXECUTION"
    )


def source_policy(task):
    """EXECUTION when this responsibility passes the planning gate: always where its module gates
    (GATED_MODELS), elsewhere only once it is linked to a plan action."""
    policy = source_link_policy(task)
    if (
        policy == "EXECUTION"
        and source_identity(task)[0] not in GATED_MODELS
        and not task.planning_action_links.filter(kind="EXECUTION").exists()
    ):
        return "CONTEXT"
    return policy


def source_started(task):
    """Persisted source state is evidence of an existing execution, including legacy work."""
    model, pk, _key = source_identity(task)
    try:
        cls = apps.get_model(model)
    except (LookupError, ValueError):
        return False
    source = cls.objects.filter(pk=pk).first()
    if source is None:
        return False
    if (
        model == "compliance.controlassessment"
        and source.campaign.status == "ACTIVE"
        and not task.planning_action_links.filter(kind="EXECUTION").exists()
    ):
        # The campaign already passed the baseline authorization gate when started.
        return True
    if any(getattr(source, name, None) in STARTED_STATES for name in ("status", "state")):
        return True
    # Dates retained by the source from an earlier responsibility are not evidence
    # that reopened work has started again.
    if task.activities.filter(event_type__in=["SOURCE_REOPENED", "SOURCE_REASSIGNED"]).exists():
        return False
    return any(getattr(source, name, None) not in (None, "") for name in ACTUAL_FIELDS)


def source_tasks(instance):
    label, pk = instance._meta.label_lower, str(instance.pk)
    query = Q(source_snapshot__model_label=label) | Q(source_type=label)
    if label == "governance.release":
        query |= Q(source_type="release")
    if label in {
        "core.backgroundjob",
        "integrations.externalmapping",
        "governance.importbatch",
        "compliance.scfcatalogimport",
    }:
        query |= Q(source_type="operation")
    return Task.objects.filter(query, source_object_id=pk, source_managed=True).distinct()


@transaction.atomic
def require_source_execution(instance):
    from work.execution import require_task_start
    from work.project_services import lock_graph

    lock_graph()
    if instance._meta.label_lower == "governance.release":
        from work.release_services import reconcile_release_task

        reconcile_release_task(instance)
    ids = source_tasks(instance).values("pk")
    for task in Task.objects.select_for_update().filter(pk__in=ids):
        if source_policy(task) != "EXECUTION":
            continue
        require_task_start(task)
        task.save(update_fields=["planning_started_at", "updated_at"])


def guard_source_save(sender, instance, raw=False, update_fields=None, **kwargs):
    if raw or sender._meta.app_label not in {"governance", "compliance", "integrations", "core"}:
        return
    label = sender._meta.label_lower
    if label in CONTEXT_MODELS or label == "governance.processcycle" or label.startswith("core."):
        return
    # Historical migration models must never query the current schema.

    if sender is not apps.get_model(label):
        return
    # Some modules record execution on a child without changing the parent's state.
    # Keep those writes under the responsibility of their original assessment/finding.
    if label == "compliance.testexecution" and instance.result:
        _prepare_source_start(instance, instance.assessment)
        return
    if (
        label == "compliance.findingresponse"
        and instance._state.adding
        and instance.status == DiligenceResponseStatus.SUBMITTED
    ):
        _prepare_source_start(instance, instance.finding)
        return
    if instance._state.adding:
        return
    fields = {f.name for f in sender._meta.concrete_fields}
    watched = fields & (ACTUAL_FIELDS | {"status", "state", "outcome"})
    if update_fields is not None:
        watched &= set(update_fields)
    executing = {field for field in watched if _executing(field, getattr(instance, field))}
    # Only a write that carries an execution value can begin execution; skip the lookup otherwise.
    if not executing:
        return
    before = sender.objects.filter(pk=instance.pk).values(*watched).first()
    if not before:
        return
    begins = any(getattr(instance, field) != before[field] for field in executing)
    if not begins:
        return
    if any(value in STARTED_STATES for field, value in before.items() if field not in ACTUAL_FIELDS):
        return
    _prepare_source_start(instance, instance)


def _executing(field, value):
    return value is not None if field in ACTUAL_FIELDS else value in EXECUTION_STATES


def _prepare_source_start(instance, source):
    if _external_observation.get():
        observed_source_event(source)
        return
    # Validation happens before persistence. The start marker is written by post_save only.
    from work.execution import require_task_start
    from work.project_services import lock_graph

    with transaction.atomic():
        lock_graph()
        instance._planning_source_starts = []
        for task in Task.objects.select_for_update().filter(pk__in=source_tasks(source).values("pk")):
            if source_policy(task) != "EXECUTION":
                continue
            require_task_start(task)
            if task.planning_started_at:
                instance._planning_source_starts.append(task.pk)


def record_source_save(sender, instance, **kwargs):
    ids = instance.__dict__.pop("_planning_source_starts", [])
    if ids:
        Task.objects.filter(pk__in=ids, planning_started_at__isnull=True).update(
            planning_started_at=timezone.now()
        )


def observed_source_event(instance):
    """Record a deviation for an already-observed external fact without rejecting synchronization."""
    from core.review import record_transition
    from governance.services.pdca import require_actions
    from work.execution import task_actions

    for task in source_tasks(instance):
        if task.planning_started_at:
            continue
        try:
            require_actions(task_actions(task))
        except ValidationError:
            record_transition(task, None, "EXTERNAL_EXECUTION_WITHOUT_PLANNING")
        Task.objects.filter(pk=task.pk).update(planning_started_at=timezone.now())
