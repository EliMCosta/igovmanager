"""Execution monitoring for instrumented platform processes.

Collection: every audited business operation already appends an ``AuditEvent``
inside its own transaction. ``observe`` runs in that transaction, classifies
the events of instrumented processes and records a ``ProcessEvent`` citing the
audit row. The domain services keep all workflow rules; this module only reads
the facts they record. If collection fails, the audit row survives and
``recover`` ingests it later, so the audit log is the durable source.

Projection: ``ProcessExecution`` and ``ActivityOccurrence`` are rebuilt from
the execution's events ordered by occurrence time, so late, repeated or
corrected events converge on the same result.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import statistics
from collections import Counter, defaultdict
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from itertools import batched
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import (
    Aggregate,
    CharField,
    Count,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    FloatField,
    Max,
    Min,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Cast, Coalesce, TruncMonth
from django.utils import timezone
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from core import cache_epochs
from core.models import AuditEvent, BackgroundJob, CapabilityCode
from core.permissions import (
    apply_active_unit_scope,
    authorized_queryset,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    read_capability_snapshot,
    scope_queryset,
    unit_tree,
)
from governance import process_reference as reference
from governance.models import (
    ActivityOccurrence,
    ActivityTarget,
    EventIngestion,
    ExecutionCoverage,
    ExecutionState,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    IndicatorMeasurement,
    MeasurementComputation,
    OperationalEvent,
    OperationalMeasure,
    PerformanceIndicator,
    PlanningDecision,
    PlanningGate,
    ProcessDefinition,
    ProcessEvent,
    ProcessExecution,
)
from governance.services.instrumentations import (
    acquire,
    comply,
    deliver,
    govern,
    info,
    monitor,
    operate,
    plan,
    risk,
)
from governance.services.instrumentations.base import CANCEL, DONE, REASSIGN, START, Fact, Step

logger = logging.getLogger(__name__)

RECOVERY_WINDOW = timedelta(days=7)
JOB_TYPE = "process_monitoring.maintain"
STALE_AFTER = timedelta(hours=3)


@dataclass(frozen=True)
class Instrumentation:
    subject_type: str
    model: type
    process_keys: tuple[str, ...]
    mapping_version: int
    roles: tuple[str, ...]
    steps: dict[str, Step]
    actions: dict[str, str]  # audit action -> event code (CREATE/DELETE handled by classify)
    expected: dict[str, tuple[str, frozenset[str]]]  # source state -> projection state, open activities
    rework_definition: str
    unit_field: str
    open_states: frozenset[str]

    @property
    def subject_types(self) -> set[str]:
        return {self.subject_type}

    @property
    def observed(self) -> set[tuple[str, str]]:
        return {(self.subject_type, action) for action in ("CREATE", "DELETE", *self.actions)}

    def state_labels(self) -> dict:
        return dict(self.model._meta.get_field("state").flatchoices)

    def current_states(self, ids) -> dict[str, str]:
        return {
            str(pk): state for pk, state in self.model.objects.filter(pk__in=ids).values_list("pk", "state")
        }

    def open_records(self, process_key: str):
        queryset = self.model.objects.filter(state__in=self.open_states)
        if self.subject_type == "governance.ictplanrevision":
            tactical = process_key == "tactical-plan"
            kinds = [ICTPlanKind.TACTICAL] if tactical else [ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED]
            queryset = queryset.filter(plan__kind__in=kinds)
        return queryset

    def classify(self, event: AuditEvent) -> Fact | None:
        if event.action == "CREATE":
            return Fact("STARTED") if event.after.get("state") == "DRAFT" else None
        if event.action == "DELETE":
            return Fact("CANCELLED") if event.before.get("state") in {"DRAFT", "RETURNED"} else None
        code = self.actions.get(event.action)
        if code is None:
            return None
        metadata = event.metadata or {}
        responsible = metadata.get("reviewer_id") or metadata.get("recorder_id") or metadata.get("to")
        attributes = {}
        if decision_id := metadata.get("decision_id"):
            decision = PlanningDecision.objects.filter(pk=decision_id).values("gate", "decided_on").first()
            if decision is None:
                return None
            attributes = {"decision_id": str(decision_id), "decided_on": str(decision["decided_on"])}
            if decision["gate"] == PlanningGate.COMMITTEE_APPRAISAL and code in {"APPROVED", "RETURNED"}:
                code = f"APPRAISAL_{code}"
        return Fact(code, int(responsible) if responsible else None, attributes)

    def subject(self, event: AuditEvent) -> dict | None:
        subject_id = event.object_id
        if self.subject_type == "governance.guidingdocumentrevision":
            row = (
                GuidingDocumentRevision.objects.filter(pk=subject_id)
                .values("document_id", "document__code", "document__unit_id", "revision")
                .first()
            )
            if row is None:
                return self.audited_subject(event)
            previous = GuidingDocumentRevision.objects.filter(
                document_id=row["document_id"], revision__lt=row["revision"]
            ).order_by("-revision")
            return {
                "process_key": "guiding-documents",
                "unit_id": row["document__unit_id"],
                "label": f"{row['document__code']} · r{row['revision']}",
                "predecessor": previous.values_list("pk", flat=True).first(),
            }
        row = (
            ICTPlanRevision.objects.filter(pk=subject_id)
            .values("plan__code", "plan__kind", "plan__unit_id", "revision", "predecessor_id")
            .first()
        )
        if row is None:
            return self.audited_subject(event)
        return {
            "process_key": "tactical-plan" if row["plan__kind"] == ICTPlanKind.TACTICAL else "strategic-plan",
            "unit_id": row["plan__unit_id"],
            "label": f"{row['plan__code']} · r{row['revision']}",
            "predecessor": row["predecessor_id"],
        }

    def audited_subject(self, event: AuditEvent) -> dict | None:
        """Recover deleted subjects from facts available when the operation was audited."""
        row = audit_snapshot(self.subject_type, event.object_id, through=event.pk)
        if not row or "revision" not in row:
            return None
        guiding = self.subject_type == "governance.guidingdocumentrevision"
        parent_model = GuidingDocument if guiding else ICTPlan
        parent_id = row.get("document" if guiding else "plan")
        if not parent_id:
            return None
        parent = audit_snapshot(parent_model._meta.label_lower, parent_id, through=event.pk)
        if parent is None:
            # Historical imports can predate auditing while their parent still exists.
            parent = parent_model.objects.filter(pk=parent_id).values("code", "unit", "kind").first()
        if parent is None:
            return None  # Do not invent a process or an authorization unit without evidence.
        predecessor = row.get("predecessor")
        if guiding:
            predecessor = (
                AuditEvent.objects.filter(
                    object_type=self.subject_type,
                    action="CREATE",
                    pk__lte=event.pk,
                    after__document=str(parent_id),
                    after__revision__lt=row["revision"],
                )
                .order_by("-after__revision", "-pk")
                .values_list("object_id", flat=True)
                .first()
            )
        return {
            "process_key": "guiding-documents"
            if guiding
            else "tactical-plan"
            if parent["kind"] == ICTPlanKind.TACTICAL
            else "strategic-plan",
            "unit_id": parent["unit"],
            "label": f"{parent['code']} · r{row['revision']}",
            "predecessor": predecessor,
        }


def audit_snapshot(object_type: str, object_id: str, *, through: int) -> dict | None:
    event = (
        AuditEvent.objects.filter(
            object_type=object_type,
            object_id=str(object_id),
            action__in=["CREATE", "UPDATE", "DELETE"],
            pk__lte=through,
        )
        .order_by("-pk")
        .only("action", "before", "after")
        .first()
    )
    return (event.before if event.action == "DELETE" else event.after) if event else None


PREPARE = frozenset({"prepare"})
GUIDING_DOCUMENTS = Instrumentation(
    subject_type="governance.guidingdocumentrevision",
    model=GuidingDocumentRevision,
    process_keys=("guiding-documents",),
    mapping_version=1,
    roles=(CapabilityCode.GUIDING_DOCUMENTS_MANAGE, CapabilityCode.GUIDING_DOCUMENTS_REVIEW),
    steps={
        "STARTED": START,
        "SUBMITTED": Step(_("Submitted for review"), to="review"),
        "RETURNED": Step(_("Returned with reason"), to="prepare", rework=True),
        "APPROVED": Step(_("Approved"), end="APPROVED", path="review"),
        "REASSIGNED": REASSIGN,
        "REVOKED": Step(_("Revoked after approval"), after_end=True),
        "CANCELLED": CANCEL,
    },
    actions={
        "WORKFLOW_SUBMIT": "SUBMITTED",
        "WORKFLOW_RETURN": "RETURNED",
        "WORKFLOW_APPROVE": "APPROVED",
        "WORKFLOW_REASSIGN": "REASSIGNED",
        "WORKFLOW_REVOKE": "REVOKED",
    },
    expected={
        "DRAFT": (ExecutionState.RUNNING, PREPARE),
        "RETURNED": (ExecutionState.RUNNING, PREPARE),
        "REVIEW": (ExecutionState.RUNNING, frozenset({"review"})),
        "APPROVED": (ExecutionState.COMPLETED, DONE),
        "SUPERSEDED": (ExecutionState.COMPLETED, DONE),
        "REVOKED": (ExecutionState.COMPLETED, DONE),
    },
    rework_definition=_("A revision returned by its reviewer to preparation."),
    unit_field="document__unit_id",
    open_states=frozenset({"DRAFT", "RETURNED", "REVIEW"}),
)
PLANS = Instrumentation(
    subject_type="governance.ictplanrevision",
    model=ICTPlanRevision,
    process_keys=("strategic-plan", "tactical-plan"),
    mapping_version=1,
    roles=(CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_APPROVE, CapabilityCode.PLANNING_MONITOR),
    steps={
        "STARTED": START,
        "SUBMITTED": Step(_("Submitted for committee appraisal"), to="appraise"),
        "APPRAISAL_APPROVED": Step(_("Appraisal favourable"), to="review"),
        "APPRAISAL_RETURNED": Step(_("Returned by the appraisal"), to="prepare", rework=True),
        "APPROVED": Step(_("Approved"), end="APPROVED", path="review"),
        "RETURNED": Step(_("Returned by the approval body"), to="prepare", rework=True),
        "CARRIED": Step(_("Previous approval reused"), end="APPROVED", path="reuse"),
        "WITHDRAWN": Step(_("Withdrawn from deliberation"), to="prepare", withdrawal=True),
        "REALIGNMENT_RETURNED": Step(_("Returned for strategic realignment"), to="prepare", rework=True),
        "REASSIGNED": REASSIGN,
        "CANCELLED": CANCEL,
    },
    actions={
        "WORKFLOW_PLANNING_PLAN_SUBMIT": "SUBMITTED",
        "WORKFLOW_PLANNING_PLAN_APPROVED": "APPROVED",
        "WORKFLOW_PLANNING_PLAN_RETURNED": "RETURNED",
        "WORKFLOW_PLANNING_PLAN_APPROVAL_CARRY": "CARRIED",
        "WORKFLOW_PLANNING_PLAN_WITHDRAW": "WITHDRAWN",
        "WORKFLOW_PLANNING_TACTICAL_RETURN_FOR_STRATEGIC_REVISION": "REALIGNMENT_RETURNED",
        "WORKFLOW_PLANNING_RECORDER_REASSIGN": "REASSIGNED",
        "WORKFLOW_PLANNING_PLAN_DISCARD": "CANCELLED",
    },
    expected={
        "DRAFT": (ExecutionState.RUNNING, PREPARE),
        "RETURNED": (ExecutionState.RUNNING, PREPARE),
        "APPRAISAL": (ExecutionState.RUNNING, frozenset({"appraise"})),
        "REVIEW": (ExecutionState.RUNNING, frozenset({"review"})),
        "APPROVED": (ExecutionState.COMPLETED, DONE),
        "SUPERSEDED": (ExecutionState.COMPLETED, DONE),
        "DISCARDED": (ExecutionState.CANCELLED, DONE),
    },
    rework_definition=_(
        "A submitted draft sent back to preparation by the appraisal, the approval body or a strategic "
        "realignment. Voluntary withdrawals are counted separately."
    ),
    unit_field="plan__unit_id",
    open_states=frozenset({"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}),
)
CATEGORIES = (govern, plan, deliver, operate, acquire, risk, comply, monitor, info)
REGISTRY = (
    GUIDING_DOCUMENTS,
    PLANS,
    *(item for module in CATEGORIES for item in module.INSTRUMENTATIONS),
)
# Audited record type -> the instrumentations reading it; one operation may move several processes.
INSTRUMENTATIONS = {
    kind: tuple(item for item in REGISTRY if kind in item.subject_types)
    for kind in {kind for item in REGISTRY for kind in item.subject_types}
}
BY_PROCESS = {key: item for item in REGISTRY for key in item.process_keys}


def counted_by_volume(key) -> bool:
    """Workflows counted by volume have no executions to list, only operation tallies."""
    return getattr(BY_PROCESS.get(key), "volume", False)


EXECUTABLE = "itprocess:"
# Executable processes: the engine writes their executions (bpms_projection); readers of the process read them.
ENGINE = SimpleNamespace(
    roles=(CapabilityCode.PROCESSES_MANAGE, CapabilityCode.PROCESSES_REVIEW),
    steps={},
    rework_definition=_(
        "Executable processes count no returns; an activity entered again shows as a further attempt."
    ),
)


def instrumented(key):
    """How a monitored process is observed: its catalog instrumentation, or the engine's; None if unknown."""
    return ENGINE if key.startswith(EXECUTABLE) else BY_PROCESS.get(key)


def source(key) -> dict | None:
    """What the monitoring pages show of a process: entry (key, code, name), its activity nodes, the
    activities a stay can be in, the observed steps and a ``diagram`` callable; None if unknown."""
    if key.startswith(EXECUTABLE):
        from governance.services import bpms_projection

        return bpms_projection.source(key)
    if key not in BY_PROCESS:
        return None
    entry = reference.localized(reference.get(key))
    steps = getattr(BY_PROCESS[key], "steps", {})  # volume workflows count operations, not steps
    return {
        "entry": entry,
        "name": entry["name"],
        "nodes": {node["id"]: node for node in entry.get("nodes", [])},
        "activities": list(dict.fromkeys(step.to for step in steps.values() if step.to)),
        "steps": steps,
        "diagram": lambda: reference.localized(reference.snapshot(key)).get("xml", ""),
    }


def supports(process, key) -> bool:
    """Whether executions of ``key`` measure ``process``: a workflow supporting it, or its own engine runs."""
    if key == f"{EXECUTABLE}{process.pk}":
        return True
    return key in BY_PROCESS and key in process.workflow_keys


OBSERVED = frozenset(pair for item in REGISTRY for pair in item.observed)

# Catalog processes whose platform records are observed only partly, with the reason.
PARTIAL: dict[str, str] = {key: why for module in CATEGORIES for key, why in module.PARTIAL.items()}


def element_id(node: dict) -> str:
    """The catalog diagram id of a node, as frontend/process-diagram-builder.mjs names it."""
    if node.get("element_id"):
        return node["element_id"]
    kind = node["type"]
    prefix = "Activity" if kind.endswith("Task") else "Gateway" if kind.endswith("Gateway") else "Event"
    return f"{prefix}_{node['id']}"


@lru_cache(maxsize=64)
def _catalog_definition_spec(process_key: str) -> tuple[str, int, str, list[dict], str]:
    instrumentation = BY_PROCESS[process_key]
    entry = reference.get(process_key)
    version = reference.catalog()["version"]
    activities = [
        {"id": node["id"], "name": node["name"], "type": node["type"], "element_id": element_id(node)}
        for node in entry.get("nodes", [])
    ]
    steps = {code: [step.to, step.end, step.path] for code, step in instrumentation.steps.items()}
    digest = hashlib.sha256(
        json.dumps(
            {"nodes": entry.get("nodes", []), "flows": entry.get("flows", []), "steps": steps}, sort_keys=True
        ).encode()
    ).hexdigest()
    return version, instrumentation.mapping_version, entry["name"], activities, digest


def definition_for(process_key: str) -> ProcessDefinition | None:
    """The definition version in force now; earlier events keep the version they were recorded with.

    An executable process's definitions are written with its instances: the latest, if any."""
    if process_key.startswith(EXECUTABLE):
        return ProcessDefinition.objects.filter(key=process_key).order_by("-created_at", "-pk").first()
    version, mapping_version, name, activities, digest = _catalog_definition_spec(process_key)

    def _load() -> ProcessDefinition:
        definition, _created = ProcessDefinition.objects.get_or_create(
            key=process_key,
            catalog_version=version,
            mapping_version=mapping_version,
            defaults={"name": name, "activities": activities, "digest": digest},
        )
        return definition

    cached = cache_epochs.get_or_load(f"proc_def:{process_key}:{version}:{mapping_version}", _load)
    cloned = copy(cached)
    if isinstance(cloned.activities, list):
        cloned.activities = deepcopy(cloned.activities)
    return cloned


# Collection -----------------------------------------------------------------


def observe(event: AuditEvent) -> None:
    """Audit observer: runs inside the audited operation's transaction."""
    if (event.object_type, event.action) in OBSERVED:
        ingest(event, ingestion=EventIngestion.LIVE)


def ingest(event: AuditEvent, *, ingestion: str) -> ProcessEvent | None:
    """Record the operation in every process it moves; returns the first event recorded."""
    recorded = None
    for instrumentation in INSTRUMENTATIONS.get(event.object_type, ()):
        if (event.object_type, event.action) not in instrumentation.observed:
            continue
        if getattr(instrumentation, "volume", False):
            recorded = _count(event, instrumentation, ingestion) or recorded
        else:
            recorded = _ingest(event, instrumentation, ingestion) or recorded
    return recorded


def _count(event: AuditEvent, flow, ingestion: str) -> OperationalEvent | None:
    tally = flow.tally(event)
    if tally is None:
        return None
    try:
        with transaction.atomic():
            return OperationalEvent.objects.create(
                process_key=flow.process_key,
                task_key=tally.task,
                unit_id=tally.unit_id(event),
                occurred_at=event.occurred_at,
                ingestion=ingestion,
                audit_event=event,
                actor_id=event.actor_id,
            )
    except IntegrityError:
        return None  # already counted


def _ingest(event: AuditEvent, instrumentation, ingestion: str) -> ProcessEvent | None:
    fact = instrumentation.classify(event)
    if fact is None:
        return None
    step = instrumentation.steps[fact.code]
    execution = (
        ProcessExecution.objects.select_for_update()
        .filter(
            subject_type=event.object_type,
            subject_id=event.object_id,
            process_key__in=instrumentation.process_keys,
        )
        .order_by("-cycle")
        .first()
    )
    if (
        execution is not None
        and step.starts
        and execution.ended_at
        and event.occurred_at >= execution.ended_at
    ):
        # The record starts over (a new cycle or a reopening): a new execution follows the finished one.
        # A recovered start from before the end belongs to the execution it began.
        execution = _create_execution(event, instrumentation, previous=execution)
    elif execution is None:
        if step.after_end or step.reassign:
            return None  # nothing observed to attach to; the record predates collection
        execution = _create_execution(event, instrumentation)
    if execution is None:
        return None
    # Checked under the execution lock, so concurrent recoveries of one audit event converge.
    if ProcessEvent.objects.filter(audit_event=event, execution=execution).exists():
        return None
    try:
        with transaction.atomic():
            recorded = ProcessEvent.objects.create(
                execution=execution,
                definition=definition_for(execution.process_key),
                code=fact.code,
                occurred_at=event.occurred_at,
                source=event.source,
                ingestion=ingestion,
                audit_event=event,
                actor_id=event.actor_id,
                responsible_id=fact.responsible_id,
                attributes=fact.attributes,
            )
    except IntegrityError:
        return None
    if not _apply_incremental(execution, recorded, step):
        rebuild(execution)
    return recorded


def _create_execution(event: AuditEvent, instrumentation, *, previous=None) -> ProcessExecution | None:
    subject = instrumentation.subject(event)
    if subject is None:
        return None
    predecessor = previous
    if predecessor is None and subject["predecessor"]:
        predecessor = (
            ProcessExecution.objects.filter(
                subject_type=event.object_type, subject_id=str(subject["predecessor"])
            )
            .order_by("-cycle")
            .first()
        )
    cycle = previous.cycle + 1 if previous else 1
    try:
        with transaction.atomic():
            return ProcessExecution.objects.create(
                definition=definition_for(subject["process_key"]),
                process_key=subject["process_key"],
                subject_type=event.object_type,
                subject_id=event.object_id,
                cycle=cycle,
                subject_label=subject["label"][:200],
                predecessor=predecessor,
                unit_id=subject["unit_id"],
                state=ExecutionState.RUNNING,
                coverage=ExecutionCoverage.PARTIAL,
            )
    except IntegrityError:
        return ProcessExecution.objects.select_for_update().get(
            process_key=subject["process_key"],
            subject_type=event.object_type,
            subject_id=event.object_id,
            cycle=cycle,
        )


@transaction.atomic
def correct_event(event: ProcessEvent, actor, *, occurred_at: datetime, reason: str) -> ProcessEvent:
    """Record when an event really happened, e.g. a decision registered after the meeting."""
    from core.review import record_transition

    AuditEvent.lock_trail()  # audit lock before ProcessExecution row lock (matches AuditEvent.append -> _ingest)
    execution = ProcessExecution.objects.select_for_update().get(pk=event.execution_id)
    if not can_correct(actor, execution):
        raise PermissionDenied
    if not str(reason or "").strip():
        raise ValidationError(gettext("State the reason for the correction."))
    if timezone.is_naive(occurred_at):
        occurred_at = timezone.make_aware(occurred_at, timezone.get_current_timezone())
    if occurred_at > timezone.now():
        raise ValidationError(gettext("The corrected instant cannot be in the future."))
    if ProcessEvent.objects.filter(corrects=event).exists():
        raise ValidationError(gettext("This event was already corrected; correct the latest version."))
    correction = ProcessEvent.objects.create(
        execution=execution,
        definition=event.definition,
        code=event.code,
        occurred_at=occurred_at,
        source=event.source,
        ingestion=EventIngestion.CORRECTION,
        actor=actor,
        responsible_id=event.responsible_id,
        corrects=event,
        attributes={
            **event.attributes,
            "original_occurred_at": event.occurred_at.isoformat(),
            "reason": reason,
        },
    )
    rebuild(execution)
    record_transition(
        execution,
        actor,
        "PROCESS_EVENT_CORRECT",
        metadata={"event_id": event.pk, "correction_id": correction.pk, "reason": reason},
    )
    return correction


def can_correct(actor, execution) -> bool:
    if execution.process_key.startswith(EXECUTABLE):
        return False  # the engine's tokens are the record; there is no later decision to date
    return has_action_capability(
        actor, CapabilityCode.PROCESSES_MANAGE, "update", unit_id=str(execution.unit_id or "")
    )


# Projection -----------------------------------------------------------------


def replay(events, steps: dict[str, Step]) -> dict:
    """Pure projection of an execution from its events (any order, corrections applied)."""
    corrected = {event.corrects_id for event in events if event.corrects_id}
    ordered = sorted((e for e in events if e.pk not in corrected), key=lambda e: (e.occurred_at, e.pk))
    result = {
        "state": ExecutionState.RUNNING,
        "outcome": "",
        "path": "",
        "started_at": None,
        "ended_at": None,
        "first_event_at": ordered[0].occurred_at if ordered else None,
        "last_event_at": ordered[-1].occurred_at if ordered else None,
        "coverage": ExecutionCoverage.FULL
        if ordered and steps[ordered[0].code].starts
        else ExecutionCoverage.PARTIAL,
        "rework_count": 0,
        "withdrawal_count": 0,
        "occurrences": [],
    }
    attempts: Counter = Counter()
    active: list[dict] = []
    for event in ordered:
        step = steps[event.code]
        if step.after_end:
            continue
        if step.reassign:
            for occurrence in active:
                occurrence["responsible_id"] = event.responsible_id
            continue
        if result["state"] != ExecutionState.RUNNING:
            continue  # the domain has no reopening; later facts stay in the timeline only
        if step.starts:
            result["started_at"] = event.occurred_at
        for occurrence in active:
            occurrence["exited_at"] = event.occurred_at
        active = []
        result["rework_count"] += step.rework
        result["withdrawal_count"] += step.withdrawal
        if step.end:
            result["state"] = (
                ExecutionState.CANCELLED if step.end == "CANCELLED" else ExecutionState.COMPLETED
            )
            path = (getattr(event, "attributes", None) or {}).get("path") or step.path
            result["outcome"], result["path"], result["ended_at"] = step.end, path, event.occurred_at
        elif step.to:
            attempts[step.to] += 1
            occurrence = {
                "activity": step.to,
                "attempt": attempts[step.to],
                "entered_at": event.occurred_at,
                "exited_at": None,
                "responsible_id": event.responsible_id,
            }
            result["occurrences"].append(occurrence)
            active.append(occurrence)
    return result


def _apply_incremental(execution: ProcessExecution, recorded: ProcessEvent, step: Step) -> bool:
    """O(1) incremental projection for in-order events; returns False to fall back to full rebuild()."""
    if execution.process_key.startswith(EXECUTABLE) or execution.needs_rebuild or recorded.corrects_id:
        return False
    if execution.last_event_at is not None:
        if recorded.occurred_at < execution.last_event_at:
            return False
        if (
            recorded.occurred_at == execution.last_event_at
            and ProcessEvent.objects.filter(
                execution=execution, occurred_at=recorded.occurred_at, pk__gt=recorded.pk
            ).exists()
        ):
            return False
    try:
        with transaction.atomic():
            if execution.first_event_at is None:
                execution.first_event_at = recorded.occurred_at
                execution.coverage = ExecutionCoverage.FULL if step.starts else ExecutionCoverage.PARTIAL
            execution.last_event_at = recorded.occurred_at
            if step.after_end:
                execution.save(update_fields=["first_event_at", "last_event_at", "coverage", "updated_at"])
                return True
            if step.reassign:
                ActivityOccurrence.objects.filter(execution=execution, exited_at__isnull=True).update(
                    responsible_id=recorded.responsible_id
                )
                execution.save(update_fields=["first_event_at", "last_event_at", "coverage", "updated_at"])
                return True
            if execution.state != ExecutionState.RUNNING:
                execution.save(update_fields=["first_event_at", "last_event_at", "coverage", "updated_at"])
                return True
            if step.starts:
                execution.started_at = recorded.occurred_at
            ActivityOccurrence.objects.filter(execution=execution, exited_at__isnull=True).update(
                exited_at=recorded.occurred_at
            )
            execution.rework_count += step.rework
            execution.withdrawal_count += step.withdrawal
            if step.end:
                execution.state = (
                    ExecutionState.CANCELLED if step.end == "CANCELLED" else ExecutionState.COMPLETED
                )
                execution.outcome = step.end
                execution.path = (getattr(recorded, "attributes", None) or {}).get("path") or step.path
                execution.ended_at = recorded.occurred_at
            elif step.to:
                previous_attempt = (
                    ActivityOccurrence.objects.filter(execution=execution, activity=step.to).aggregate(
                        latest=Max("attempt")
                    )["latest"]
                    or 0
                )
                ActivityOccurrence.objects.create(
                    execution=execution,
                    activity=step.to,
                    attempt=previous_attempt + 1,
                    entered_at=recorded.occurred_at,
                    exited_at=None,
                    responsible_id=recorded.responsible_id,
                )
            execution.save()
        return True
    except Exception:
        logger.exception(
            "Incremental projection failed for execution %s; falling back to rebuild.", execution.pk
        )
        return False


def rebuild(execution: ProcessExecution) -> None:
    """Rewrite the projection; on failure flag it for the maintenance job instead of failing the operation."""
    if execution.process_key.startswith(EXECUTABLE):
        return  # the engine writes it as the instance moves; it has no events to replay
    try:
        with transaction.atomic():
            events = list(ProcessEvent.objects.filter(execution=execution))
            result = replay(events, BY_PROCESS[execution.process_key].steps)
            occurrences = result.pop("occurrences")
            for name, value in result.items():
                setattr(execution, name, value)
            execution.needs_rebuild = False
            execution.save()
            ActivityOccurrence.objects.filter(execution=execution).delete()
            ActivityOccurrence.objects.bulk_create(
                ActivityOccurrence(execution=execution, **occurrence) for occurrence in occurrences
            )
    except Exception:
        logger.exception("Process execution %s projection failed.", execution.pk)
        ProcessExecution.objects.filter(pk=execution.pk).update(needs_rebuild=True)


# Maintenance ----------------------------------------------------------------


def recover(
    *, since: datetime | None = None, ingestion: str = EventIngestion.RECOVERED, batch: int = 500
) -> int:
    """Ingest audited operations that have no process event yet. Idempotent and resumable."""
    actions = defaultdict(set)
    for object_type, action in OBSERVED:
        actions[object_type].add(action)
    observed = Q()
    for object_type, names in actions.items():
        observed |= Q(object_type=object_type, action__in=sorted(names))
    # ponytail: an operation already recorded for one process is not retried for another; live collection
    # records every process in one savepoint, so only a mapping added later misses history (use backfill).
    queryset = AuditEvent.objects.filter(
        observed, process_events__isnull=True, operational_events__isnull=True
    )
    if since is not None:
        queryset = queryset.filter(occurred_at__gte=since)
    ingested, last_id = 0, 0
    while True:
        chunk = list(queryset.filter(pk__gt=last_id).order_by("pk")[:batch])
        if not chunk:
            return ingested
        for event in chunk:
            with transaction.atomic():
                ingested += ingest(event, ingestion=ingestion) is not None
        last_id = chunk[-1].pk


def rebuild_pending() -> int:
    count = 0
    for execution in ProcessExecution.objects.filter(needs_rebuild=True).order_by("pk").iterator():
        with transaction.atomic():
            rebuild(ProcessExecution.objects.select_for_update().get(pk=execution.pk))
            count += 1
    return count


def reconcile(*, batch: int = 500, full: bool = False) -> dict:
    """Compare active, divergent, or recently updated projections with their source record."""
    flagged = cleared = 0
    recent_cutoff = timezone.now() - timedelta(days=7)
    for instrumentation in (item for item in REGISTRY if not getattr(item, "volume", False)):
        last = None
        executions = ProcessExecution.objects.filter(
            subject_type=instrumentation.subject_type, process_key__in=instrumentation.process_keys
        )
        scoped_executions = (
            executions
            if full
            else executions.filter(
                Q(state=ExecutionState.RUNNING) | ~Q(divergence="") | Q(updated_at__gte=recent_cutoff)
            )
        )
        while True:
            queryset = scoped_executions.order_by("pk")
            if last is not None:
                queryset = queryset.filter(pk__gt=last)
            chunk = list(queryset.only("pk", "subject_id", "cycle", "state", "divergence")[:batch])
            if not chunk:
                break
            last = chunk[-1].pk
            ids = {execution.subject_id for execution in chunk}
            states = instrumentation.current_states(ids)
            # Only the latest cycle of a record reflects its current state; earlier ones are history.
            latest = dict(
                executions.filter(subject_id__in=ids)
                .values("subject_id")
                .annotate(latest_cycle=Max("cycle"))
                .values_list("subject_id", "latest_cycle")
            )
            active = defaultdict(set)
            for execution_id, activity in ActivityOccurrence.objects.filter(
                execution__in=chunk, exited_at__isnull=True
            ).values_list("execution_id", "activity"):
                active[execution_id].add(activity)
            changed = []
            for execution in chunk:
                source = states.get(execution.subject_id)
                expected = (
                    instrumentation.expected.get(source) if source else (ExecutionState.CANCELLED, DONE)
                )
                observed = (execution.state, frozenset(active[execution.pk]))
                # Stored as a code so each reader sees it in their language (see divergence_text).
                divergence = ""
                superseded = execution.cycle < latest.get(execution.subject_id, execution.cycle)
                if superseded:
                    divergence = ""
                elif expected is None:
                    divergence = f"unmapped={source}"
                elif expected[0] != observed[0] or (
                    observed[0] == ExecutionState.RUNNING and expected[1] != observed[1]
                ):
                    divergence = (
                        f"source={source or ''};observed={observed[0]};active={','.join(sorted(observed[1]))}"
                    )
                if divergence != execution.divergence:
                    execution.divergence = divergence[:240]
                    changed.append(execution)
                    flagged += bool(divergence)
                    cleared += not divergence
            ProcessExecution.objects.bulk_update(changed, ["divergence"])
    return {"flagged": flagged, "cleared": cleared}


def divergence_text(execution) -> str:
    """Words for a stored divergence code; legacy free-text rows are returned unchanged."""
    raw = execution.divergence
    try:
        fields = dict(part.split("=", 1) for part in raw.split(";"))
    except ValueError:
        return raw
    states = BY_PROCESS[execution.process_key].state_labels()
    if "unmapped" in fields:
        return gettext("Source state %(state)s is not mapped.") % {
            "state": states.get(fields["unmapped"], fields["unmapped"])
        }
    if not {"source", "observed", "active"} <= fields.keys():
        return raw
    nodes = reference.localized(reference.get(execution.process_key)).get("nodes", [])
    names = {node["id"]: node["name"] for node in nodes}
    active = [names.get(activity, activity) for activity in fields["active"].split(",") if activity]
    return gettext("Source record is %(source)s; observed %(observed)s.") % {
        "source": states.get(fields["source"], fields["source"]) or gettext("deleted"),
        "observed": ", ".join(
            [str(dict(ExecutionState.choices).get(fields["observed"], fields["observed"])), *active]
        ),
    }


def maintain() -> dict:
    return {
        "recovered": recover(since=timezone.now() - RECOVERY_WINDOW),
        "rebuilt": rebuild_pending(),
        **reconcile(),
    }


def freshness() -> dict:
    last = (
        BackgroundJob.objects.filter(job_type=JOB_TYPE, status="SUCCEEDED")
        .order_by("-finished_at")
        .values_list("finished_at", flat=True)
        .first()
    )
    return {"maintained_at": last, "stale": last is None or timezone.now() - last > STALE_AFTER}


# Authorization --------------------------------------------------------------


def executions(actor, process_key: str, *, analysis: bool = True):
    """Executions of one process the actor may read; the only entry point for every view and aggregate."""
    instrumentation = instrumented(process_key)
    scope = scope_queryset if analysis else authorized_queryset
    return restricted(
        scope(ProcessExecution.objects.filter(process_key=process_key), actor, roles=instrumentation.roles),
        actor,
        process_key,
    )


def restricted(queryset, actor, process_key: str):
    """Narrow executions to the records the domain lets the actor read, where unit scope is not enough."""
    visible = getattr(instrumented(process_key), "visible", None)
    records = visible(actor) if visible else None
    if records is None:
        return queryset
    if connection.vendor == "postgresql":  # uuid::varchar is str(uuid), so the database compares them
        return queryset.filter(
            subject_id__in=records.annotate(_subject=Cast("pk", CharField())).values("_subject")
        )
    # SQLite stores UUIDs without dashes; its lists stay small (development and tests).
    return queryset.filter(subject_id__in=[str(pk) for pk in records.values_list("pk", flat=True)])


def operations(actor, process_key: str, *, analysis: bool = True):
    """Counted operations of a volume workflow the actor may read; records without a unit need global scope."""
    scope = scope_queryset if analysis else authorized_queryset
    return scope(
        OperationalEvent.objects.filter(process_key=process_key), actor, roles=BY_PROCESS[process_key].roles
    )


def volume(queryset, start: date, end: date, *, months: int = 12, today: date | None = None) -> dict:
    """Operations per catalog task in [start, end], and per month over the last ``months`` months."""
    since, until = period_bounds(start, end)
    in_period = queryset.filter(occurred_at__gte=since, occurred_at__lt=until)
    by_task = dict(in_period.values("task_key").annotate(count=Count("pk")).values_list("task_key", "count"))
    today = today or timezone.localdate()
    first = date(today.year, today.month, 1)
    for _index in range(months - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    zone = timezone.get_current_timezone()
    per_month = Counter(
        {
            timezone.localtime(month, zone).date() if isinstance(month, datetime) else month: count
            for month, count in queryset.filter(occurred_at__gte=period_bounds(first, today)[0])
            .annotate(month=TruncMonth("occurred_at", tzinfo=zone))
            .values("month")
            .annotate(count=Count("pk"))
            .values_list("month", "count")
        }
    )
    series, cursor = [], first
    while cursor <= today:
        series.append({"month": cursor, "count": per_month[cursor]})
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    observed_since = queryset.aggregate(first=Min("occurred_at"))["first"]
    return {
        "by_task": by_task,
        "total": sum(by_task.values()),
        "series": series,
        "observed_since": observed_since,
        "period_before_coverage": observed_since is None or observed_since > since,
    }


# Alerts -----------------------------------------------------------------------

ALERT_KEY = "process-overdue"
ESCALATE_AT = 7  # days past the target from which the process owner is notified too


def _alert_link(user, execution: ProcessExecution, *, can_open_execution: bool) -> str:
    """Link an overdue alert only to a page the recipient is authorized to open."""
    from django.urls import reverse

    if can_open_execution:
        return reverse("management:process-execution-detail", args=[execution.pk])
    if execution.subject_type == "governance.processinstance":
        from governance.bpms_models import LIVE_STATES, ProcessToken
        from work.models import TERMINAL_TASK_STATUSES, Task
        from work.permissions import can_view_task

        try:
            token_ids = [
                str(pk)
                for pk in ProcessToken.objects.filter(
                    instance_id=execution.subject_id, state__in=LIVE_STATES
                ).values_list("pk", flat=True)
            ]
        except (ValueError, ValidationError):
            token_ids = []
        if token_ids:
            task = (
                Task.objects.filter(
                    source_type="governance.processtoken",
                    source_object_id__in=token_ids,
                    assignee=user,
                )
                .exclude(status__in=TERMINAL_TASK_STATUSES)
                .first()
            )
            if task is not None and can_view_task(user, task):
                return reverse("management:task-detail", args=[task.pk])
    return ""


def _notify_late_work(users, alerts, process_key, pending):
    from core.models import NotificationSeverity
    from core.review import notify

    # Look up existing notices before loading recipients and checking record access.
    for keys in batched(tuple(pending), 500, strict=False):
        for key in alerts.filter(dedup_key__in=keys).values_list("dedup_key", flat=True):
            pending.pop(key)
    by_recipient = defaultdict(list)
    for key, (recipient, execution, where, elapsed, target) in pending.items():
        by_recipient[recipient].append((key, execution, where, elapsed, target))
    for recipient, user in users.in_bulk(by_recipient).items():
        notices = by_recipient[recipient]
        with read_capability_snapshot(user):
            readable = set()
            if process_key in readable_processes(user):
                scope = executions(user, process_key, analysis=False)
                for ids in batched({execution.pk for _, execution, *_ in notices}, 500, strict=False):
                    readable.update(scope.filter(pk__in=ids).values_list("pk", flat=True))
            for key, execution, where, elapsed, target in notices:
                notify(
                    user,
                    key=key,
                    title=gettext("Work past its target: %(record)s") % {"record": execution.subject_label},
                    message=ngettext(
                        "%(where)s has taken %(elapsed)s days; the target is %(target)s day.",
                        "%(where)s has taken %(elapsed)s days; the target is %(target)s days.",
                        target,
                    )
                    % {"where": where, "elapsed": math.ceil(elapsed), "target": target},
                    link=_alert_link(user, execution, can_open_execution=execution.pk in readable),
                    severity=NotificationSeverity.WARNING,
                )


def alert_overdue(*, now: datetime | None = None) -> dict:
    """Notify who holds work past its target, and settle the notices of work that no longer is.

    The responsible for each late stay gets one notice per milestone (0, 7 and 30 days late). The owner of
    the supporting organizational process gets one notice per workflow once some of their late work is
    ``ESCALATE_AT`` days late: it counts the late executions, is updated in place and becomes unread again
    only when those counts change. Without a target there is no alert, so the domains' own deadline
    reminders are not repeated.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Prefetch
    from django.urls import reverse

    from core.models import Notification, NotificationSeverity
    from core.review import notify, overdue_milestone

    now = now or timezone.now()
    all_targets = defaultdict(dict)
    for key, activity, target_days in ActivityTarget.objects.values_list(
        "process_key", "activity", "target_days"
    ):
        if instrumented(key) and not counted_by_volume(key):
            all_targets[key][activity] = target_days
    users = get_user_model().objects.filter(is_active=True)
    alerts = Notification.objects.filter(dedup_key__startswith=f"{ALERT_KEY}:")
    already = alerts.count()
    late_work, late_summaries, updated = set(), set(), 0
    for key, targets_ in all_targets.items():
        found = source(key)
        if found is None:
            continue
        names = {node: row["name"] for node, row in found["nodes"].items()}
        owners_by_unit, owner_late, owner_week = {}, defaultdict(set), defaultdict(set)
        pending = {}
        open_stays = Prefetch(
            "occurrences",
            queryset=ActivityOccurrence.objects.filter(exited_at__isnull=True),
            to_attr="open_stays",
        )
        for execution in overdue(
            ProcessExecution.objects.filter(process_key=key), targets_, now=now
        ).prefetch_related(open_stays):
            responsible = {stay.responsible_id for stay in execution.open_stays if stay.responsible_id}
            items = [
                (
                    stay.activity,
                    stay.attempt,
                    days(now - stay.entered_at),
                    targets_[stay.activity],
                    {stay.responsible_id},
                )
                for stay in execution.open_stays
                if targets_.get(stay.activity) and days(now - stay.entered_at) > targets_[stay.activity]
            ]
            if whole := targets_.get(""):
                if (at := execution.started_at or execution.first_event_at) is not None:
                    age = days(now - at)
                    if age > whole:
                        items.append(("", execution.cycle, age, whole, responsible))
            if items and execution.unit_id not in owners_by_unit:
                owners_by_unit[execution.unit_id] = owner_for(key, execution.unit_id)
            owner = owners_by_unit.get(execution.unit_id)
            for activity, attempt, elapsed, target, recipients in items:
                milestone = overdue_milestone(int(elapsed - target))
                base = f"{ALERT_KEY}:{execution.pk}:{activity}:{attempt}:"
                late_work.add(base)
                recipients = {pk for pk in recipients if pk}
                if owner:
                    owner_late[owner].add(execution.pk)
                    if milestone >= ESCALATE_AT:
                        owner_week[owner].add(execution.pk)
                where = names.get(activity, activity) if activity else gettext("the whole execution")
                for recipient in recipients:
                    pending[f"{base}{milestone}:{recipient}"] = (recipient, execution, where, elapsed, target)
        _notify_late_work(users, alerts, key, pending)
        link = reverse("management:process-execution-list", args=[key]) + "?attention=overdue"
        for user in users.filter(pk__in=owner_week):
            summary = f"{ALERT_KEY}:owner:{key}:{user.pk}"
            late_summaries.add(summary)
            count = len(owner_late[user.pk])
            title = gettext("Late work in %(workflow)s") % {"workflow": found["name"]}
            message = ngettext(
                "%(count)s execution is past its target; %(week)s of them by a week or more.",
                "%(count)s executions are past their target; %(week)s of them by a week or more.",
                count,
            ) % {"count": count, "week": len(owner_week[user.pk])}
            current = alerts.filter(dedup_key__in=(summary, f"{summary}:settled")).first()
            if current is None:
                notify(
                    user,
                    key=summary,
                    title=title,
                    message=message,
                    link=link,
                    severity=NotificationSeverity.WARNING,
                )
            elif current.dedup_key != summary or (current.title, current.message) != (title, message):
                Notification.objects.filter(pk=current.pk).update(
                    dedup_key=summary, title=title, message=message, read_at=None, updated_at=now
                )
                updated += 1
    sent = alerts.count() - already
    stale = [
        pk
        for pk, dedup_key in alerts.filter(read_at=None).values_list("pk", "dedup_key")
        if not (
            dedup_key in late_summaries
            if dedup_key.startswith(f"{ALERT_KEY}:owner:")
            else dedup_key.rsplit(":", 2)[0] + ":" in late_work
        )
    ]
    Notification.objects.filter(pk__in=stale).update(read_at=now, updated_at=now)
    ended_summaries = [
        (pk, dedup_key)
        for pk, dedup_key in alerts.filter(dedup_key__startswith=f"{ALERT_KEY}:owner:")
        .exclude(dedup_key__endswith=":settled")
        .values_list("pk", "dedup_key")
        if dedup_key not in late_summaries
    ]
    for pk, dedup_key in ended_summaries:
        Notification.objects.filter(pk=pk).update(dedup_key=f"{dedup_key}:settled", updated_at=now)
    return {"sent": sent, "updated": updated, "settled": len(stale)}


# Owners and panel ---------------------------------------------------------------


def _linking_processes(queryset=None):
    """(unit id, owner, workflow keys) of organizational processes supported by iGovManager workflows."""
    from governance.models import ITProcess

    queryset = ITProcess.objects.all() if queryset is None else queryset
    # Filtered in Python: JSON containment differs between SQLite and PostgreSQL; these rows are few.
    return [
        (str(unit_id), owner, keys)
        for unit_id, owner, keys in queryset.exclude(workflow_keys=[]).values_list(
            "unit_id", "owner", "workflow_keys"
        )
    ]


def owner_for(process_key: str, unit_id) -> int | None:
    """Owner of the organizational process this workflow supports, nearest to the unit up its branch."""
    if process_key.startswith(EXECUTABLE):
        from governance.models import ITProcess

        try:
            return (
                ITProcess.objects.filter(pk=process_key.removeprefix(EXECUTABLE))
                .values_list("owner", flat=True)
                .first()
            )
        except (ValueError, ValidationError):
            return None
    if not unit_id:
        return None
    owners = {
        unit: owner for unit, owner, keys in _linking_processes() if process_key in keys and owner is not None
    }
    for unit in (str(unit_id), *unit_tree().ancestor_ids(unit_id)):
        if unit in owners:
            return owners[unit]
    return None


def owners(actor) -> dict[str, set[int]]:
    """Workflow -> owners of the organizational processes it supports that the actor can read."""
    from governance.services import bpm

    found = defaultdict(set)
    visible = bpm.processes(actor)
    for _unit, owner, keys in _linking_processes(visible):
        if owner is not None:
            for key in keys:
                found[key].add(owner)
    for pk, owner in executable_processes(visible).values_list("pk", "owner"):
        if owner is not None:
            found[f"{EXECUTABLE}{pk}"].add(owner)
    return found


def panel(actor, start: date, end: date) -> dict[str, dict]:
    """Health of every workflow the actor can monitor, from grouped queries.

    Workflows whose read capabilities reach the same units share one query set, so the number of queries grows
    with the distinct scopes the actor holds (usually one or two) and the workflows with a domain visibility
    rule, not with the workflows or their executions.
    """
    since, until = period_bounds(start, end)
    now = timezone.now()
    all_targets = defaultdict(dict)
    for key, activity, target_days in ActivityTarget.objects.values_list(
        "process_key", "activity", "target_days"
    ):
        all_targets[key][activity] = target_days
    scopes, groups = {}, defaultdict(list)
    for key in readable_processes(actor):
        roles = instrumented(key).roles
        if roles not in scopes:  # None: global reach; otherwise the units these capabilities reach
            scopes[roles] = (
                None
                if globally_scoped(actor, list(roles))
                else frozenset(permitted_unit_ids(actor, list(roles)))
            )
        # A workflow whose domain restricts records further is computed on its own.
        groups[scopes[roles], key if getattr(instrumented(key), "visible", None) else ""].append(key)

    def in_scope(queryset, units):
        # authorized_queryset over unit_id, resolved once per scope, then the request's analysis filter.
        return apply_active_unit_scope(
            queryset if units is None else queryset.filter(unit_id__in=units), actor
        )

    rows = {}
    for (units, own), keys in groups.items():
        volumes = [key for key in keys if counted_by_volume(key)]
        cases = [key for key in keys if key not in volumes]
        if volumes:
            counted = in_scope(OperationalEvent.objects.filter(process_key__in=volumes), units)
            totals = dict(
                counted.filter(occurred_at__gte=since, occurred_at__lt=until)
                .values("process_key")
                .annotate(total=Count("pk"))
                .values_list("process_key", "total")
            )
            for key in volumes:
                rows[key] = {"volume": True, "operations": totals.get(key, 0)}
        if not cases:
            continue
        scoped = in_scope(ProcessExecution.objects.filter(process_key__in=cases), units)
        if own:
            scoped = restricted(scoped, actor, own)
        completed = Q(state=ExecutionState.COMPLETED, ended_at__gte=since, ended_at__lt=until)
        complete_history = completed & Q(
            coverage=ExecutionCoverage.FULL, started_at__isnull=False, ended_at__isnull=False
        )
        figures = {
            row["process_key"]: row
            for row in scoped.values("process_key").annotate(
                running=Count("pk", filter=Q(state=ExecutionState.RUNNING)),
                completed=Count("pk", filter=completed),
                with_history=Count("pk", filter=complete_history),
                reworked=Count("pk", filter=complete_history & Q(rework_count__gt=0)),
                divergent=Count("pk", filter=~Q(divergence="")),
                oldest=Min(Coalesce("started_at", "first_event_at"), filter=Q(state=ExecutionState.RUNNING)),
                observed_since=Min("first_event_at"),
            )
        }
        timed = [key for key in cases if all_targets[key].get("")]
        within = Counter()
        for key, started, ended in scoped.filter(complete_history, process_key__in=timed).values_list(
            "process_key", "started_at", "ended_at"
        ):
            within[key] += days(ended - started) <= all_targets[key][""]
        for key in cases:
            row = figures.get(key, {})
            targets_ = all_targets[key]
            rows[key] = {
                "volume": False,
                "running": row.get("running", 0),
                "completed": row.get("completed", 0),
                "rework_rate": 100 * row["reworked"] / row["with_history"]
                if row.get("with_history")
                else None,
                "divergent": row.get("divergent", 0),
                "oldest_days": days(now - row["oldest"]) if row.get("oldest") else None,
                "observed_since": row.get("observed_since"),
                "has_targets": bool(targets_),
                # ponytail: one query per workflow with targets; group them if many workflows get targets.
                "overdue": overdue(scoped.filter(process_key=key), targets_, now=now).count()
                if targets_
                else None,
                "compliance": 100 * within[key] / row["with_history"]
                if targets_.get("") and row.get("with_history")
                else None,
            }
    return rows


def executable_processes(queryset):
    """The processes of ``queryset`` that run on the engine (they have a deployment)."""
    from governance.bpms_models import ProcessDeployment

    return queryset.filter(pk__in=ProcessDeployment.objects.values("process_id"))


def readable_processes(actor) -> list[str]:
    from governance.models import ITProcess

    reads = {}  # capability -> held; workflows share most of their capabilities
    for capability in {role for instrumentation in BY_PROCESS.values() for role in instrumentation.roles}:
        reads[capability] = has_action_capability(actor, capability, "read")
    executable = executable_processes(authorized_queryset(ITProcess.objects.all(), actor, roles=ENGINE.roles))
    return [
        *(
            key
            for key, instrumentation in BY_PROCESS.items()
            if any(reads[role] for role in instrumentation.roles)
        ),
        *(f"{EXECUTABLE}{pk}" for pk in executable.values_list("pk", flat=True)),
    ]


def unobserved(actor, process_key: str):
    """Open source records in the actor's scope that have no observed execution."""
    instrumentation = instrumented(process_key)
    if instrumentation is ENGINE or getattr(instrumentation, "volume", False):
        return ProcessExecution.objects.none()  # the engine observes every instance; volumes have no cases
    queryset = instrumentation.open_records(process_key)
    if instrumentation.unit_field:
        queryset = scope_queryset(
            queryset, actor, field=instrumentation.unit_field, roles=instrumentation.roles
        )
    elif not globally_scoped(actor, instrumentation.roles):
        queryset = queryset.none()  # records without a unit are visible to global readers only
    visible = getattr(instrumentation, "visible", None)
    if visible and (records := visible(actor)) is not None:
        queryset = queryset.filter(pk__in=records.values("pk"))
    # Compared as str(pk) in Python: SQL casts of UUIDs differ between backends (SQLite drops the dashes).
    # ponytail: loads open record ids; open states keep this small, move to a stored key if it grows.
    ids = [str(pk) for pk in queryset.values_list("pk", flat=True)]
    observed = set(
        ProcessExecution.objects.filter(
            process_key=process_key, subject_type=instrumentation.subject_type, subject_id__in=ids
        ).values_list("subject_id", flat=True)
    )
    return queryset.filter(pk__in=[pk for pk in ids if pk not in observed])


# Measures -------------------------------------------------------------------


def period_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """Inclusive local dates as an aware half-open interval."""
    zone = timezone.get_current_timezone()
    try:
        since = timezone.make_aware(datetime.combine(start, time.min), zone)
        since.astimezone(UTC)
    except OverflowError:
        since = datetime.min.replace(tzinfo=UTC)
    try:
        until = timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), zone)
        until.astimezone(UTC)
    except OverflowError:
        until = datetime.max.replace(tzinfo=UTC)
    return since, until


def days(delta: timedelta) -> float:
    return delta.total_seconds() / 86400


def percentile(values: list[float], fraction: float) -> float | None:
    """Linear interpolation between closest ranks (the inclusive method); None without data."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


FORMULAS = {
    OperationalMeasure.STARTED: _(
        "Executions whose start (draft creation) was observed in the period. Executions with partial history "
        "have no known start and are excluded."
    ),
    OperationalMeasure.COMPLETED: _("Executions whose completion event occurred in the period."),
    OperationalMeasure.CANCELLED: _("Executions discarded in the period."),
    OperationalMeasure.CYCLE_MEDIAN: _(
        "Median of (completion − start) in calendar days over executions completed in the period with complete "
        "history. Elapsed time, not effort."
    ),
    OperationalMeasure.CYCLE_P90: _(
        "90th percentile (linear interpolation) of (completion − start) in calendar days over executions "
        "completed in the period with complete history."
    ),
    OperationalMeasure.REWORK_RATE: _(
        "Completed executions with complete history and at least one return ÷ completed executions with complete "
        "history, in the period, × 100."
    ),
    OperationalMeasure.DEADLINE_COMPLIANCE: _(
        "Completed executions with complete history whose cycle time is within the execution target ÷ completed "
        "executions with complete history, in the period, × 100."
    ),
}
NO_TARGET = _("No execution target is set for this process, so compliance is not calculated.")


def compute(queryset, measure: str, start: date, end: date, *, target: int | None = None) -> dict:
    """One measure over a population with its formula, denominator, exclusions and population ids.

    ``target`` is the execution target in days, needed only for deadline compliance.
    """
    since, until = period_bounds(start, end)
    in_period = {"ended_at__gte": since, "ended_at__lt": until}
    if measure == OperationalMeasure.STARTED:
        rows = queryset.filter(coverage=ExecutionCoverage.FULL, started_at__gte=since, started_at__lt=until)
        excluded = queryset.filter(
            coverage=ExecutionCoverage.PARTIAL, first_event_at__gte=since, first_event_at__lt=until
        ).count()
        ids = list(rows.values_list("pk", flat=True))
        value, denominator = len(ids), len(ids)
    elif measure in {OperationalMeasure.COMPLETED, OperationalMeasure.CANCELLED}:
        state = (
            ExecutionState.COMPLETED if measure == OperationalMeasure.COMPLETED else ExecutionState.CANCELLED
        )
        ids = list(queryset.filter(state=state, **in_period).values_list("pk", flat=True))
        value, denominator, excluded = len(ids), len(ids), 0
    else:
        completed = queryset.filter(state=ExecutionState.COMPLETED, **in_period)
        rows = list(
            completed.filter(
                coverage=ExecutionCoverage.FULL, started_at__isnull=False, ended_at__isnull=False
            ).values_list("pk", "started_at", "ended_at", "rework_count")
        )
        excluded = completed.filter(coverage=ExecutionCoverage.PARTIAL).count()
        ids = [row[0] for row in rows]
        denominator = len(rows)
        if measure == OperationalMeasure.REWORK_RATE:
            value = 100 * sum(row[3] > 0 for row in rows) / denominator if denominator else None
        elif measure == OperationalMeasure.DEADLINE_COMPLIANCE:
            within = sum(days(row[2] - row[1]) <= target for row in rows) if target else 0
            value = 100 * within / denominator if denominator and target else None
        else:
            durations = [days(row[2] - row[1]) for row in rows]
            value = percentile(durations, 0.5 if measure == OperationalMeasure.CYCLE_MEDIAN else 0.9)
    return {
        "measure": measure,
        "label": OperationalMeasure(measure).label,
        "formula": NO_TARGET
        if measure == OperationalMeasure.DEADLINE_COMPLIANCE and not target
        else FORMULAS[measure],
        "target": target,
        "start": start,
        "end": end,
        "value": value,
        "denominator": denominator,
        "excluded": excluded,
        "population": [str(pk) for pk in ids],
    }


class _PgMedianAgeDays(Aggregate):
    function = "percentile_cont"
    template = "percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (%(expressions)s)) / 86400.0)"
    output_field = FloatField()


class _PgMaxAgeDays(Aggregate):
    function = "MAX"
    template = "MAX(EXTRACT(EPOCH FROM (%(expressions)s)) / 86400.0)"
    output_field = FloatField()


def summary(
    queryset, start: date, end: date, *, targets: dict | None = None, today: date | None = None
) -> dict:
    """Headline figures for a process over [start, end]; counts by start, completion and position differ."""
    today = today or timezone.localdate()
    since, until = period_bounds(start, end)
    targets = targets or {}
    measures = {
        measure: compute(queryset, measure, start, end, target=targets.get(""))
        for measure in OperationalMeasure.values
    }
    position = until if end < today else timezone.now()
    open_q = (Q(started_at__lt=position) | Q(started_at__isnull=True, first_event_at__lt=position)) & (
        Q(ended_at__isnull=True) | Q(ended_at__gte=position)
    )
    now = timezone.now()
    agg = queryset.aggregate(
        first=Min("first_event_at"),
        open_at=Count("pk", filter=open_q),
        partial=Count("pk", filter=Q(coverage=ExecutionCoverage.PARTIAL)),
        divergent=Count("pk", filter=~Q(divergence="")),
        running=Count("pk", filter=Q(state=ExecutionState.RUNNING)),
        running_partial=Count(
            "pk", filter=Q(state=ExecutionState.RUNNING, coverage=ExecutionCoverage.PARTIAL)
        ),
    )
    age_median = None
    age_max = None
    if agg["running"]:
        if connection.vendor == "postgresql":
            age_expr = ExpressionWrapper(
                Value(now, output_field=DateTimeField()) - Coalesce("started_at", "first_event_at"),
                output_field=DurationField(),
            )
            age_agg = (
                queryset.filter(state=ExecutionState.RUNNING)
                .filter(Q(started_at__isnull=False) | Q(first_event_at__isnull=False))
                .aggregate(age_median=_PgMedianAgeDays(age_expr), age_max=_PgMaxAgeDays(age_expr))
            )
            if age_agg["age_median"] is not None:
                age_median = max(0.0, float(age_agg["age_median"]))
                age_max = max(0.0, float(age_agg["age_max"]))
        else:
            running_times = queryset.filter(state=ExecutionState.RUNNING).values_list(
                "started_at", "first_event_at"
            )
            ages = [
                max(0.0, days(now - at))
                for started, first in running_times
                if (at := started or first) is not None
            ]
            age_median = percentile(ages, 0.5)
            age_max = max(ages) if ages else None
    completed_ids = measures[OperationalMeasure.COMPLETED]["population"]
    withdrawals = (
        (queryset.filter(pk__in=completed_ids).aggregate(total=Sum("withdrawal_count"))["total"] or 0)
        if completed_ids
        else 0
    )
    return {
        "measures": measures,
        "open_at": agg["open_at"],
        "open_now": end >= today,
        "open_position": position,
        "running": agg["running"],
        "running_partial": agg["running_partial"],
        "age_median": age_median,
        "age_max": age_max,
        "withdrawals": withdrawals,
        "observed_since": agg["first"],
        "period_before_coverage": agg["first"] is None or agg["first"] > since,
        "partial": agg["partial"],
        "divergent": agg["divergent"],
        "overdue": overdue(queryset, targets).count() if targets else None,
    }


def _suspended_bpms_q(field_prefix: str = "") -> Q | None:
    """Filter matching suspended BPMS ProcessInstances (never late/queued while paused)."""
    from governance.bpms_models import ProcessInstance

    paused = ProcessInstance.objects.filter(state=ProcessInstance.State.SUSPENDED)
    if not paused.exists():
        return None
    if connection.vendor == "postgresql":
        ids = paused.annotate(_subject=Cast("pk", CharField())).values("_subject")
        return Q(
            **{
                f"{field_prefix}subject_type": "governance.processinstance",
                f"{field_prefix}subject_id__in": ids,
            }
        )
    return Q(
        **{
            f"{field_prefix}subject_type": "governance.processinstance",
            f"{field_prefix}subject_id__in": [str(pk) for pk in paused.values_list("pk", flat=True)],
        }
    )


def stays(queryset, start: date, end: date, *, targets: dict | None = None) -> list[dict]:
    """Per activity: finished stays in the period and the current queue with its ages, against its target."""
    targets = targets or {}
    since, until = period_bounds(start, end)
    now = timezone.now()
    finished, queued = defaultdict(list), defaultdict(list)
    active_q = Q(exited_at__isnull=True, execution__state=ExecutionState.RUNNING)
    if (suspended := _suspended_bpms_q("execution__")) is not None:
        active_q &= ~suspended
    rows = ActivityOccurrence.objects.filter(execution__in=queryset).filter(
        Q(exited_at__gte=since, exited_at__lt=until) | active_q
    )
    for activity, entered, exited in rows.values_list("activity", "entered_at", "exited_at"):
        (finished if exited else queued)[activity].append(days((exited or now) - entered))
    activities = sorted(set(finished) | set(queued) | {activity for activity in targets if activity})
    rows = []
    for activity in activities:
        target = targets.get(activity)
        done, waiting = finished[activity], queued[activity]
        rows.append(
            {
                "activity": activity,
                "finished": len(done),
                "median": percentile(done, 0.5),
                "p80": percentile(done, 0.8),  # executable processes show it, as flows did
                "p90": percentile(done, 0.9),
                "queue": len(waiting),
                "oldest": max(waiting) if waiting else None,
                "target": target,
                "within": 100 * sum(stay <= target for stay in done) / len(done) if target and done else None,
                "overdue": sum(stay > target for stay in waiting) if target else None,
            }
        )
    return rows


def overdue(queryset, targets: dict, *, now: datetime | None = None):
    """Running executions past a target: waiting in an activity longer than its target, or older than the
    execution target. Partial histories count from their first observed event."""
    now = now or timezone.now()
    late = Q()
    for activity, target in targets.items():
        if activity:
            late |= Q(
                occurrences__activity=activity,
                occurrences__exited_at__isnull=True,
                occurrences__entered_at__lt=now - timedelta(days=target),
            )
    if whole := targets.get(""):
        cut = now - timedelta(days=whole)
        late |= Q(started_at__lt=cut) | Q(started_at__isnull=True, first_event_at__lt=cut)
    if not late:
        return queryset.none()
    # A suspended process instance is not late while paused: its time counts again when it resumes.
    running = queryset.filter(late, state=ExecutionState.RUNNING)
    if (suspended := _suspended_bpms_q()) is not None:
        running = running.exclude(suspended)
    return running.distinct()


# Targets ----------------------------------------------------------------------


def targets(process_key: str) -> dict[str, int]:
    """Activity id ("" for the whole execution) -> target in calendar days."""
    return dict(ActivityTarget.objects.filter(process_key=process_key).values_list("activity", "target_days"))


def can_set_targets(actor) -> bool:
    """Targets apply to every unit's executions, so they need global process management."""
    return has_action_capability(actor, CapabilityCode.PROCESSES_MANAGE, "update", unit_id="")


@transaction.atomic
def set_targets(actor, process_key: str, values: dict[str, int | None]) -> None:
    """Replace the process's targets; a missing or empty value removes that target."""
    if not can_set_targets(actor):
        raise PermissionDenied
    found = source(process_key)
    if found is None or counted_by_volume(process_key):
        raise ValidationError(gettext("Choose a monitored process that tracks executions."))
    allowed = {""} | set(found["activities"])
    if set(values) - allowed:
        raise ValidationError(gettext("Targets apply only to the activities this process is observed in."))
    for activity, days_ in values.items():
        if days_ is None or days_ == "":
            for target in ActivityTarget.objects.filter(process_key=process_key, activity=activity):
                target.delete()  # one at a time, so each removal is audited
        else:
            if isinstance(days_, bool) or not isinstance(days_, int) or not 1 <= days_ <= 3650:
                raise ValidationError(gettext("A target is a whole number of days between 1 and 3650."))
            ActivityTarget.objects.update_or_create(
                process_key=process_key, activity=activity, defaults={"target_days": days_}
            )


def monthly_series(queryset, months: int = 12, *, today: date | None = None) -> list[dict]:
    """Completed executions and median cycle time per month (by completion date)."""
    today = today or timezone.localdate()
    first = date(today.year, today.month, 1)
    for _index in range(months - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    since, _until = period_bounds(first, today)
    buckets = defaultdict(list)
    counts = Counter()
    zone = timezone.get_current_timezone()
    for started, ended, coverage in queryset.filter(
        state=ExecutionState.COMPLETED, ended_at__gte=since
    ).values_list("started_at", "ended_at", "coverage"):
        key = timezone.localtime(ended, zone).date().replace(day=1)
        counts[key] += 1
        if coverage == ExecutionCoverage.FULL and started is not None and ended is not None:
            buckets[key].append(days(ended - started))
    series, cursor = [], first
    while cursor <= today:
        series.append(
            {
                "month": cursor,
                "completed": counts[cursor],
                "median": statistics.median(buckets[cursor]) if buckets[cursor] else None,
                "with_history": len(buckets[cursor]),
            }
        )
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    return series


# Institutional measurements --------------------------------------------------


def _digest(measure, value: Decimal, population) -> str:
    return hashlib.sha256(
        json.dumps(
            {"measure": measure, "value": str(value), "population": sorted(population)},
            sort_keys=True,
        ).encode()
    ).hexdigest()


def operational_origin(actor, process, key: str, measure: str, start: date, end: date) -> dict:
    """Frozen evidence of a workflow measure, to open an improvement of the organizational process it supports.

    The population is the one a prepared measurement uses: the workflow's executions in the process unit's branch.
    """
    if counted_by_volume(key) or not supports(process, key):
        raise ValidationError(gettext("Choose a monitored workflow that supports this process."))
    if measure not in OperationalMeasure.values:
        raise ValidationError(gettext("Choose a measure."))
    if not any(
        has_action_capability(actor, role, "read", unit_id=str(process.unit_id))
        for role in instrumented(key).roles
    ):
        raise PermissionDenied(gettext("You cannot read the executions this measurement is based on."))
    if end < start or end > timezone.localdate():
        raise ValidationError(gettext("Choose a period that has already started and ends by today."))
    target = targets(key).get("")
    result = compute(institutional_population(process, key), measure, start, end, target=target)
    if result["value"] is None:
        raise ValidationError(
            gettext("No observed executions support this measure in the period; there is nothing to measure.")
        )
    value = Decimal(str(round(result["value"], 4)))
    return {
        "kind": "operational",
        "process_key": key,
        "measure": measure,
        "period": [start.isoformat(), end.isoformat()],
        "value": str(value),
        "target": target,
        "population": result["denominator"],
        "excluded": result["excluded"],
        "computed_at": timezone.now().isoformat(),
        "digest": _digest(measure, value, result["population"]),
    }


def origin_text(snapshot: dict) -> str:
    """The frozen operational evidence of an improvement, in the reader's language."""
    found = source(snapshot["process_key"])
    text = gettext(
        "%(measure)s of %(workflow)s from %(start)s to %(end)s: %(value)s over %(population)s executions."
    ) % {
        "measure": OperationalMeasure(snapshot["measure"]).label,
        "workflow": found["name"] if found else snapshot["process_key"],
        "start": snapshot["period"][0],
        "end": snapshot["period"][1],
        "value": snapshot["value"],
        "population": snapshot["population"],
    }
    if snapshot["measure"] == OperationalMeasure.DEADLINE_COMPLIANCE:
        text += " " + gettext("Execution target: %(target)s days.") % {"target": snapshot["target"]}
    return text


def institutional_population(process, workflow_key=None):
    """Executions of a supporting workflow in the organizational unit's branch."""
    return ProcessExecution.objects.filter(
        process_key=workflow_key or process.reference_key,
        unit_id__in=unit_tree().descendant_ids([process.unit_id]),
    )


@transaction.atomic
def prepare_measurement(indicator, actor, period_start: date, period_end: date) -> IndicatorMeasurement:
    """Draft a measurement from observed executions; review and approval follow the existing workflow."""
    from governance.services.oversight import INDICATOR_WRITE_ROLES, _can_action

    AuditEvent.lock_trail()  # audit lock before row lock (matches audited measurement creation)
    indicator = (
        PerformanceIndicator.objects.select_for_update(of=("self",))
        .select_related("process")
        .get(pk=indicator.pk)
    )
    if not _can_action(actor, INDICATOR_WRITE_ROLES, "create", indicator.unit_id):
        raise PermissionDenied(
            gettext("The user does not have permission {value0} in this scope.").format(value0="create")
        )
    if not indicator.active:
        raise ValidationError(gettext("Inactive indicators cannot receive new measurements."))
    source = getattr(indicator, "operational_source", None)
    process = indicator.process
    key = (source.workflow_key or process.reference_key) if source and process else ""
    if not process or counted_by_volume(key) or not supports(process, key):
        raise ValidationError(gettext("This indicator is not linked to an instrumented process."))
    instrumentation = instrumented(key)
    if not any(
        has_action_capability(actor, role, "read", unit_id=str(process.unit_id))
        for role in instrumentation.roles
    ):
        raise PermissionDenied(gettext("You cannot read the executions this measurement is based on."))
    # ponytail: no validate_measurement_period here; the window is whatever executions were observed
    # in and the computation records it. Align it to the periodicity if prepared windows must match it.
    if period_end < period_start or period_end >= timezone.localdate():
        raise ValidationError(gettext("Choose a closed period that ended before today."))
    if IndicatorMeasurement.objects.filter(
        indicator=indicator, period_start=period_start, period_end=period_end
    ).exists():
        raise ValidationError(gettext("A measurement already exists for this period."))
    population = institutional_population(process, key)
    target = targets(key).get("")
    result = compute(population, source.measure, period_start, period_end, target=target)
    if result["value"] is None:
        raise ValidationError(
            gettext("No observed executions support this measure in the period; there is nothing to measure.")
        )
    first = population.aggregate(first=Min("first_event_at"))["first"]
    since, _until = period_bounds(period_start, period_end)
    coverage = {
        "observed_since": first.isoformat() if first else None,
        "period_fully_observed": bool(first and first <= since),
        "excluded_partial": result["excluded"],
        "target_days": target,
        "catalog_version": getattr(definition_for(key), "catalog_version", ""),
    }
    value = Decimal(str(round(result["value"], 4)))
    digest = _digest(source.measure, value, result["population"])
    notes = gettext(
        "Prepared from observed executions. Formula: %(formula)s Denominator: %(denominator)s."
    ) % {
        "formula": result["formula"],
        "denominator": result["denominator"],
    }
    if not coverage["period_fully_observed"]:
        notes += " " + gettext("Collection started after the beginning of the period; coverage is partial.")
    measurement = IndicatorMeasurement(
        indicator=indicator,
        period_start=period_start,
        period_end=period_end,
        actual_value=value,
        source_reference=f"process-monitoring:{key}:{source.measure}:{digest[:16]}",
        notes=notes,
        measured_by=actor,
    )
    measurement.full_clean()
    measurement.save()
    MeasurementComputation.objects.create(
        measurement=measurement,
        process_key=key,
        measure=source.measure,
        formula=str(result["formula"]),
        value=value,
        population=result["population"],
        denominator=result["denominator"],
        excluded=result["excluded"],
        coverage=coverage,
        digest=digest,
    )
    return measurement


def recomputed(computation: MeasurementComputation, process) -> dict:
    """The same calculation over today's events, to show whether a frozen value would now differ."""
    measurement = computation.measurement
    result = compute(
        institutional_population(process, computation.process_key),
        computation.measure,
        measurement.period_start,
        measurement.period_end,
        target=computation.coverage.get("target_days"),  # the target in force when it was prepared
    )
    value = None if result["value"] is None else Decimal(str(round(result["value"], 4)))
    return {"value": value, "differs": value != computation.value, "population": result["population"]}
