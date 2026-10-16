"""Execution monitoring of executable processes, written by the engine as it moves.

The engine calls ``started``, ``entered``, ``left`` and ``finished`` from its single places for
those moves, inside its own transaction. Each writes the ``ProcessExecution`` keyed
``itprocess:<process pk>`` (never for test runs), its ``ActivityOccurrence`` stays and ``ProcessEvent``
rows, in a savepoint: a failure is logged and never stops the engine.

ponytail: an instance started before this projection, or whose write failed, stays unobserved or
partly observed; the maintenance job does not rebuild it from the tokens yet.
"""

import hashlib
import json
import logging
from functools import wraps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.audit import audit_source
from governance.bpm_models import ProcessModelRevision
from governance.execution_models import (
    ActivityOccurrence,
    EventIngestion,
    ExecutionCoverage,
    ExecutionState,
    ProcessDefinition,
    ProcessEvent,
    ProcessExecution,
)
from governance.services.bpmn_ids import display_code

logger = logging.getLogger(__name__)

PREFIX = "itprocess:"
SUBJECT = "governance.processinstance"
SOURCE = "governance.processtoken"
# The elements an instance stays in: where monitoring counts queues, stays and targets.
KINDS = {"userTask", "manualTask", "receiveTask", "callActivity", "subProcess", "intermediateCatchEvent"}
PEOPLE = {"userTask", "manualTask"}
EVENTS = {
    "STARTED": _("Started"),
    "ENTERED": _("Entered %(activity)s"),
    "LEFT": _("Left %(activity)s"),
    "COMPLETED": _("Completed"),
    "TERMINATED": _("Terminated"),
    "FAILED": _("Failed"),
}


def key(process) -> str:
    return f"{PREFIX}{process.pk}"


def activities(deployment) -> list[dict]:
    """The stays of a deployment's graph, as ``definition_for`` lists a catalog workflow's nodes."""
    return [
        {
            "id": ident,
            "name": node["name"] or display_code(deployment.process, ident),
            "type": node["kind"],
            "element_id": ident,
        }
        for ident, node in deployment.graph["nodes"].items()
        if node["kind"] in KINDS
    ]


def definition(deployment) -> ProcessDefinition:
    """One definition per deployment, created with its first observed instance."""
    nodes = activities(deployment)
    digest = hashlib.sha256(
        json.dumps({"nodes": nodes, "flows": deployment.graph["flows"], "steps": {}}, sort_keys=True).encode()
    ).hexdigest()
    found, _created = ProcessDefinition.objects.get_or_create(
        key=key(deployment.process),
        catalog_version=_semver(deployment),
        mapping_version=1,
        defaults={"name": deployment.process.name[:240], "activities": nodes, "digest": digest},
    )
    return found


def _semver(deployment):
    return ProcessModelRevision.objects.values_list("semver", flat=True).get(pk=deployment.revision_id)


def source(process_key) -> dict | None:
    """What the monitoring pages show of an executable process: the version in force (else the latest)."""
    from governance.models import ITProcess
    from governance.services import bpms_engine

    try:
        process = ITProcess.objects.filter(pk=process_key.removeprefix(PREFIX)).first()
    except ValidationError:
        return None
    deployment = process and (bpms_engine.live_deployment(process) or process.deployments.first())
    if deployment is None:
        return None
    nodes = {node["id"]: node for node in activities(deployment)}
    return {
        "entry": {
            "key": process_key,
            "code": process.code,
            "name": process.name,
            "url": reverse("management:process-detail", args=[process.pk]),
        },
        "name": process.name,
        "nodes": nodes,
        "activities": list(nodes),
        "steps": {},
        "diagram": lambda: ProcessModelRevision.objects.values_list("xml", flat=True).get(
            pk=deployment.revision_id
        ),
    }


def label(event, names) -> str:
    activity = event.attributes.get("activity", "")
    return str(EVENTS.get(event.code, event.code)) % {"activity": names.get(activity, activity)}


def _safe(function):
    """A projection write in its own savepoint, never for a test run; a failure is logged, not raised."""

    @wraps(function)
    def wrapped(instance, *args):
        if instance.is_test:
            return
        try:
            with transaction.atomic():
                function(instance, *args)
        except Exception:
            logger.exception("Monitoring of process instance %s failed.", instance.pk)

    return wrapped


def _execution(instance):
    """The instance's execution, cached on the instance its tokens share."""
    if getattr(instance, "_monitoring", None) is None:
        instance._monitoring = ProcessExecution.objects.filter(
            subject_type=SUBJECT, subject_id=str(instance.pk)
        ).first()
    return instance._monitoring


def _event(execution, code, at, **attributes):
    ProcessEvent.objects.create(
        execution=execution,
        definition_id=execution.definition_id,
        code=code,
        occurred_at=at,
        source=audit_source.get()[:32],
        ingestion=EventIngestion.LIVE,
        attributes=attributes,
    )
    ProcessExecution.objects.filter(pk=execution.pk).update(last_event_at=at, updated_at=timezone.now())


@_safe
def started(instance):
    process = instance.process
    execution = ProcessExecution.objects.create(
        definition=definition(instance.deployment),
        process_key=key(process),
        subject_type=SUBJECT,
        subject_id=str(instance.pk),
        subject_label=(
            instance.business_key
            or f"{process.code} · {timezone.localtime(instance.started_at):%Y-%m-%d %H:%M}"
        )[:200],
        unit_id=instance.unit_id,
        state=ExecutionState.RUNNING,
        coverage=ExecutionCoverage.FULL,
        started_at=instance.started_at,
        first_event_at=instance.started_at,
        last_event_at=instance.started_at,
    )
    _event(execution, "STARTED", instance.started_at)
    instance._monitoring = execution  # last: a rolled back savepoint leaves nothing cached


def _kind(token):
    return token.instance.deployment.graph["nodes"][token.element_id]["kind"]


def _responsible(token):
    if _kind(token) not in PEOPLE:
        return None
    from work.models import Task

    return (
        Task.objects.filter(source_type=SOURCE, source_object_id=str(token.pk))
        .values_list("assignee_id", flat=True)
        .first()
    )


def _stay(execution, token):
    """The token's stay: matched by element and entry time, created on first sight."""
    stays = ActivityOccurrence.objects.filter(execution=execution, activity=token.element_id)
    stay = stays.filter(entered_at=token.entered_at).first()
    if stay is None:
        stay = ActivityOccurrence.objects.create(
            execution=execution,
            activity=token.element_id,
            attempt=stays.count() + 1,  # a loop or a retry enters it again
            entered_at=token.entered_at,
            responsible_id=_responsible(token),
        )
        _event(execution, "ENTERED", token.entered_at, activity=token.element_id, attempt=stay.attempt)
    return stay


def entered(token):
    if _kind(token) in KINDS:
        _entered(token.instance, token)


@_safe
def _entered(instance, token):
    if execution := _execution(instance):
        _stay(execution, token)


def left(token):
    if _kind(token) in KINDS:
        _left(token.instance, token)


@_safe
def _left(instance, token):
    execution = _execution(instance)
    if execution is None:
        return
    stay = _stay(execution, token)
    if stay.exited_at:
        return
    stay.exited_at, stay.responsible_id = token.left_at, _responsible(token) or stay.responsible_id
    stay.save(update_fields=["exited_at", "responsible"])
    _event(execution, "LEFT", token.left_at, activity=token.element_id, attempt=stay.attempt)


@_safe
def finished(instance):
    execution = _execution(instance)
    if execution is None:
        return
    completed = instance.state == "COMPLETED"
    ProcessExecution.objects.filter(pk=execution.pk).update(
        state=ExecutionState.COMPLETED if completed else ExecutionState.CANCELLED,
        outcome=instance.state,
        ended_at=instance.ended_at,
    )
    _event(execution, instance.state, instance.ended_at)
