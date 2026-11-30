"""BPM orchestration with scoped, repeatable referrals to existing workflows."""

import hashlib
import xml.etree.ElementTree as ET
from datetime import timedelta
from urllib.parse import urlencode

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, Q, Value, When
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.holders import holds
from core.models import AuditEvent, CapabilityCode, NotificationSeverity
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    scope_queryset,
)
from core.review import notify, record_transition, request_subject, reviewer_queryset, settle_requests
from core.unit_scope import authorization_only
from core.xml_safe import XMLParseError, safe_xml_fromstring
from governance import models as m
from governance.bpm_models import (
    BPM_TARGETS,
    ProcessBaselineAdoption,
    ProcessCycle,
    ProcessDelivery,
    ProcessModelRevision,
)
from governance.performance import MET, evaluate
from governance.services import (
    architecture,
    bpm_steps,
    bpmn_ids,
    bpms_compile,
    planning_value,
    service_management,
)
from work.models import TaskStatus

CAP = CapabilityCode.PROCESSES_MANAGE
BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
NS = {"b": BPMN}
TERMINAL = {"CLOSED", "CANCELLED"}
ROUTING = {"ANALYZE", "DESIGN", "IMPLEMENT"}  # states in which referrals can still be resolved
CONTEXT = {"risk", "control", "continuity", "contract", "practice", "improvement", "demand", "program"}
LABELS = {
    "improvement": gettext_lazy("Improvement"),
    "task": gettext_lazy("Task"),
    "project": gettext_lazy("Project"),
    "program": gettext_lazy("Program"),
    "demand": gettext_lazy("Planning need"),
    "change": gettext_lazy("Change"),
    "stage": gettext_lazy("Release stage"),
    "transition": gettext_lazy("Architecture transition"),
    "handover": gettext_lazy("Operational handover"),
    "risk": gettext_lazy("Risk"),
    "control": gettext_lazy("Control"),
    "continuity": gettext_lazy("Continuity plan"),
    "contract": gettext_lazy("Contract"),
    "practice": gettext_lazy("Process practice"),
}
_PURPOSE_LABELS = {"AS_IS": gettext_lazy("AS IS"), "TO_BE": gettext_lazy("TO BE")}
# Who can create each destination: a pending referral goes to one of them (but an improvement,
# paired with its task, stays with the cycle).
REFERRAL_CAPABILITIES = {
    "task": CapabilityCode.TASKS_MANAGE,
    "project": CapabilityCode.PROJECTS_MANAGE,
    "program": CapabilityCode.PROGRAMS_MANAGE,
    "change": CapabilityCode.CHANGES_MANAGE,
    "improvement": CapabilityCode.GOVERNANCE_MANAGE,
    "demand": CapabilityCode.PLANNING_MANAGE,
}


def _authorized_processes(actor, action="read"):
    rows = authorized_queryset(
        m.ITProcess.objects.select_related("unit", "owner"),
        actor,
        roles=(CAP, CapabilityCode.PROCESSES_REVIEW),
    )
    return rows if action == "read" else rows.filter(CapabilityGrants(actor).scope_q(CAP, action))


def processes(actor, action="read"):
    rows = scope_queryset(
        m.ITProcess.objects.select_related("unit", "owner"),
        actor,
        roles=(CAP, CapabilityCode.PROCESSES_REVIEW),
    )
    # Pickers of write targets offer only processes whose unit allows the action.
    return rows if action == "read" else rows.filter(CapabilityGrants(actor).scope_q(CAP, action))


def visible(actor):
    # Authorization only: analysis scope filters collection endpoints on the cycle's own unit,
    # never dropping a cycle whose participating processes are authorized in another unit.
    with authorization_only(actor):
        allowed = _authorized_processes(actor)
        measurements = related(actor, m.IndicatorMeasurement)
    return (
        ProcessCycle.objects.filter(process__in=allowed)
        .filter(Q(origin_measurement__isnull=True) | Q(origin_measurement__in=measurements))
        .exclude(participants__in=m.ITProcess.objects.exclude(pk__in=allowed))
        .select_related("process", "owner", "baseline", "selected")
        .distinct()
    )


def require(actor, cycle, action="update"):
    architecture.require_module("processes")
    with authorization_only(actor):
        if (
            cycle.origin_measurement_id
            and not related(actor, m.IndicatorMeasurement).filter(pk=cycle.origin_measurement_id).exists()
        ):
            raise PermissionDenied(_("The originating measurement is outside your access."))
        ids = [cycle.process_id]
        if not cycle._state.adding:
            ids += list(cycle.participants.values_list("pk", flat=True))
        rows = list(_authorized_processes(actor).filter(pk__in=ids))
    if (
        len(rows) != len(set(ids))
        or not actor.is_active
        or any(not has_action_capability(actor, CAP, action, unit_id=str(p.unit_id)) for p in rows)
    ):
        raise PermissionDenied(_("You cannot perform this process action in the participating units."))


def _may(actor, cycle, action) -> bool:
    try:
        require(actor, cycle, action)
    except PermissionDenied:
        return False
    return True


def can_read_cycle(user, cycle) -> bool:
    """The cycle page's own rule: visible to the user and readable in every participating unit."""
    return visible(user).filter(pk=cycle.pk).exists() and _may(user, cycle, "read")


def may_route(user, cycle) -> bool:
    """Who can route the cycle's delivery work: update rights in every participating unit."""
    return _may(user, cycle, "update")


def may_edit(user, cycle) -> bool:
    """Who edits the cycle's models (``save_revision``, ``save_steps``): update rights in every participating
    unit."""
    return _may(user, cycle, "update")


def may_approve_model(user, revision) -> bool:
    """model_decision's rule: an approver in every participating unit who did not shape the model."""
    return user.pk not in model_authors(revision) and _may(user, revision.cycle, "approve")


def may_adopt(user, cycle) -> bool:
    """transition("adopt")'s rule: the process owner, with execution rights in every participating unit,
    of an active/planned/suspended process that does not go live through a release."""
    return (
        holds(user, cycle.process, "owner")
        and cycle.process.lifecycle not in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}
        and _may(user, cycle, "execute")
        and not cycle_requires_change(cycle)
    )


def requires_change(process) -> bool:
    """Critical processes, or those managing a critical service, go live only through a normal change
    and a release; the others by their owner (the impact criterion of the change policy)."""
    return (
        process.criticality == m.Criticality.CRITICAL
        or process.managed_services.filter(criticality=m.Criticality.CRITICAL)
        .exclude(lifecycle=m.Lifecycle.RETIRED)
        .exists()
    )


def cycle_requires_change(cycle) -> bool:
    """Frozen when the TO BE was approved, so lowering the criticality afterwards does not skip the board."""
    return bool(cycle.approval_snapshot.get("critical")) or requires_change(cycle.process)


def record_owner_change(process, actor, *, title, evidence, system=False):
    """Enter the owner's authorization in the change register as an implemented standard change; ``system``:
    the platform entered it in the owner's name, so the audit names no person."""
    now = timezone.now()
    change = m.ChangeAssessment(
        operational_class="STANDARD",
        owner_authorized_process=process,
        title=title[:220],
        description=evidence,
        unit_id=process.unit_id,
        owner=actor,
        requester=actor,
        planned_start=now,
        planned_end=now + timedelta(minutes=1),
        likelihood=1,
        status=m.ChangeStatus.IMPLEMENTED,
        decision_by=actor,
        decision_at=now,
        decision_notes=_("Authorized by the process owner."),
        implementation_notes=evidence,
    )
    change.clean()
    change.save()
    # Direct through rows: the scope of a change already implemented is otherwise frozen.
    m.ChangeAssessment.target_nodes.through.objects.create(
        changeassessment=change, topologynode=process.topology_node
    )
    record_transition(
        change,
        None if system else actor,
        "PROCESS_OWNER_AUTHORIZATION",
        metadata={"process": str(process.pk)},
    )
    return change


def may_verify(user, cycle) -> bool:
    """transition("verify")'s rule: a reviewer who neither owns nor created the cycle (nor owns the process)."""
    return user.pk not in {cycle.owner_id, cycle.process.owner_id, cycle.created_by_id} and _may(
        user, cycle, "review"
    )


def reviews_waiting(user):
    """Models in review and adopted improvements to verify that this user may decide.

    Their tasks wait in closed capability pools; the decision strip (grc_work.waiting_decisions)
    shows them to whoever model_decision and transition("verify") would accept.
    """
    models, measuring = [], []
    # The strip renders on every Tasks/home page: skip the per-row checks without the grant anywhere.
    approve, review = has_action_capability(user, CAP, "approve"), has_action_capability(user, CAP, "review")
    if not (approve or review):
        return models, measuring
    cycles = visible(user)
    if approve:
        models = [
            revision
            for revision in ProcessModelRevision.objects.filter(
                state="REVIEW", cycle__in=cycles, cycle__state__in=["ANALYZE", "DESIGN"]
            )
            .select_related("cycle")
            .order_by("updated_at")
            if may_approve_model(user, revision)
        ]
    if review:
        measuring = [
            cycle
            for cycle in cycles.filter(state="MEASURE")
            .exclude(owner=user)
            .exclude(process__owner=user)
            .exclude(created_by=user)
            .order_by("updated_at")
            if may_verify(user, cycle)
        ]
    return models, measuring


def _lock(cycle):
    # Reuse the existing cross-module lock order before row locks.
    from work.catalog_links import lock_catalog_links
    from work.project_services import lock_graph

    # access → architecture → graph → rows → release/audit: the engine also takes the graph before
    # the process row.
    architecture.lock()
    lock_graph()
    lock_catalog_links()
    return (
        ProcessCycle.objects.select_for_update(of=("self",))
        .select_related("process", "baseline", "selected", "owner")
        .get(pk=cycle.pk)
    )


def locked(actor, cycle, action="update", version=None):
    cycle = _lock(cycle)
    require(actor, cycle, action)
    if version is not None and cycle.version != version:
        raise ValidationError(
            _("This cycle changed. Reload before continuing; your changes were not applied.")
        )
    return cycle


def _sync_owner_task(cycle):
    from governance.services.grc_work import finish_task, pending_task

    # A destination manager's task lasts while the cycle can still take the referral.
    for row in cycle.deliveries.filter(assignee__isnull=False).select_related("assignee"):
        if cycle.state in ROUTING:
            pending_task(
                row,
                assignee=row.assignee,
                title=format_lazy(
                    gettext_lazy("Fulfil process referral ({kind}): {cycle}"),
                    kind=LABELS[row.kind],
                    cycle=cycle.title,
                ),
                url=reverse("management:bpm-referral-detail", args=[row.pk]),
                unit_id=cycle.unit_id,
                due_date=cycle.due_date,
                description=row.reason,
                domain="processos",
            )
        else:
            finish_task(row, cancelled=True)
    if cycle.state in TERMINAL:
        finish_task(cycle)
    elif cycle.state == "MEASURE":
        # The owner cannot verify effectiveness; the task waits for an independent reviewer.
        pending_task(
            cycle,
            required_capability=action_capability_candidates(CAP, "review")[0],
            title=format_lazy("{}: {}", gettext_lazy("Review improvement effectiveness"), cycle.title),
            url=reverse("management:bpm-cycle", args=[cycle.pk]),
            unit_id=cycle.unit_id,
            due_date=cycle.due_date,
            domain="processos",
        )
    else:
        pending_task(
            cycle,
            assignee=cycle.owner,
            title=format_lazy("{}: {}", gettext_lazy("Manage process improvement cycle"), cycle.title),
            url=reverse("management:bpm-cycle", args=[cycle.pk]),
            unit_id=cycle.unit_id,
            due_date=cycle.due_date,
            domain="processos",
        )


def _reset_reviews(cycle, *, notify_authors=True):
    """Close the review task of any revision bumped back to DRAFT and tell its submitter."""
    from governance.services.grc_work import finish_task

    revisions = list(cycle.revisions.filter(state="REVIEW"))
    for revision in revisions:
        finish_task(revision)
        if notify_authors:
            notify(
                revision.submitted_by,
                key=f"bpm-model-reset:{revision.pk}:{revision.version}:{revision.submitted_by_id}",
                title=gettext_lazy("Process model review reset"),
                message=gettext_lazy("The cycle changed; resubmit this model for review."),
                link=reverse("management:bpm-model", args=[revision.pk]),
                about=revision,
            )
    cycle.revisions.filter(state="REVIEW").update(state="DRAFT")


def changed(cycle, actor, action, **metadata):
    cycle.version += 1
    cycle.save()
    record_transition(cycle, actor, action, metadata=metadata)
    _sync_owner_task(cycle)


def _parse_xml_with_root(xml, *, complete=False):
    if not isinstance(xml, str) or len(xml.encode("utf-8")) > 2_000_000:
        raise ValidationError(_("BPMN files must be UTF-8 XML smaller than 2 MB."))
    if any(token in xml.upper() for token in ("<!DOCTYPE", "<!ENTITY")):
        raise ValidationError(_("XML entities and document types are not allowed."))
    try:
        root = safe_xml_fromstring(xml)
    except XMLParseError as exc:
        raise ValidationError(_("Invalid BPMN XML.")) from exc
    if root.tag != f"{{{BPMN}}}definitions" or not root.findall("b:process", NS):
        raise ValidationError(_("The file must contain BPMN 2.0 definitions and a process."))
    elements = list(root.iter("*"))
    if len(elements) > 10000:
        raise ValidationError(_("This diagram exceeds the 10,000 element limit."))
    for element in elements:
        if "id" in element.attrib and not element.attrib["id"].strip():
            raise ValidationError(_("BPMN element identifiers cannot be blank."))
        if element.tag.rsplit("}", 1)[-1].lower() in {"script", "import"}:
            raise ValidationError(_("Executable scripts and external imports are not supported."))
    ids = [e.get("id") for e in elements if e.get("id")]
    if len(ids) != len(set(ids)):
        raise ValidationError(_("BPMN element identifiers must be unique."))
    for container in elements:
        flows = container.findall("b:sequenceFlow", NS)
        local_ids = {e.get("id") for e in container if isinstance(e.tag, str) and e.get("id")}
        for flow in flows:
            if any(flow.get(attr) not in local_ids for attr in ("sourceRef", "targetRef")):
                raise ValidationError(
                    _("A sequence flow must connect elements in the same process or subprocess.")
                )
    outline = [
        {
            "id": e.get("id"),
            "kind": e.tag.rsplit("}", 1)[-1],
            "name": e.get("name", ""),
            "documentation": "\n".join(d.text or "" for d in e.findall("b:documentation", NS)),
        }
        for e in elements
        if e.tag.startswith("{" + BPMN + "}") and e.get("id")
    ]
    if complete:
        for process in root.findall("b:process", NS):
            if process.find("b:startEvent", NS) is None or process.find("b:endEvent", NS) is None:
                raise ValidationError(_("Include a start and end event before submitting this process."))
            if not process.findall("b:sequenceFlow", NS):
                raise ValidationError(_("Connect the process activities before submitting."))
    return outline, root


def parse_xml(xml, *, complete=False):
    outline, _root = _parse_xml_with_root(xml, complete=complete)
    return outline


def starter(process):
    root = ET.Element(
        "definitions",
        {
            "xmlns": BPMN,
            "xmlns:bpmndi": "http://www.omg.org/spec/BPMN/20100524/DI",
            "xmlns:dc": "http://www.omg.org/spec/DD/20100524/DC",
            "xmlns:di": "http://www.omg.org/spec/DD/20100524/DI",
            "id": "Definitions_1",
            "targetNamespace": "https://govtic.org/bpmn",
        },
    )
    p = ET.SubElement(root, "process", {"id": "Process_1", "name": process.name, "isExecutable": "false"})
    ET.SubElement(p, "documentation").text = process.purpose
    for kind, ident, name in (
        ("startEvent", "Start_1", _("Start")),
        ("task", "Task_1", process.name),
        ("endEvent", "End_1", _("End")),
    ):
        ET.SubElement(p, kind, {"id": ident, "name": name})
    for ident, source, target in (("Flow_1", "Start_1", "Task_1"), ("Flow_2", "Task_1", "End_1")):
        ET.SubElement(p, "sequenceFlow", {"id": ident, "sourceRef": source, "targetRef": target})
        ET.SubElement(next(e for e in p if e.get("id") == source), "outgoing").text = ident
        ET.SubElement(next(e for e in p if e.get("id") == target), "incoming").text = ident
    plane = ET.SubElement(
        ET.SubElement(root, "bpmndi:BPMNDiagram", {"id": "Diagram_1"}),
        "bpmndi:BPMNPlane",
        {"id": "Plane_1", "bpmnElement": "Process_1"},
    )
    for ident, x, y, w, h in (
        ("Start_1", 140, 120, 36, 36),
        ("Task_1", 240, 98, 160, 80),
        ("End_1", 460, 120, 36, 36),
    ):
        shape = ET.SubElement(plane, "bpmndi:BPMNShape", {"id": ident + "_di", "bpmnElement": ident})
        ET.SubElement(shape, "dc:Bounds", {"x": str(x), "y": str(y), "width": str(w), "height": str(h)})
    for ident, start, end in (("Flow_1", 176, 240), ("Flow_2", 400, 460)):
        edge = ET.SubElement(plane, "bpmndi:BPMNEdge", {"id": ident + "_di", "bpmnElement": ident})
        for x in (start, end):
            ET.SubElement(edge, "di:waypoint", {"x": str(x), "y": "138"})
    return ET.tostring(root, encoding="unicode")


def latest_baseline(process):
    adoption = ProcessBaselineAdoption.objects.filter(process=process).select_related("revision").first()
    return adoption.revision if adoption else None


@transaction.atomic
def start(
    actor,
    process,
    *,
    title,
    problem,
    expected_outcome,
    due_date,
    participants=(),
    indicator=None,
    target_value=None,
    previous=None,
    priority="NORMAL",
    priority_reason="",
    value_stream=None,
    origin_measurement=None,
    origin_operation=None,
    analysis="",
    baseline_evidence="",
):
    """``origin_operation`` is (workflow key, measure, start, end): a deviation seen in execution monitoring."""
    from governance.services import process_execution
    from work.catalog_links import lock_catalog_links
    from work.project_services import lock_graph

    architecture.lock()
    lock_graph()
    lock_catalog_links()
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    if process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
        raise ValidationError(_("A process being retired takes no new improvement cycles."))
    if process.owner_id is None:
        raise ValidationError(_("Select an active process owner before starting an improvement cycle."))
    cycle = ProcessCycle(
        process=process,
        unit=process.unit,
        owner=process.owner,
        created_by=actor,
        title=title,
        problem=problem,
        expected_outcome=expected_outcome,
        analysis=analysis,
        baseline_evidence=baseline_evidence,
        due_date=due_date,
        indicator=indicator,
        target_value=target_value,
        previous_cycle=previous,
        priority=priority,
        priority_reason=priority_reason,
        value_stream=value_stream,
    )
    require(actor, cycle, "create")
    if previous:
        try:
            previous = ProcessCycle.objects.select_for_update().get(pk=previous.pk)
        except ProcessCycle.DoesNotExist as exc:
            raise ValidationError(_("The source model belongs to another process.")) from exc
        if previous.process_id != process.pk:
            raise ValidationError(_("The source model belongs to another process."))
        if not visible(actor).filter(pk=previous.pk).exists():
            raise PermissionDenied(_("You cannot perform this process action in the participating units."))
        cycle.previous_cycle = previous
        existing = ProcessCycle.objects.filter(previous_cycle=previous).first()
        if existing:
            require(actor, existing, "read")
            return existing
    open_cycles = ProcessCycle.objects.filter(process=process).exclude(state__in=TERMINAL)
    if previous:
        open_cycles = open_cycles.exclude(pk=previous.pk)  # a follow-up replaces a stale cycle
    if open_cycles.exists():
        raise ValidationError(
            _(
                "This process already has an open improvement cycle. Continue it, or cancel it before starting another."
            )
        )
    for participant in participants:
        if not _authorized_processes(actor).filter(pk=participant.pk).exists() or not has_action_capability(
            actor, CAP, "create", unit_id=str(participant.unit_id)
        ):
            raise PermissionDenied
    if indicator and not related(actor, type(indicator)).filter(pk=indicator.pk).exists():
        raise PermissionDenied
    if value_stream and not planning_value.visible(actor, m.ValueStream).filter(pk=value_stream.pk).exists():
        raise PermissionDenied
    if origin_measurement:
        origin_measurement = (
            related(actor, m.IndicatorMeasurement)
            .select_related("indicator")
            .filter(pk=origin_measurement.pk)
            .first()
        )
        if origin_measurement is None:
            raise PermissionDenied
        if (
            origin_measurement.indicator.process_id != process.pk
            or origin_measurement.period_end > timezone.localdate()
        ):
            raise ValidationError(_("Use an approved measurement of this process as the origin."))
        if indicator and indicator.pk != origin_measurement.indicator_id:
            raise ValidationError(
                _("Keep the origin indicator when starting an improvement from a measurement.")
            )
        cycle.indicator = origin_measurement.indicator
        if target_value is None:
            cycle.target_value = cycle.indicator.target_value
        cycle.origin_measurement = origin_measurement
        if not cycle.baseline_evidence:
            cycle.baseline_evidence = _("Measurement on %(date)s: %(actual)s; target: %(target)s.") % {
                "date": origin_measurement.period_end,
                "actual": origin_measurement.actual_value,
                "target": cycle.indicator.target_value,
            }
        cycle.origin_snapshot = {
            "indicator": str(cycle.indicator_id),
            "name": cycle.indicator.name,
            "period_end": origin_measurement.period_end.isoformat(),
            "actual": str(origin_measurement.actual_value),
            "target": str(cycle.indicator.target_value),
            "result": origin_measurement.result,
        }
    if origin_operation and not origin_measurement:
        cycle.origin_snapshot = process_execution.operational_origin(actor, process, *origin_operation)
        if not cycle.baseline_evidence:
            cycle.baseline_evidence = process_execution.origin_text(cycle.origin_snapshot)
    cycle.baseline = latest_baseline(process)
    if cycle.baseline and not visible(actor).filter(pk=cycle.baseline.cycle_id).exists():
        raise PermissionDenied(_("The current baseline includes a restricted process scope."))
    # A planned process has no current practice to model: it is designed from the start.
    cycle.state = "DESIGN" if cycle.baseline or process.lifecycle == m.Lifecycle.PLANNED else "ANALYZE"
    cycle.scope_snapshot = {
        "name": process.name,
        "purpose": process.purpose,
        "inputs": process.inputs,
        "outputs": process.outputs,
    }
    cycle.save()
    cycle.participants.set(participants)
    # Carry over authoritative practice/risk context without making new copies.
    for kind, queryset in (
        ("practice", related(actor, m.ProcessPractice).filter(process=process)),
        ("risk", related(actor, m.GovernanceRisk).filter(processes=process)),
    ):
        for target in queryset:
            ProcessDelivery.objects.create(
                cycle=cycle,
                kind=kind,
                key=f"{kind}:{target.pk}",
                required=False,
                reason=_("Inherited from the process catalog."),
                created_by=actor,
                **{kind: target},
            )
    record_transition(cycle, actor, "BPM_STARTED")
    _sync_owner_task(cycle)
    _create_revision_locked(
        cycle,
        "TO_BE" if cycle.state == "DESIGN" else "AS_IS",
        actor=actor,
        author=actor,
    )
    if previous and previous.state not in TERMINAL:
        # The follow-up replaces the stale cycle, so the process keeps one open cycle.
        transition(
            actor,
            previous,
            "cancel",
            evidence=_("Replaced by a follow-up cycle against the current baseline."),
            version=None,
        )
    return cycle


def _create_revision_locked(cycle, purpose, *, actor, author, parent=None, semver=None):
    """Create a revision on an already-locked and authorized ``cycle``.

    ``actor`` is recorded in the cycle's audit trail; ``author`` owns the draft's authorship fields
    so an AS IS reviewer approving into TO BE stays independent for the TO BE review.
    """
    if cycle.state not in {"ANALYZE", "DESIGN"} or purpose not in {"AS_IS", "TO_BE"}:
        raise ValidationError(_("Models can be prepared during analysis and design."))
    if (
        purpose == "TO_BE"
        and not cycle.baseline_id
        and not cycle.light  # a simplified edit starts its list of steps from scratch
        and cycle.process.lifecycle != m.Lifecycle.PLANNED
    ):
        raise ValidationError(_("Verify the AS IS baseline first."))
    if purpose == "AS_IS" and cycle.baseline_id:
        raise ValidationError(_("This cycle already has its AS IS baseline."))
    parent = parent or (cycle.baseline if purpose == "TO_BE" else None)
    if parent and (parent.cycle_id != cycle.pk and parent.pk != cycle.baseline_id):
        raise ValidationError(_("Select a source revision from this cycle or its baseline."))
    xml = parent.xml if parent else cycle.process.reference_snapshot.get("xml")
    if not xml and cycle.light:  # one step the owner performs, for the steps editor
        name = cycle.process.name
        xml = bpm_steps.xml_from_steps(
            [{"code": "", "name": name, "performer": "owner"}], [], process_code="", name=name
        )
    xml = xml or starter(cycle.process)
    # The copy keeps its parent's element codes; anything else is coded from the process sequence.
    xml, id_map = _code_elements(cycle.process_id, xml, bpmn_ids.ids(parent.xml) if parent else set())
    revision = ProcessModelRevision.objects.create(
        semver=semver or "",
        cycle=cycle,
        parent=parent,
        purpose=purpose,
        title=f"{purpose.replace('_', ' ')} · {cycle.title}"[:220],
        xml=xml,
        digest=hashlib.sha256(xml.encode()).hexdigest(),
        created_by=author,
        edited_by=author,
    )
    if parent and parent.cycle_id == cycle.pk:
        for reference in parent.element_references.all():
            m.ProcessElementReference.objects.create(
                revision=revision,
                element_id=id_map.get(reference.element_id, reference.element_id),
                delivery=reference.delivery,
            )
    changed(
        cycle, actor, "BPM_MODEL_CREATED", revision=str(revision.pk), **({"id_map": id_map} if id_map else {})
    )
    return revision


@transaction.atomic
def create_revision(actor, cycle, purpose, parent=None, *, semver=None):
    cycle = locked(actor, cycle)
    return _create_revision_locked(cycle, purpose, actor=actor, author=actor, parent=parent, semver=semver)


def _code_elements(process_id, xml, known, *, root=None):
    """Codes the model elements under the process row lock (after the cycle's): (xml, {old id: new id})."""
    process = m.ITProcess.objects.select_for_update().get(pk=process_id)
    xml, counter, id_map = bpmn_ids.assign(xml, counter=process.next_element_seq, known=known, root=root)
    if counter != process.next_element_seq:  # an audited write only when a number was taken
        m.ITProcess.objects.filter(pk=process_id).update(next_element_seq=counter)
    return xml, id_map


@transaction.atomic
def save_revision(actor, revision, *, xml, version, title=None):
    cycle = locked(actor, revision.cycle)
    from governance.services.execution_authority import require_source_execution

    require_source_execution(cycle)
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    if cycle.state not in {"ANALYZE", "DESIGN"} or revision.state != "DRAFT":
        raise ValidationError(_("Only draft models in analysis or design can be edited."))
    if version != revision.version:
        raise ValidationError(
            _("Another editor saved this model. Download your work and reload before merging.")
        )
    outline, parsed_root = _parse_xml_with_root(xml)
    elements = {e["id"] for e in outline}
    if revision.element_references.exclude(element_id__in=elements).exists():
        raise ValidationError(_("Remove the activity's context links before deleting it from the diagram."))
    known = bpmn_ids.ids(revision.xml) | (bpmn_ids.ids(revision.parent.xml) if revision.parent_id else set())
    xml, id_map = _code_elements(cycle.process_id, xml, known, root=parsed_root)
    if id_map:  # only a legacy or hand-typed id is recoded; its links follow it
        revision.element_references.filter(element_id__in=id_map).update(
            element_id=Case(*(When(element_id=old, then=Value(new)) for old, new in id_map.items()))
        )
    revision.xml, revision.digest = xml, hashlib.sha256(xml.encode()).hexdigest()
    revision.version += 1
    revision.edited_by = actor
    if title:
        revision.title = title
    revision.save()
    record_transition(
        revision,
        actor,
        "BPM_MODEL_SAVED",
        metadata={"digest": revision.digest, **({"id_map": id_map} if id_map else {})},
    )
    return revision


def related(actor, model):
    if model is m.ITProcess:
        return processes(actor)
    if model is m.ArchitectureTransition:
        return architecture.visible(actor, model)
    if model is m.PlanningOperationalHandover:
        from governance.services.planning_assurance import related as assurance_related

        return assurance_related(actor, model)
    return planning_value.related(actor, model)


def validate_target(actor, cycle, target):
    if not related(actor, type(target)).filter(pk=target.pk).exists():
        raise PermissionDenied(_("This destination is outside your access."))
    unit = getattr(target, "unit_id", None)
    if target._meta.label_lower == "compliance.programcontrol":
        unit = target.baseline.program.unit_id
    elif isinstance(target, m.ReleaseStage):
        unit = target.release.unit_id
    elif isinstance(target, m.IndicatorMeasurement):
        unit = target.indicator.unit_id
    units = {cycle.unit_id, *cycle.participants.values_list("unit_id", flat=True)}
    if unit and unit not in units:
        raise ValidationError(
            _("Add the destination process to the cycle scope before linking another unit.")
        )


@transaction.atomic
def refer(
    actor,
    cycle,
    *,
    kind,
    reason,
    target=None,
    required=True,
    create=False,
    values=None,
    key=None,
    readiness_area=None,
    assignee=None,
):
    cycle = locked(actor, cycle)
    if kind not in BPM_TARGETS or not reason.strip():
        raise ValidationError(_("Select a destination and explain its purpose."))
    key = key or (
        f"{kind}:{target.pk}"
        if target
        else f"{kind}:{readiness_area}:primary"
        if readiness_area
        else f"{kind}:primary"
    )
    row = ProcessDelivery.objects.select_for_update().filter(cycle=cycle, key=key).first()
    if cycle.state not in {"ANALYZE", "DESIGN"} and not (cycle.state == "IMPLEMENT" and row):
        raise ValidationError(_("Return to design before changing implementation requirements."))
    readiness_area = row.readiness_area if readiness_area is None and row else readiness_area or ""
    if readiness_area and (
        readiness_area not in ProcessDelivery.ReadinessArea.values
        or kind not in {"task", "project", "change", "stage", "transition", "handover", "improvement"}
    ):
        raise ValidationError(_("Operational readiness must be supported by delivery work."))
    if row and row.kind != kind:
        raise ValidationError(_("Preserve the referral destination type."))
    if row and row.target:
        # A replay of the same request stays idempotent; a different request needs its own delivery.
        if (target is None and not (create and reason == row.reason)) or (
            target is not None and target.pk != row.target.pk
        ):
            raise ValidationError(_("This delivery already has a destination. Add another delivery instead."))
        if readiness_area != row.readiness_area:
            raise ValidationError(
                _("Preserve the referral readiness area. Create a new delivery requirement instead.")
            )
        validate_target(actor, cycle, row.target)
        return row
    if create:
        target = _create(actor, cycle, kind, key, values, reason)
    if target:
        _check_target(actor, cycle, kind, target)
    elif assignee and not referral_candidates(cycle, kind).filter(pk=assignee.pk).exists():
        raise ValidationError(_("Choose a destination manager who can create this record in the cycle unit."))
    row = row or ProcessDelivery(cycle=cycle, key=key, kind=kind, created_by=actor)
    if cycle.state == "IMPLEMENT" and (
        row.reason != reason or row.required != required or row.readiness_area != readiness_area
    ):
        raise ValidationError(_("Preserve the approved referral requirements."))
    row.reason, row.required, row.readiness_area = reason, required, readiness_area
    setattr(row, kind, target)
    previous = row.assignee
    row.assignee = None if target else assignee
    if not target:
        row.title = (values or {}).get("title", row.title)
    row.save()
    if previous and not row.assignee:
        from governance.services.grc_work import finish_task

        # Resolved at the cycle: the destination manager no longer has it to do.
        finish_task(row, cancelled=True)
    if kind == "improvement":
        task = None
        if target:
            if not target.task_id:
                service_management.create_improvement_task(actor=actor, record=target)
                target.refresh_from_db()
            task = target.task
        task_key = (
            f"{key}:task"
            if len(key) <= 95
            else f"{key[:82]}:{hashlib.sha256(key.encode()).hexdigest()[:12]}:task"
        )
        refer(
            actor,
            cycle,
            kind="task",
            reason=reason,
            target=task,
            required=True,
            key=task_key,
            readiness_area=readiness_area,
        )
        cycle.refresh_from_db()
    # A changed routing definition invalidates a pending design review.
    if cycle.state == "DESIGN":
        _reset_reviews(cycle)
    if row.assignee or target:
        # Assigned or resolved: the owner no longer has to route it.
        settle_requests(request_subject(row), recipient_id=cycle.owner_id)
    if row.assignee:
        notify(
            row.assignee,
            key=f"bpm-referral:{row.pk}:{row.assignee_id}:{cycle.version}",
            title=gettext_lazy("Process referral waiting for you"),
            message=format_lazy("{} · {}", LABELS[kind], cycle.title),
            link=reverse("management:bpm-referral-detail", args=[row.pk]),
            actor=actor,
            about=row,
        )
    elif not target:
        notify(
            cycle.owner,
            key=f"bpm-referral:{row.pk}",
            title=gettext_lazy("Process referral awaiting assignment"),
            message=gettext_lazy("Open the process cycle to assign the required delivery work."),
            link=reverse("management:bpm-cycle", args=[cycle.pk]),
            actor=actor,
            about=row,
        )
    _associate(actor, cycle, kind)
    # Who or what it went to names the step in the cycle history (R4-PROC-02).
    changed(
        cycle,
        actor,
        "BPM_REFERRED",
        referral=str(row.pk),
        kind=kind,
        assignee=str(row.assignee_id or ""),
        target=str(target.pk) if target else "",
    )
    return row


def referral_candidates(cycle, kind):
    """Who may receive a pending referral: people able to create its record in the cycle unit."""
    from work.permissions import eligible_users

    if kind not in REFERRAL_CAPABILITIES or kind == "improvement":
        return get_user_model().objects.none()
    return eligible_users({cycle.unit_id}, capability=REFERRAL_CAPABILITIES[kind], action="create")


def waits_for(user, row) -> bool:
    """The referral is still open and assigned to this user."""
    return row.assignee_id == user.pk and row.target is None and row.cycle.state in ROUTING


def can_fulfil(user, row):
    """The destination manager can still create or link the record of their open referral."""
    return bool(
        user.is_active
        and waits_for(user, row)
        and has_action_capability(
            user, REFERRAL_CAPABILITIES[row.kind], "create", unit_id=str(row.cycle.unit_id)
        )
    )


def contribution_title(reason):
    """A task does what its referral expects of it: the first line of the contribution names it.

    Cut to the referral page's title field (220), which Task.title (240) also holds.
    """
    return reason.strip().splitlines()[0][:220]


def _create(actor, cycle, kind, key, values, reason, manager=None):
    values = dict(values or {})
    if kind == "task":
        values.setdefault("title", contribution_title(reason))
    if kind == "project" and key != "project:primary":
        values.setdefault(
            "code", f"BPM-{cycle.pk.hex[:8]}-{hashlib.sha256(key.encode()).hexdigest()[:6]}".upper()
        )
    return create_destination(actor, cycle, kind, values, manager=manager, contribution=reason, key=key)


def _check_target(actor, cycle, kind, target):
    if target._meta.label_lower != BPM_TARGETS[kind].lower():
        raise ValidationError(_("The destination type does not match."))
    validate_target(actor, cycle, target)


def _associate(actor, cycle, kind):
    """Projects referred by a cycle join open programs it refers to when the actor can manage them."""
    if kind not in {"program", "project"}:
        return
    from work.models import TERMINAL_PROJECT_STATUSES
    from work.ppm_services import associate, can_manage
    from work.ppm_services import visible as ppm_visible

    projects = list(cycle.deliveries.exclude(project=None).select_related("project"))
    if not projects:
        return
    visible_projects = set(
        ppm_visible(actor, "project")
        .filter(pk__in=[row.project_id for row in projects])
        .values_list("pk", flat=True)
    )
    for program_row in cycle.deliveries.exclude(program=None).select_related("program"):
        program = program_row.program
        if program.status in TERMINAL_PROJECT_STATUSES or not can_manage(actor, program):
            continue
        for project_row in projects:
            if (
                project_row.project_id in visible_projects
                and not program.memberships.filter(project=project_row.project).exists()
            ):
                associate(actor=actor, parent=program, child=project_row.project)


def _open_referral(row):
    architecture.require_module("processes")
    cycle = _lock(row.cycle)
    row = ProcessDelivery.objects.select_for_update().get(pk=row.pk)
    row.cycle = cycle
    return cycle, row


@transaction.atomic
def fulfil_referral(actor, row, *, target=None, values=None):
    """The destination manager creates (from the referral) or links the record it asks for."""
    from governance.services.grc_work import finish_task

    cycle, row = _open_referral(row)
    if not can_fulfil(actor, row):
        raise PermissionDenied(_("This referral is not waiting for you."))
    if target is None:
        values = dict(values or {})
        if row.title and row.kind != "change":
            values.setdefault("title", row.title)
        # The destination manager who creates it manages it (R3-PROC-01).
        target = _create(actor, cycle, row.kind, row.key, values, row.reason, manager=actor)
    _check_target(actor, cycle, row.kind, target)
    setattr(row, row.kind, target)
    row.assignee = None
    row.save()
    finish_task(row, actor=actor)
    notify(
        cycle.owner,
        key=f"bpm-referral-fulfilled:{row.pk}",
        title=gettext_lazy("Process referral fulfilled"),
        message=format_lazy("{}: {}", LABELS[row.kind], str(target)),
        link=reverse("management:bpm-cycle", args=[cycle.pk]),
        actor=actor,
    )
    _associate(actor, cycle, row.kind)
    changed(
        cycle, actor, "BPM_REFERRAL_FULFILLED", referral=str(row.pk), kind=row.kind, target=str(target.pk)
    )
    return row


@transaction.atomic
def decline_referral(actor, row, reason):
    """The destination manager hands the referral back to the cycle owner, saying why."""
    from governance.services.grc_work import finish_task

    cycle, row = _open_referral(row)
    if not waits_for(actor, row):
        raise PermissionDenied(_("This referral is not waiting for you."))
    if not reason.strip():
        raise ValidationError(_("Explain why you decline this referral."))
    row.assignee = None
    row.save()
    finish_task(row, cancelled=True, actor=actor)
    notify(
        cycle.owner,
        key=f"bpm-referral-declined:{row.pk}:{actor.pk}:{cycle.version}",
        title=gettext_lazy("Process referral declined"),
        message=format_lazy("{} · {}: {}", LABELS[row.kind], cycle.title, reason),
        link=reverse("management:bpm-cycle", args=[cycle.pk]),
        actor=actor,
        # The owner routes it again (refer settles it).
        about=row,
    )
    changed(cycle, actor, "BPM_REFERRAL_DECLINED", referral=str(row.pk), reason=reason)
    return row


WAIVED = "WORKFLOW_BPM_REFERRAL_WAIVED"


def referral_events(cycle):
    """The latest routing event of each referral of the cycle (asked, fulfilled, declined or waived), by referral id."""
    events = (
        AuditEvent.objects.filter(
            object_type="governance.processcycle",
            object_id=str(cycle.pk),
            action__in=[
                "WORKFLOW_BPM_REFERRED",
                "WORKFLOW_BPM_REFERRAL_FULFILLED",
                "WORKFLOW_BPM_REFERRAL_DECLINED",
                WAIVED,
            ],
        )
        .select_related("actor")
        .order_by("pk")
    )
    return {(event.metadata or {}).get("referral"): event for event in events}


def standing(row, events, action):
    """The routing event the referral still stands on (a decline or a waiver): not routed again since."""
    event = events.get(str(row.pk))
    if row.target or row.assignee_id or not event or event.action != action:
        return None
    return event


def waivers(cycle):
    """Declined deliveries the cycle accepted not to carry out, by row id: they no longer block adoption."""
    rows = cycle.deliveries.filter(assignee=None, **{f"{kind}__isnull": True for kind in BPM_TARGETS})
    if not rows.exists():
        return {}
    events = referral_events(cycle)
    return {row.pk: event for row in rows if (event := standing(row, events, WAIVED))}


@transaction.atomic
def waive_referral(actor, row, reason):
    """Whoever routes the cycle accepts a decline: the delivery stops blocking adoption, the trail says why.

    The approved requirements stay as they were (no return to design); the waiver lasts until the
    delivery is routed again.
    """
    cycle = locked(actor, row.cycle)
    row = ProcessDelivery.objects.select_for_update().get(pk=row.pk, cycle=cycle)
    if cycle.state not in ROUTING or not standing(
        row, referral_events(cycle), "WORKFLOW_BPM_REFERRAL_DECLINED"
    ):
        raise ValidationError(_("Only a declined referral can be waived."))
    if not reason.strip():
        raise ValidationError(_("Explain why this delivery is waived."))
    # The decline asked the owner to route it again; accepting it settles that request.
    settle_requests(request_subject(row), recipient_id=cycle.owner_id)
    if cycle.state == "DESIGN":
        _reset_reviews(cycle)
    changed(cycle, actor, "BPM_REFERRAL_WAIVED", referral=str(row.pk), kind=row.kind, reason=reason)
    return row


def create_destination(
    actor, cycle, kind, values, *, manager=None, contribution="", key="improvement:primary"
):
    """``manager`` leads a created project or program (default: the cycle owner); ``contribution`` says what it delivers."""
    today = timezone.localdate()
    if kind in {"project", "program", "improvement", "task"} and cycle.due_date < today:
        raise ValidationError(_("Update the cycle target date before creating delivery work."))
    allowed = {
        "change": {"change_type", "planned_start", "planned_end", "likelihood"},
        "project": {"code", "approach", "title"},
        "program": {"title"},
        "task": {"project", "title"},
        "improvement": {"title"},
        "demand": {"title"},
    }
    if set(values) - allowed.get(kind, set()):
        raise ValidationError(_("Unsupported destination fields."))
    common = dict(unit=cycle.unit, title=values.get("title") or cycle.title, owner=cycle.owner)
    project = None
    if kind in {"improvement", "task"}:
        projects = list(cycle.deliveries.exclude(project=None).select_related("project")[:2])
        project = projects[0].project if len(projects) == 1 else None
        if project:
            validate_target(actor, cycle, project)
    if kind == "improvement":
        architecture.require_module("service-management")
        source_key = f"bpm:{cycle.pk}" if not key or key == "improvement:primary" else f"bpm:{cycle.pk}:{key}"
        if len(source_key) > 240:
            source_key = f"bpm:{cycle.pk}:{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        record = m.ServiceImprovement(
            **common,
            process=cycle.process,
            project=project,
            source_key=source_key,
            expected_result=cycle.expected_outcome,
            due_date=cycle.due_date,
        )
        service_management.require(actor, record, "create")
        record.save()
        record_transition(record, actor, "BPM_CREATED", metadata={"cycle": str(cycle.pk)})
        return record
    if kind == "task":
        from work.services import create_task

        architecture.require_module("tasks")
        target_project = values.get("project", project)
        if target_project is not None:
            validate_target(actor, cycle, target_project)
        task = create_task(
            actor=actor,
            title=common["title"],
            assignee=cycle.owner,
            unit=cycle.unit,
            project=target_project,
            description=f"{cycle.title}\n\n{cycle.problem}\n\n{cycle.expected_outcome}",
            due_date=cycle.due_date,
        )
        # Its delivery row links it to the cycle; the trail says it was made there.
        record_transition(task, actor, "BPM_CREATED", metadata={"cycle": str(cycle.pk)})
        return task
    if kind == "project":
        from work.services import create_project

        architecture.require_module("projects")
        return create_project(
            actor=actor,
            code=values.get("code") or f"BPM-{cycle.pk.hex[:10].upper()}",
            title=common["title"],
            description="\n\n".join(
                dict.fromkeys(filter(None, (cycle.problem, contribution, cycle.expected_outcome)))
            ),
            manager=manager or cycle.owner,
            unit=cycle.unit,
            planned_start=today,
            planned_end=cycle.due_date,
            approach=values.get("approach", "TRADITIONAL"),
        )
    if kind == "program":
        from work.ppm_services import save_group

        architecture.require_module("projects")
        architecture.require_module("ppm")
        return save_group(
            actor=actor,
            kind="program",
            values=dict(
                title=common["title"],
                description="\n\n".join(dict.fromkeys(filter(None, (cycle.problem, contribution)))),
                objective=cycle.expected_outcome,
                unit=cycle.unit,
                manager=manager or cycle.owner,
                planned_start=today,
                planned_end=cycle.due_date,
            ),
        )
    if kind == "demand":
        architecture.require_module("planning-cycles")
        record = m.PlanningDemand(
            **common,
            process=cycle.process,
            requester=actor,
            description=cycle.problem,
            justification=cycle.problem,
            expected_outcome=cycle.expected_outcome,
            category="OTHER",
            visibility="RESTRICTED",
        )
        planning_value.require(actor, record, "create")
        record.save()
        record_transition(record, actor, "BPM_CREATED", metadata={"cycle": str(cycle.pk)})
        return record
    if kind == "change":
        architecture.require_module("changes")
        if not has_action_capability(
            actor, CapabilityCode.CHANGES_MANAGE, "create", unit_id=str(cycle.unit_id)
        ):
            raise PermissionDenied
        record = m.ChangeAssessment(
            **common, requester=actor, description=cycle.problem + "\n\n" + cycle.expected_outcome, **values
        )
        record.full_clean(exclude=["external_reference"])
        record.save()
        record.target_nodes.set(
            m.TopologyNode.objects.filter(Q(process=cycle.process) | Q(process__in=cycle.participants.all()))
        )
        record_transition(record, actor, "BPM_CREATED", metadata={"cycle": str(cycle.pk)})
        return record
    raise ValidationError(_("Create this record in its owning workspace, then link it here."))


def target_url(row):
    """Where a delivery's destination record opens, or "" when it has none."""
    target = row.target
    if not target:
        return ""
    routes = {
        "improvement": ("service-management-detail", ["improvements", target.pk]),
        "practice": ("service-management-detail", ["practices", target.pk]),
        "task": ("task-detail", [target.pk]),
        "project": ("project-detail", [target.pk]),
        "program": ("ppm-detail", ["program", target.pk]),
        "demand": ("planning-value-detail", ["needs", target.pk]),
        "change": ("change-detail", [target.pk]),
        "stage": ("release-record", ["stages", target.pk]),
        "transition": ("architecture-detail", ["transitions", target.pk]),
        "handover": ("planning-handover", [target.action_id])
        if row.kind == "handover"
        else ("planning-list", []),
        "risk": ("risk-detail", [target.pk]),
        "continuity": ("continuity-detail", [target.pk]),
        "contract": ("contract-detail", [target.pk]),
    }
    route = routes.get(row.kind)
    return reverse("management:" + route[0], args=route[1]) if route else ""


def delivery_ready(row):
    target = row.target
    if target is None:
        return False
    if row.kind == "task":
        return target.status == TaskStatus.DONE
    if row.kind == "project":
        return target.status == "COMPLETED"
    if row.kind == "change":
        return (
            target.status == "IMPLEMENTED"
            and not m.ChangeReview.objects.filter(change=target, verified_at=None).exists()
        )
    if row.kind == "stage":
        return target.state == "ACCEPTED"
    if row.kind == "transition":
        return target.realized_at is not None
    if row.kind == "handover":
        return target.accepted_at is not None
    if row.kind == "demand":
        from governance.services.planning_assurance import delivery_issues

        return target.state in {"VERIFY", "SATISFIED"} and not delivery_issues(target)
    # Context records retain their own lifecycles; creation is not implementation evidence.
    return True


def readiness(cycle, viewer=None, exclude_stage=None, released=False):
    """What still blocks adoption; ``viewer`` hides the records they cannot read.

    A ``released`` version goes live through its production stage, the implementation item itself;
    ``exclude_stage`` is that stage: it and its change are what is being checked, not blockers."""
    from core.issues import Issue

    rows = list(cycle.deliveries.select_related(*BPM_TARGETS))
    if exclude_stage is not None:
        rows = [
            row
            for row in rows
            if not (row.kind == "stage" and row.stage_id == exclude_stage.pk)
            and not (row.kind == "change" and row.change_id and row.change_id == exclude_stage.change_id)
        ]
    waived = waivers(cycle)
    issues = []
    for r in rows:
        if not r.required or r.pk in waived or delivery_ready(r):
            continue
        target = r.target
        if target is None:
            # Its destination manager works on the referral page; otherwise whoever routes the cycle.
            url = (
                reverse("management:bpm-referral-detail", args=[r.pk])
                if r.assignee_id
                else reverse("management:bpm-referral", args=[cycle.pk, r.kind]) + f"?referral={r.pk}"
                if viewer is not None and may_route(viewer, cycle)
                else None
            )
            issues.append(Issue(_("Waiting for referral: %(kind)s") % {"kind": LABELS[r.kind]}, url=url))
        elif viewer is not None and not related(viewer, type(target)).filter(pk=target.pk).exists():
            issues.append(
                _("Complete %(kind)s: %(title)s") % {"kind": LABELS[r.kind], "title": _("Restricted record")}
            )
        elif r.kind == "task":
            text = _("Complete the task '%(title)s' (status: %(status)s)") % {
                "title": target.display_title,
                "status": target.get_status_display(),
            }
            issues.append(Issue(text, url=target_url(r)))
        else:
            text = _("Complete %(kind)s: %(title)s") % {"kind": LABELS[r.kind], "title": target}
            issues.append(Issue(text, url=target_url(r)))
    if (
        not released
        and exclude_stage is None
        and not cycle.light
        and not any(
            r.required
            and r.pk not in waived
            and r.kind in {"task", "project", "change", "stage", "transition", "handover"}
            for r in rows
        )
    ):
        issues.append(
            _("Link at least one required implementation item: task, project, change, release or handover.")
        )
    if not cycle.selected_id or cycle.selected.state != "APPROVED":
        issues.append(_("Approve a TO BE model first."))
    issues += _closed_pools(cycle, viewer)
    if cycle.process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
        issues.append(_("A process being retired cannot adopt a new version."))
    baseline = latest_baseline(cycle.process)
    if (baseline.pk if baseline else None) != cycle.baseline_id:
        issues.append(
            _("The operational baseline changed. Start a follow-up cycle against the current baseline.")
        )
    return issues


def _closed_pools(cycle, viewer, *, graph=None):
    """The task pools the approved executable version gives tasks to (a role or capability performing a task,
    a call of a task template as its lane says, or a createTask) that no policy opens to self-claim in the
    task unit: nobody could take those tasks. Each links to its pool policy for whoever configures the pools
    of that unit, and tells anyone else who does."""
    from core.issues import Issue
    from core.models import AccessRole, Capability, OrganizationUnit
    from work.models import TaskPoolPolicy
    from work.permissions import can_configure_pools

    if graph is None:
        graph = (
            m.ProcessDeployment.objects.filter(revision_id=cycle.selected_id)
            .values_list("graph", flat=True)
            .first()
        )
    graph, pools = graph or {"nodes": {}}, set()
    for node in graph["nodes"].values():
        if node["task"]:
            performer, unit = node["task"]["performer"], node["task"]["unit"]
        elif (node["call"] or {}).get("task_template"):
            lane = graph["lanes"].get(node["lane"]) or {}
            performer, unit = lane.get("performer"), lane.get("unit")
        elif (node["action"] or {}).get("type") == "createTask":
            performer, unit = node["action"]["params"].get("to"), node["action"]["params"].get("unit")
        else:
            continue
        kind, _sep, reference = (performer or "").partition(":")
        if kind == "binding":
            binding = next(
                (item for item in graph.get("responsibilities", []) if item["key"] == reference), {}
            )
            kind, _sep, reference = (binding.get("default") or "").partition(":")
        if kind in {"role", "capability"} and reference:
            pools.add((str(unit or cycle.process.unit_id), kind, reference))
    issues = []
    for unit, kind, reference in sorted(pools):
        # A role by its id, a capability by its code, as performers name them.
        found = (
            AccessRole.objects.filter(id=reference, active=True)
            if kind == "role"
            else Capability.objects.filter(code=reference)
        )
        if (holder := found.first()) is None:  # gone since approval: the task fails as it starts
            continue
        policy = TaskPoolPolicy.objects.filter(unit_id=unit, **{f"required_{kind}": holder}).first()
        if policy and policy.self_claim_enabled:
            continue
        code = OrganizationUnit.objects.filter(pk=unit).values_list("code", flat=True).first()
        text = _(
            "Open the task pool %(pool)s: the process gives it tasks that nobody can take while it is closed."
        ) % {"pool": f"{code} · {holder.display_name}"}
        url = (
            reverse("management:pool-policy-edit", args=[policy.pk])
            if policy
            else reverse("management:pool-policy-create")
            + "?"
            + urlencode({"unit": unit, f"required_{kind}": holder.pk})
        )
        if viewer is None or can_configure_pools(viewer, unit):
            issues.append(Issue(text, url=url))
        else:
            who = _("A task manager of %(unit)s opens it.") % {"unit": code}
            issues.append(Issue(f"{text} {who}"))
    return issues


def adopt_release(revision, actor, evidence):
    """A critical process version goes live when its production stage is accepted."""
    if latest_baseline(revision.cycle.process) == revision:
        return  # a re-projection of the version already in force
    cycle = ProcessCycle.objects.select_for_update().get(pk=revision.cycle_id)
    if cycle.state != "IMPLEMENT" or cycle.selected_id != revision.pk:
        raise ValidationError(_("The improvement cycle is not implementing this process version."))
    adopt_selected(cycle, actor, evidence, measure=not cycle.light or bool(cycle.indicator_id))
    changed(cycle, actor, "BPM_ADOPT", evidence=evidence)


def scope_changed(cycle) -> bool:
    approved = {key: value for key, value in cycle.approval_snapshot.items() if key != "critical"}
    return design_snapshot(cycle) != approved


def adopt_selected(cycle, actor, evidence, *, measure=True):
    """The approved TO BE becomes the operational baseline; a planned process comes into force. The cycle
    then measures its results, or closes when there is nothing to measure (``measure=False``)."""
    process = m.ITProcess.objects.select_for_update().get(pk=cycle.process_id)
    if process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
        raise ValidationError(_("A process being retired cannot adopt a new version."))
    ProcessBaselineAdoption.objects.create(
        process=process,
        revision=cycle.selected,
        accepted_by=actor,
        evidence=evidence,
        delivery_snapshot=cycle.approval_snapshot["deliveries"],
    )
    bpms_compile.arm(cycle.selected)  # its timer starts count from going live, not from approval
    cycle.state = "MEASURE" if measure else "CLOSED"
    if process.lifecycle == m.Lifecycle.PLANNED:
        process.lifecycle = m.Lifecycle.ACTIVE
        process.save(update_fields=["lifecycle", "updated_at"])
        record_transition(
            process, actor, "LIFECYCLE", metadata={"from": "PLANNED", "to": "ACTIVE", "reason": evidence}
        )
    if not measure:
        return
    for candidate in reviewer_queryset(
        roles=[CAP],
        unit_id=cycle.unit_id,
        exclude_user_ids={cycle.owner_id, process.owner_id, cycle.created_by_id} - {None},
    ):
        if not _may(candidate, cycle, "review"):
            continue
        notify(
            candidate,
            key=f"bpm-verify:{cycle.pk}:{candidate.pk}",
            title=gettext_lazy("Process improvement awaiting effectiveness review"),
            message=cycle.title,
            link=reverse("management:bpm-cycle", args=[cycle.pk]),
            about=cycle,
        )


def design_snapshot(cycle):
    snapshot = {
        "problem": cycle.problem,
        "outcome": cycle.expected_outcome,
        "analysis": cycle.analysis,
        "solution": planning_value.solution_snapshot(cycle.selected.solution.demand)
        if cycle.selected_id and cycle.selected.solution_id
        else {},
        "indicator": str(cycle.indicator_id or ""),
        "target": str(cycle.target_value),
        "direction": cycle.indicator.direction if cycle.indicator_id else "",
        "participants": sorted(str(pk) for pk in cycle.participants.values_list("pk", flat=True)),
        "deliveries": [
            {"id": str(r.pk), "kind": r.kind, "required": r.required, "reason": r.reason}
            for r in cycle.deliveries.all()
        ],
    }

    if cycle.priority != "NORMAL" or cycle.priority_reason or cycle.value_stream_id:
        snapshot["alignment"] = {
            "priority": cycle.priority,
            "rationale": cycle.priority_reason,
            "value_stream": str(cycle.value_stream_id or ""),
        }
    readiness = {str(row.pk): row.readiness_area for row in cycle.deliveries.exclude(readiness_area="")}
    if readiness:
        snapshot["operational_readiness"] = readiness
    return snapshot


def model_authors(revision):
    """Everyone who shaped the revision: creator, submitter, and each saver or context editor."""
    actions = ("WORKFLOW_BPM_MODEL_SAVED", "WORKFLOW_BPM_ELEMENT_LINKED", "WORKFLOW_BPM_ELEMENT_UNLINKED")
    saved = (
        AuditEvent.objects.filter(
            object_type=revision._meta.label_lower, object_id=str(revision.pk), action__in=actions
        )
        .exclude(actor=None)
        .values_list("actor_id", flat=True)
    )
    return {*saved, revision.created_by_id, revision.edited_by_id, revision.submitted_by_id} - {None}


@transaction.atomic
def model_decision(actor, revision, operation, evidence, version, solution=None):
    cycle = locked(
        actor,
        revision.cycle,
        "approve" if operation == "approve" else "review" if operation == "return" else "update",
    )
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    if revision.version != version or cycle.state not in {"ANALYZE", "DESIGN"}:
        raise ValidationError(_("Reload the model before this decision."))
    if operation == "submit" and revision.state == "DRAFT":
        parse_xml(revision.xml, complete=True)
        if bpms_compile.is_executable(revision.xml):
            if revision.purpose != "TO_BE":
                raise ValidationError(_("Only a TO BE model can be executable."))
            bpms_compile.compile_model(
                revision.xml, unit=cycle.unit, owner=cycle.process.owner, process_id=cycle.process_id
            )
        # A simplified edit has no analysis or implementation route to record.
        if not cycle.light and (not cycle.analysis.strip() or not cycle.baseline_evidence.strip()):
            raise ValidationError(_("Record the analysis and baseline evidence before review."))
        if revision.purpose == "TO_BE" and not cycle.light and not cycle.deliveries.exists():
            raise ValidationError(_("Choose the implementation route before design approval."))
        if solution:
            validate_target(actor, cycle, solution)
            if revision.purpose != "TO_BE" or not cycle.deliveries.filter(demand=solution.demand).exists():
                raise ValidationError(_("Choose an alternative from a need linked to this cycle."))
            revision.solution = solution
        revision.state, revision.submitted_by = "REVIEW", actor
    elif operation in {"approve", "return"} and revision.state == "REVIEW":
        if actor.pk in model_authors(revision) or not evidence.strip():
            raise ValidationError(_("An independent reviewer must record decision evidence."))
        revision.evidence = evidence
        revision.state = "APPROVED" if operation == "approve" else "DRAFT"
        if operation == "approve":
            if revision.solution_id:
                validate_target(actor, cycle, revision.solution)
                if revision.solution.demand.selected_option_id != revision.solution_id:
                    raise ValidationError(
                        _("Select this alternative in the planning need before approving its design.")
                    )
            revision.approved_by, revision.approved_at = actor, timezone.now()
    else:
        raise ValidationError(_("This model is not awaiting that action."))
    revision.version += 1
    revision.save()
    from governance.services.grc_work import finish_task, pending_task

    if operation == "submit":
        from work.permissions import eligible_users

        # Resubmitting answers a return or a reset review.
        settle_requests(request_subject(revision))
        # Ask those who can approve, as the review task requires; a returner alone cannot finish it.
        for candidate in eligible_users({cycle.unit_id}, capability=CAP, action="approve").exclude(
            pk__in=model_authors(revision)
        ):
            if not _may(candidate, cycle, "approve"):
                continue
            notify(
                candidate,
                key=f"bpm-model-submitted:{revision.pk}:{revision.version}:{candidate.pk}",
                title=gettext_lazy("Process model pending review"),
                message=revision.title,
                link=reverse("management:bpm-model", args=[revision.pk]),
                about=revision,
            )
        pending_task(
            revision,
            required_capability=action_capability_candidates(CAP, "approve")[0],
            title=format_lazy("{}: {}", gettext_lazy("Review process model"), revision.title),
            url=reverse("management:bpm-model", args=[revision.pk]),
            unit_id=cycle.unit_id,
            domain="processos",
        )
    else:
        finish_task(revision)
        notify(
            revision.submitted_by,
            key=f"bpm-model-{operation}:{revision.pk}:{revision.version}:{revision.submitted_by_id}",
            title=gettext_lazy("Process model approved")
            if operation == "approve"
            else gettext_lazy("Process model returned"),
            # Which model, and of which cycle, the decision is about.
            message=format_lazy("{} · {}: {}", _PURPOSE_LABELS[revision.purpose], cycle.title, evidence),
            link=reverse("management:bpm-model", args=[revision.pk]),
            # A return asks the authors to rework and resubmit the model.
            severity=NotificationSeverity.INFO if operation == "approve" else NotificationSeverity.WARNING,
            about=None if operation == "approve" else revision,
        )
    if operation == "approve":
        if revision.purpose == "AS_IS":
            m.ITProcess.objects.select_for_update().get(pk=cycle.process_id)
            if latest_baseline(cycle.process):
                raise ValidationError(_("A baseline was already adopted. Start from the current baseline."))
            ProcessBaselineAdoption.objects.create(
                process=cycle.process, revision=revision, accepted_by=actor, evidence=evidence
            )
            cycle.baseline, cycle.state = revision, "DESIGN"
        else:
            cycle.selected, cycle.state = revision, "IMPLEMENT"
            # Whether it goes live through a change is frozen with the approved design.
            cycle.approval_snapshot = design_snapshot(cycle) | {"critical": requires_change(cycle.process)}
            if cycle.approval_snapshot["critical"]:
                from governance.services.releases import create_process_version

                create_process_version(revision)
            if bpms_compile.is_executable(revision.xml):
                # Compiled again: the records it references may have changed since submission.
                bpms_compile.deploy(revision, unit=cycle.unit, owner=cycle.process.owner)
        # Sibling models still under review lost their decision; close their tasks.
        _reset_reviews(cycle, notify_authors=False)
    changed(cycle, actor, "BPM_MODEL_" + operation.upper(), revision=str(revision.pk), evidence=evidence)
    if operation == "approve" and revision.purpose == "AS_IS":
        # The model author gets a ready-to-edit copy without repeating metadata, without failing
        # approval if the original author has since been deactivated or changed roles.
        _create_revision_locked(cycle, "TO_BE", actor=actor, author=revision.created_by)
    return revision


@transaction.atomic
def link_element(actor, revision, element_id, delivery):
    cycle = locked(actor, revision.cycle)
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    if cycle.state not in {"ANALYZE", "DESIGN"} or revision.state != "DRAFT":
        raise ValidationError(_("Only draft model context can be edited."))
    if element_id not in {e["id"] for e in parse_xml(revision.xml)} or delivery.cycle_id != cycle.pk:
        raise ValidationError(_("Select an element and context from this cycle."))
    if delivery.target:
        validate_target(actor, cycle, delivery.target)
    item, _created = m.ProcessElementReference.objects.get_or_create(
        revision=revision, element_id=element_id, delivery=delivery
    )
    revision.version += 1
    revision.edited_by = actor
    revision.save()
    record_transition(
        revision, actor, "BPM_ELEMENT_LINKED", metadata={"element": element_id, "delivery": str(delivery.pk)}
    )
    return item


@transaction.atomic
def unlink_element(actor, revision, reference, version):
    cycle = locked(actor, revision.cycle)
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    if cycle.state not in {"ANALYZE", "DESIGN"} or revision.state != "DRAFT" or revision.version != version:
        raise ValidationError(_("Reload the draft model before removing context."))
    try:
        item = revision.element_references.get(pk=reference)
    except m.ProcessElementReference.DoesNotExist as exc:
        raise ValidationError(_("This element link was already removed.")) from exc
    item.delete()
    revision.version += 1
    revision.edited_by = actor
    revision.save()
    record_transition(revision, actor, "BPM_ELEMENT_UNLINKED", metadata={"reference": str(reference)})


@transaction.atomic
def transition(actor, cycle, operation, *, evidence, version, measurement=None, outcome=None):
    action = "review" if operation == "verify" else "execute" if operation == "adopt" else "update"
    cycle = locked(actor, cycle, action, version)
    if not evidence.strip():
        raise ValidationError(_("Record evidence or explain this decision."))
    if operation == "adopt" and cycle.state == "IMPLEMENT":
        process = m.ITProcess.objects.select_for_update().get(pk=cycle.process_id)
        cycle.process = process
        if not holds(actor, process, "owner"):
            raise PermissionDenied(_("The process owner must accept operational adoption."))
        if process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
            raise ValidationError(_("A process being retired cannot adopt a new version."))
        if cycle_requires_change(cycle):
            raise ValidationError(
                _(
                    "This process is critical: its new version goes live through a normal change "
                    "and a production release in Releases."
                )
            )
        if issues := readiness(cycle):
            raise ValidationError(issues)
        if scope_changed(cycle):
            raise ValidationError(
                _("The approved implementation scope changed. Return to design for review.")
            )
        for row in cycle.deliveries.all():
            if row.target:
                validate_target(actor, cycle, row.target)
        # A simplified edit has nothing to measure unless it was given an indicator.
        adopt_selected(cycle, actor, evidence, measure=not cycle.light or bool(cycle.indicator_id))
        record_owner_change(
            cycle.process,
            actor,
            title=_("Process version %(version)s adopted: %(process)s")
            % {"version": cycle.selected.semver, "process": cycle.process.name},
            evidence=evidence,
        )
    elif operation == "verify" and cycle.state == "MEASURE":
        if actor.pk in {cycle.owner_id, cycle.process.owner_id, cycle.created_by_id}:
            raise ValidationError(_("Effectiveness requires an independent reviewer."))
        if outcome not in {"EFFECTIVE", "PARTIAL", "INEFFECTIVE"}:
            raise ValidationError(_("Select the observed outcome."))
        if cycle.indicator_id:
            if not measurement:
                raise ValidationError(_("Select an approved measurement of the agreed indicator."))
            validate_target(actor, cycle, measurement)
            adopted = ProcessBaselineAdoption.objects.get(revision=cycle.selected)
            if (
                measurement.state != "APPROVED"
                or measurement.indicator_id != cycle.indicator_id
                or measurement.period_end < timezone.localdate(adopted.created_at)
            ):
                raise ValidationError(_("Use an approved measurement covering the adopted process."))
            actual, target = measurement.actual_value, cycle.target_value
            direction = cycle.approval_snapshot["direction"]
            met = evaluate(direction, actual, target) == MET
            if outcome == "EFFECTIVE" and not met:
                raise ValidationError(
                    _("The agreed target was not met. Record a partial or ineffective outcome.")
                )
        elif measurement:
            raise ValidationError(_("This cycle uses qualitative acceptance evidence."))
        for row in cycle.deliveries.filter(kind="improvement").exclude(improvement=None):
            validate_target(actor, cycle, row.improvement)
            if row.improvement.effective is not True:
                service_management.verify_record(
                    actor=actor, record=row.improvement, notes=evidence, effective=outcome == "EFFECTIVE"
                )
        cycle.measurement, cycle.outcome, cycle.verification = measurement, outcome, evidence
        cycle.reviewed_by, cycle.reviewed_at, cycle.state = actor, timezone.now(), "CLOSED"
    elif operation == "register_version" and cycle.state == "IMPLEMENT" and cycle_requires_change(cycle):
        from governance.services.releases import create_process_version

        create_process_version(cycle.selected)
    elif operation == "redesign" and cycle.state == "IMPLEMENT":
        cycle.state, cycle.selected, cycle.approval_snapshot = "DESIGN", None, {}
    elif operation == "defer" and cycle.state in {"ANALYZE", "DESIGN", "IMPLEMENT"}:
        cycle.resume_state, cycle.state = cycle.state, "DEFERRED"
        _reset_reviews(cycle)
    elif operation == "resume" and cycle.state == "DEFERRED":
        cycle.state, cycle.resume_state = cycle.resume_state, ""
    elif operation == "cancel" and cycle.state not in TERMINAL:
        cycle.state, cycle.resume_state = "CANCELLED", ""
        _reset_reviews(cycle, notify_authors=False)
    else:
        raise ValidationError(_("This cycle is not awaiting that action."))
    changed(cycle, actor, "BPM_" + operation.upper(), evidence=evidence)
    return cycle


@transaction.atomic
def update_analysis(actor, cycle, *, version, values):
    cycle = locked(actor, cycle, version=version)
    from governance.services.execution_authority import require_source_execution

    require_source_execution(cycle)
    if cycle.state not in {"ANALYZE", "DESIGN"}:
        raise ValidationError(_("Return to design before changing the agreed scope."))
    values = dict(values)
    participants = values.pop("participants", None)
    if participants is not None:
        for process in participants:
            if not _authorized_processes(actor).filter(pk=process.pk).exists() or not has_action_capability(
                actor, CAP, "update", unit_id=str(process.unit_id)
            ):
                raise PermissionDenied
        cycle.participants.set(participants)
        for row in cycle.deliveries.all():
            if row.target:
                validate_target(actor, cycle, row.target)
    allowed = {
        "title",
        "problem",
        "expected_outcome",
        "analysis",
        "baseline_evidence",
        "due_date",
        "indicator",
        "target_value",
        "priority",
        "priority_reason",
        "value_stream",
    }
    if set(values) - allowed:
        raise ValidationError(_("Unsupported process field."))
    if (
        cycle.origin_measurement_id
        and "indicator" in values
        and getattr(values["indicator"], "pk", None)
        not in {cycle.indicator_id, cycle.origin_measurement.indicator_id}
    ):
        raise ValidationError(_("Keep the origin indicator when starting an improvement from a measurement."))
    for key, value in values.items():
        if (
            key == "value_stream"
            and value
            and not planning_value.visible(actor, m.ValueStream).filter(pk=value.pk).exists()
        ):
            raise PermissionDenied
        if key == "indicator" and value:
            validate_target(actor, cycle, value)
        setattr(cycle, key, value)
    # Review submissions refer to the previous scope and must be resubmitted.
    _reset_reviews(cycle)
    changed(cycle, actor, "BPM_ANALYSIS_UPDATED")
    return cycle


@transaction.atomic
def steps_draft(actor, process):
    """The draft TO BE the steps editor edits: that of the process's open improvement while it is in analysis
    or design (created from the baseline when it has none), else that of a new simplified edit, a light cycle
    in design that needs no analysis, referral or reviewer (``publish``)."""
    from work.catalog_links import lock_catalog_links
    from work.project_services import lock_graph

    architecture.lock()
    lock_graph()
    lock_catalog_links()
    process = m.ITProcess.objects.select_for_update().get(pk=process.pk)
    if process.classification_level in {
        m.ITProcess.ClassificationLevel.CATEGORY,
        m.ITProcess.ClassificationLevel.PROCESS_GROUP,
    }:
        raise ValidationError(_("Categories and process groups have no steps."))
    cycle = ProcessCycle.objects.filter(process=process).exclude(state__in=TERMINAL).first()
    if cycle:
        require(actor, cycle, "update")
        if cycle.state not in {"ANALYZE", "DESIGN"}:
            raise ValidationError(
                _("An improvement is under way: finish it first."),
                code="improvement_open",
                params={"url": reverse("management:bpm-cycle", args=[cycle.pk])},
            )
        draft = cycle.revisions.filter(purpose="TO_BE", state="DRAFT").order_by("-created_at").first()
        return draft or _create_revision_locked(cycle, "TO_BE", actor=actor, author=actor)
    if process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
        raise ValidationError(_("A process being retired takes no new improvement cycles."))
    if process.owner_id is None:
        raise ValidationError(_("Select an active process owner before starting an improvement cycle."))
    cycle = ProcessCycle(
        process=process,
        unit=process.unit,
        owner=process.owner,
        created_by=actor,
        title=_("Simplified edit: %(process)s") % {"process": process.name},
        problem=_("Update the steps of the process."),
        expected_outcome=_("The updated steps are in force."),
        due_date=timezone.localdate() + timedelta(days=30),
        state="DESIGN",
        light=True,
        baseline=latest_baseline(process),
        scope_snapshot={
            "name": process.name,
            "purpose": process.purpose,
            "inputs": process.inputs,
            "outputs": process.outputs,
        },
    )
    require(actor, cycle, "update")
    if cycle.baseline and not visible(actor).filter(pk=cycle.baseline.cycle_id).exists():
        raise PermissionDenied(_("The current baseline includes a restricted process scope."))
    cycle.save()
    record_transition(cycle, actor, "BPM_STARTED", metadata={"light": True})
    return _create_revision_locked(cycle, "TO_BE", actor=actor, author=actor)


@transaction.atomic
def save_steps(actor, revision, *, steps, responsibilities, version, convert=False, margin=None):
    """Saves ``steps`` as the draft's model (``save_revision``, same version lock), with the safety margin
    ``margin`` (working days; None keeps the model's). A model that is not a list of steps is replaced only when
    the caller confirms the conversion (``convert``)."""
    locked(actor, revision.cycle)
    revision = ProcessModelRevision.objects.get(pk=revision.pk)
    problems, frame = bpm_steps.steps_from_xml(revision.xml)[2:]
    if problems and not convert:
        raise ValidationError(_("This model is not a list of steps: edit it in the modeler."))
    if margin is not None:
        if isinstance(margin, bool) or not isinstance(margin, int) or margin < 0 or margin > 3650:
            raise ValidationError(_("Enter a safety margin between 0 and 3,650 working days."))
        frame = {**frame, "margin": margin}
    try:
        element = safe_xml_fromstring(revision.xml).find("b:process", NS)
    except XMLParseError:
        element = None
    xml = bpm_steps.xml_from_steps(
        steps,
        responsibilities,
        process_code=element.get("id", "") if element is not None else "",
        name=(element.get("name") if element is not None else None) or revision.cycle.process.name,
        frame=frame,
    )
    return save_revision(actor, revision, xml=xml, version=version)


def publish_eligibility(actor, revision) -> list[str]:
    """Why ``actor`` may not publish ``revision`` without review (``publish``); empty when they may: the owner
    of a non-critical process, a draft TO BE in design that is a list of steps and compiles. Otherwise the
    model goes through review (``model_decision``)."""
    cycle = revision.cycle
    process = cycle.process
    reasons = []
    if actor is None or not holds(actor, process, "owner") or not _may(actor, cycle, "execute"):
        reasons.append(_("Only the process owner publishes a list of steps without review."))
    if process.lifecycle in {m.Lifecycle.RETIRING, m.Lifecycle.RETIRED}:
        reasons.append(_("A process being retired cannot adopt a new version."))
    if cycle_requires_change(cycle):
        reasons.append(_("This process is critical: its versions go through review and a release."))
    if revision.purpose != "TO_BE" or revision.state != "DRAFT" or cycle.state != "DESIGN":
        reasons.append(_("Only a draft TO BE in design can be published."))
    elif not cycle.light:
        if not cycle.analysis.strip() or not cycle.baseline_evidence.strip():
            reasons.append(_("Record the analysis and baseline evidence before review."))
        waived = waivers(cycle)
        deliveries = list(cycle.deliveries.all())
        if any(r.required and r.pk not in waived and not delivery_ready(r) for r in deliveries):
            reasons.append(_("Complete or waive the improvement's referrals first."))
        if not any(
            r.required
            and r.pk not in waived
            and r.kind in {"task", "project", "change", "stage", "transition", "handover"}
            for r in deliveries
        ):
            reasons.append(
                _(
                    "Link at least one required implementation item: task, project, change, release or handover."
                )
            )
    baseline = latest_baseline(process)
    if (baseline.pk if baseline else None) != cycle.baseline_id:
        reasons.append(
            _("The operational baseline changed. Start a follow-up cycle against the current baseline.")
        )
    problems = bpm_steps.steps_from_xml(revision.xml)[2]
    if not problems:
        graph, found = bpms_compile.compiled(
            revision.xml, unit=cycle.unit, owner=process.owner, process_id=process.pk
        )
        problems = [problem["text"] for problem in found]
        if not problems and actor is not None:
            reasons.extend(str(issue) for issue in _closed_pools(cycle, actor, graph=graph))
    return reasons + problems


@transaction.atomic
def publish(actor, revision, *, version, note=""):
    """The owner puts a list of steps of a non-critical process in force without an independent reviewer: the
    revision is approved by them, deployed and adopted, a standard change records it, and a simplified edit
    closes (an improvement in design measures its results, as after an adoption)."""
    from governance.services.grc_work import finish_task

    cycle = locked(actor, revision.cycle, "execute")
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    process = m.ITProcess.objects.select_for_update().get(pk=cycle.process_id)
    if revision.version != version:
        raise ValidationError(_("Reload the model before this decision."))
    if reasons := publish_eligibility(actor, revision):
        raise ValidationError(reasons)
    for row in cycle.deliveries.select_related(*BPM_TARGETS):
        if row.target:
            validate_target(actor, cycle, row.target)
    evidence = "\n".join(
        filter(
            None,
            [
                _("Published by the process owner without independent review (simplified process)."),
                note.strip(),
            ],
        )
    )
    revision.state, revision.evidence = "APPROVED", evidence
    revision.submitted_by, revision.approved_by, revision.approved_at = actor, actor, timezone.now()
    revision.version += 1
    revision.save()
    finish_task(revision)  # a request to publish it
    _reset_reviews(cycle, notify_authors=False)
    cycle.selected = revision
    cycle.approval_snapshot = design_snapshot(cycle) | {"critical": False}
    bpms_compile.deploy(revision, unit=cycle.unit, owner=process.owner)
    adopt_selected(cycle, actor, evidence, measure=not cycle.light or bool(cycle.indicator_id))
    record_owner_change(
        process,
        actor,
        title=_("Process version %(version)s adopted: %(process)s")
        % {"version": revision.semver, "process": process.name},
        evidence=evidence,
    )
    changed(cycle, actor, "BPM_PUBLISHED_LIGHT", revision=str(revision.pk), evidence=evidence)
    return revision


@transaction.atomic
def install(process, steps, *, margin, evidence):
    """The platform puts ``steps`` in force on a new ``process`` it ships (``builtin_processes``): a simplified
    edit approved, adopted and entered in the change register in the owner's name (those records need a person),
    with no person acting (the audit's actor is the system). The owner edits and publishes later versions as any
    owner does."""
    owner = process.owner
    cycle = ProcessCycle.objects.create(
        process=process,
        unit=process.unit,
        owner=owner,
        created_by=owner,
        title=_("Simplified edit: %(process)s") % {"process": process.name},
        problem=_("Update the steps of the process."),
        expected_outcome=_("The updated steps are in force."),
        due_date=timezone.localdate(),
        state="DESIGN",
        light=True,
        scope_snapshot={
            "name": process.name,
            "purpose": process.purpose,
            "inputs": process.inputs,
            "outputs": process.outputs,
        },
    )
    record_transition(cycle, None, "BPM_STARTED", metadata={"light": True, "builtin": process.flow_type})
    xml = bpm_steps.xml_from_steps(steps, [], process_code="", name=process.name, frame={"margin": margin})
    xml = _code_elements(process.pk, xml, set())[0]
    revision = ProcessModelRevision.objects.create(
        cycle=cycle,
        purpose="TO_BE",
        title=f"TO BE · {cycle.title}"[:220],
        xml=xml,
        digest=hashlib.sha256(xml.encode()).hexdigest(),
        state="APPROVED",
        evidence=evidence,
        created_by=owner,
        edited_by=owner,
        submitted_by=owner,
        approved_by=owner,
        approved_at=timezone.now(),
    )
    cycle.selected = revision
    cycle.approval_snapshot = design_snapshot(cycle) | {"critical": False}
    bpms_compile.deploy(revision, unit=cycle.unit, owner=owner)
    adopt_selected(cycle, owner, evidence, measure=False)
    record_owner_change(
        process,
        owner,
        title=_("Process version %(version)s adopted: %(process)s")
        % {"version": revision.semver, "process": process.name},
        evidence=evidence,
        system=True,
    )
    changed(cycle, None, "BPM_PUBLISHED_LIGHT", revision=str(revision.pk), evidence=evidence)
    return revision


@transaction.atomic
def request_publication(actor, revision):
    """An author who is not the owner asks the owner to publish the steps: a notice and a task for the owner."""
    from governance.services.grc_work import pending_task

    cycle = locked(actor, revision.cycle)
    revision = ProcessModelRevision.objects.select_for_update().get(pk=revision.pk)
    if revision.purpose != "TO_BE" or revision.state != "DRAFT" or cycle.state != "DESIGN":
        raise ValidationError(_("Only a draft TO BE in design can be published."))
    owner = cycle.process.owner
    if owner is None:
        raise ValidationError(_("Select an active process owner before requesting publication."))
    if actor.pk == owner.pk:
        raise ValidationError(_("You own this process: publish it yourself."))
    if reasons := publish_eligibility(owner, revision):  # the owner could not publish it: it goes to review
        raise ValidationError(reasons)
    title = format_lazy(gettext_lazy("Steps of {process} are ready to publish"), process=cycle.process.name)
    url = reverse("management:bpm-model", args=[revision.pk])
    notify(
        owner,
        key=f"bpm-steps-ready:{revision.pk}:{revision.version}",
        title=title,
        message=revision.title,
        link=url,
        about=revision,
    )
    pending_task(revision, assignee=owner, title=title, url=url, unit_id=cycle.unit_id, domain="processos")
    record_transition(revision, actor, "BPM_PUBLICATION_REQUESTED", metadata={"version": revision.version})


def target_model(kind):
    if kind not in BPM_TARGETS:
        raise ValidationError(_("Unknown referral type."))
    return apps.get_model(BPM_TARGETS[kind])
