"""Execution monitoring of executable processes, written by the engine as it moves.

The engine calls ``started``, ``entered``, ``left`` and ``finished`` from its single places for
those moves, inside its own transaction. Each writes the ``ProcessExecution`` keyed
``itprocess:<process pk>`` (never for test runs), its ``ActivityOccurrence`` stays and ``ProcessEvent``
rows, in a savepoint: a failure is logged and never stops the engine.

The maintenance job repairs missing/partial observations from retained runtime tokens. Rebuilt
history is explicitly partial and backfilled, never presented as a complete live audit trail.
"""

import hashlib
import json
import logging
from datetime import timedelta
from functools import wraps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, F, Q, Value, When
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


def anonymous_label(code: str, started_at) -> str:
    if started_at is None:
        return code[:200]
    return f"{code} · {timezone.localtime(started_at):%Y-%m-%d %H:%M}"[:200]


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
            try:
                with transaction.atomic():
                    ProcessExecution.objects.filter(subject_type=SUBJECT, subject_id=str(instance.pk)).update(
                        coverage=ExecutionCoverage.PARTIAL,
                        updated_at=instance.started_at - timedelta(seconds=1),
                    )
                if getattr(instance, "_monitoring", None) is not None:
                    instance._monitoring.coverage = ExecutionCoverage.PARTIAL
            except Exception:
                logger.exception("Could not mark monitoring incomplete for %s.", instance.pk)

    return wrapped


def _execution(instance):
    """The instance's execution, cached on the instance its tokens share."""
    if getattr(instance, "_monitoring", None) is None:
        instance._monitoring = ProcessExecution.objects.filter(
            subject_type=SUBJECT, subject_id=str(instance.pk)
        ).first()
    return instance._monitoring


def _event(execution, code, at, *, ingestion=EventIngestion.LIVE, **attributes):
    ProcessEvent.objects.create(
        execution=execution,
        definition_id=execution.definition_id,
        code=code,
        occurred_at=at,
        source=audit_source.get()[:32],
        ingestion=ingestion,
        attributes=attributes,
    )
    now = timezone.now()
    ProcessExecution.objects.filter(pk=execution.pk).update(
        last_event_at=Case(
            When(Q(last_event_at__lt=at) | Q(last_event_at__isnull=True), then=Value(at)),
            default=F("last_event_at"),
        ),
        updated_at=Case(
            When(coverage=ExecutionCoverage.FULL, then=Value(now)),
            default=F("updated_at"),
        )
        if ingestion == EventIngestion.LIVE
        else Value(now),
    )


@_safe
def started(instance):
    process = instance.process
    execution = ProcessExecution.objects.create(
        definition=definition(instance.deployment),
        process_key=key(process),
        subject_type=SUBJECT,
        subject_id=str(instance.pk),
        subject_label=(instance.business_key or anonymous_label(process.code, instance.started_at))[:200],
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


def _stay(execution, token, *, ingestion=EventIngestion.LIVE):
    """The token's stay: matched by token id (when recorded) or element and entry time, created on first sight."""
    stays = ActivityOccurrence.objects.filter(execution=execution, activity=token.element_id)
    entered = (
        ProcessEvent.objects.filter(execution=execution, code="ENTERED", attributes__token=str(token.pk))
        .values_list("attributes", flat=True)
        .first()
    )
    stay = None
    if isinstance(entered, dict) and (attempt := entered.get("attempt")):
        stay = stays.filter(attempt=attempt).first()
    if stay is None:
        owned = {
            attrs["attempt"]
            for attrs in ProcessEvent.objects.filter(
                execution=execution, code="ENTERED", attributes__activity=token.element_id
            ).values_list("attributes", flat=True)
            if isinstance(attrs, dict) and attrs.get("token") and attrs.get("attempt")
        }
        stay = stays.filter(entered_at=token.entered_at).exclude(attempt__in=owned).first()
    if stay is None:
        stay = ActivityOccurrence.objects.create(
            execution=execution,
            activity=token.element_id,
            attempt=stays.count() + 1,  # a loop or a retry enters it again
            entered_at=token.entered_at,
            responsible_id=_responsible(token),
        )
        _event(
            execution,
            "ENTERED",
            token.entered_at,
            ingestion=ingestion,
            activity=token.element_id,
            attempt=stay.attempt,
            token=str(token.pk),
        )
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


@transaction.atomic
def reconcile_instance(instance_id):
    from governance.bpms_models import ProcessInstance
    from work.project_services import lock_graph

    lock_graph()
    instance = (
        ProcessInstance.objects.select_for_update(of=("self",))
        .select_related("process", "deployment")
        .get(pk=instance_id)
    )
    if instance.is_test:
        return False
    execution = _execution(instance)
    if execution is None:
        execution = ProcessExecution.objects.create(
            definition=definition(instance.deployment),
            process_key=key(instance.process),
            subject_type=SUBJECT,
            subject_id=str(instance.pk),
            subject_label=(
                instance.business_key or anonymous_label(instance.process.code, instance.started_at)
            )[:200],
            unit_id=instance.unit_id,
            state=ExecutionState.RUNNING,
            coverage=ExecutionCoverage.PARTIAL,
            started_at=instance.started_at,
            first_event_at=instance.started_at,
            last_event_at=instance.started_at,
        )
    # Retained tokens prove their stays, not every lost event or earlier purged token.
    if not execution.events.filter(code="STARTED").exists():
        _event(execution, "STARTED", instance.started_at, ingestion=EventIngestion.BACKFILL)
    for token in instance.tokens.order_by("entered_at", "created_at", "pk"):
        if _kind(token) not in KINDS:
            continue
        stay = _stay(execution, token, ingestion=EventIngestion.BACKFILL)
        if token.left_at and not stay.exited_at:
            stay.exited_at = token.left_at
            stay.responsible_id = token.performed_by_id or _responsible(token) or stay.responsible_id
            stay.save(update_fields=["exited_at", "responsible"])
            _event(
                execution,
                "LEFT",
                token.left_at,
                ingestion=EventIngestion.BACKFILL,
                activity=token.element_id,
                attempt=stay.attempt,
            )
    ended_updates = {}
    if instance.ended_at:
        ended_updates = {
            "state": ExecutionState.COMPLETED if instance.state == "COMPLETED" else ExecutionState.CANCELLED,
            "outcome": instance.state,
            "ended_at": instance.ended_at,
        }
        if not execution.events.filter(code=instance.state, occurred_at=instance.ended_at).exists():
            _event(execution, instance.state, instance.ended_at, ingestion=EventIngestion.BACKFILL)
    ProcessExecution.objects.filter(pk=execution.pk).update(
        coverage=ExecutionCoverage.PARTIAL, updated_at=timezone.now(), **ended_updates
    )
    return True


def reconcile_instances(limit=200):
    from django.db import connection
    from django.db.models import CharField, Exists, OuterRef, Subquery
    from django.db.models.functions import Cast, Replace

    from governance.bpms_models import ProcessInstance, ProcessToken

    if connection.vendor == "postgresql":
        # subject_id is stored as canonical str(instance.pk); direct equality uses the B-tree index.
        observations = ProcessExecution.objects.filter(
            subject_type=SUBJECT,
            subject_id=Cast(OuterRef("pk"), CharField()),
        )
    else:
        observations = (
            ProcessExecution.objects.filter(subject_type=SUBJECT)
            .annotate(
                _instance=Replace("subject_id", Value("-"), Value("")),
            )
            .filter(_instance=Replace(Cast(OuterRef("pk"), CharField()), Value("-"), Value("")))
        )
    tokens = ProcessToken.objects.filter(instance=OuterRef("pk")).order_by("-updated_at")
    pending = (
        ProcessInstance.objects.filter(is_test=False)
        .annotate(
            _observed=Exists(observations),
            _partial=Exists(observations.filter(coverage=ExecutionCoverage.PARTIAL)),
            _repair_at=Subquery(observations.order_by("-updated_at").values("updated_at")[:1]),
            _token_at=Subquery(tokens.values("updated_at")[:1]),
            _unclosed=Exists(observations.filter(ended_at__isnull=True)),
        )
        .filter(
            Q(_observed=False)
            | (
                Q(_partial=True)
                & (
                    Q(updated_at__gt=F("_repair_at"))
                    | Q(_token_at__gt=F("_repair_at"))
                    | Q(ended_at__isnull=False, _unclosed=True)
                )
            )
        )
        .order_by("_observed", "_repair_at", "updated_at", "pk")
    )
    repaired = failures = 0
    for instance_id in list(pending.values_list("pk", flat=True)[:limit]):
        try:
            repaired += int(reconcile_instance(instance_id))
        except Exception:
            failures += 1
            logger.exception("Could not repair process monitoring for %s.", instance_id)
    return {"repaired": repaired, "failed": failures}
