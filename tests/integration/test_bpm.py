import hashlib
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape
from django.utils.translation import gettext

from compliance.models import ComplianceProgram, ProgramControl
from core.access_control import granular_codes_for_capability
from core.models import AccessRole, AuditEvent, Capability, OrganizationUnit, Role, RoleAssignment
from governance import models as m
from governance.bpm_views import cycle_decision_form
from governance.services import bpm
from governance.templatetags.igovmanager import person_label
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import approve as approve
from tests.support.bpm import designed as designed
from tests.support.bpm import process as _fixture_process
from tests.support.bpm import start as start
from tests.support.bpmn import definitions, element, flow, simple
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution
from work import services as work

actors = _fixture_actors

process = _fixture_process

catalog_factory = _catalog_factory

pytestmark = pytest.mark.django_db


def test_small_improvement_complete_cycle_preserves_history(actors, process):
    author, reviewer = actors
    cycle, delivery = designed(actors, process)
    old = cycle.baseline
    assert cycle.selected.parent_id == old.pk
    with pytest.raises(ValidationError):
        bpm.transition(author, cycle, "adopt", evidence="Done", version=cycle.version)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle = bpm.transition(
        author, cycle, "adopt", evidence="Procedure and training accepted", version=cycle.version
    )
    assert cycle.state == "MEASURE"
    assert bpm.latest_baseline(process).pk == cycle.selected_id
    assert m.ProcessBaselineAdoption.objects.filter(process=process).count() == 2
    with pytest.raises(ValidationError):
        old.save()
    with pytest.raises(ValidationError):
        bpm.transition(
            author, cycle, "verify", evidence="Interview evidence", version=cycle.version, outcome="EFFECTIVE"
        )
    cycle = bpm.transition(
        reviewer,
        cycle,
        "verify",
        evidence="Case register confirms the expected response",
        version=cycle.version,
        outcome="EFFECTIVE",
    )
    assert cycle.state == "CLOSED"


def test_stale_editor_and_cycle_updates_are_rejected(actors, process):
    author = actors[0]
    cycle = start(author, process)
    revision = cycle.revisions.get()
    saved = bpm.save_revision(
        author, revision, xml=revision.xml.replace("Case handling", "Handle cases"), version=revision.version
    )
    with pytest.raises(ValidationError):
        bpm.save_revision(author, revision, xml=revision.xml, version=1)
    assert saved.version == 2
    version = cycle.version
    bpm.update_analysis(author, cycle, version=version, values={"analysis": "New analysis"})
    with pytest.raises(ValidationError):
        bpm.update_analysis(author, cycle, version=version, values={"analysis": "Lost write"})


@pytest.mark.parametrize(
    "xml",
    [
        '<!DOCTYPE test [<!ENTITY leak SYSTEM "file:///etc/passwd">]><definitions/>',
        "<definitions/>",
        f'<definitions xmlns="{bpm.BPMN}"><process id="P"><task id="T"/><task id="T"/></process></definitions>',
        f'<definitions xmlns="{bpm.BPMN}"><process id="P"><sequenceFlow id="F" sourceRef="missing" targetRef="other"/></process></definitions>',
        f'<definitions xmlns="{bpm.BPMN}"><process id="P"><script>fetch()</script></process></definitions>',
    ],
)
def test_invalid_bpmn_is_rejected(xml):
    with pytest.raises(ValidationError):
        bpm.parse_xml(xml)


def test_cycle_owner_task_carries_due_date(actors, process):
    from work.models import Task

    author = actors[0]
    cycle = start(author, process)
    task = Task.objects.get(source_type="governance.processcycle", source_object_id=str(cycle.pk))
    assert task.assignee_id == cycle.owner_id
    assert task.due_date == cycle.due_date


def test_model_submit_notifies_independent_reviewers_and_opens_pool_task(actors, process):
    from core.models import Notification
    from work.models import Task

    author, reviewer = actors
    cycle = start(author, process)
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    notification = Notification.objects.get(
        dedup_key__startswith=f"bpm-model-submitted:{revision.pk}:", recipient=reviewer
    )
    assert notification.recipient_id == reviewer.pk
    assert not Notification.objects.filter(
        dedup_key__startswith="bpm-model-submitted:", recipient=author
    ).exists()
    task = Task.objects.get(source_type="governance.processmodelrevision", source_object_id=str(revision.pk))
    assert task.assignee_id is None
    assert task.required_capability_id == "portfolio.processes.approve"


def test_model_review_pool_task_visible_in_process_scope_and_claimable(actors, process, user_factory, unit):
    from work.models import Task, TaskPoolPolicy
    from work.permissions import can_claim_task, can_view_task, task_queryset_for_user

    author, reviewer = actors
    cycle = start(author, process)
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    task = Task.objects.get(source_type="governance.processmodelrevision", source_object_id=str(revision.pk))
    outsider = user_factory(role=Role.EDITOR, unit=unit)
    TaskPoolPolicy.objects.create(
        unit=unit,
        required_capability_id=task.required_capability_id,
        self_claim_enabled=True,
        configured_by=author,
    )
    assert can_view_task(reviewer, task)
    assert not can_view_task(outsider, task)
    assert task in task_queryset_for_user(reviewer)
    assert task not in task_queryset_for_user(outsider)
    assert can_claim_task(reviewer, task)
    claimed = work.claim_task(actor=reviewer, task=task)
    assert claimed.assignee_id == reviewer.pk
    with pytest.raises(ValidationError):
        work.assign_task(
            actor=reviewer, task=Task.objects.get(source_type="governance.processcycle"), assignee=reviewer
        )


def test_model_approve_and_return_notify_submitter_and_close_review_task(actors, process):
    from core.models import Notification
    from work.models import Task, TaskStatus

    author, reviewer = actors
    cycle = start(author, process)
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    revision.refresh_from_db()
    bpm.model_decision(reviewer, revision, "return", "Needs more detail", revision.version)
    returned = Notification.objects.get(
        dedup_key__startswith=f"bpm-model-return:{revision.pk}:", recipient=author
    )
    assert returned.recipient_id == author.pk
    # It names the model and its cycle before the reviewer's evidence.
    assert returned.message == f"AS IS · {cycle.title}: Needs more detail"
    task = Task.objects.get(source_type="governance.processmodelrevision", source_object_id=str(revision.pk))
    assert task.status == TaskStatus.DONE

    revision.refresh_from_db()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    # Each review round notifies again, not only the first one.
    submitted = Notification.objects.filter(dedup_key__startswith=f"bpm-model-submitted:{revision.pk}:")
    assert submitted.filter(recipient=reviewer).count() == 2
    revision.refresh_from_db()
    bpm.model_decision(reviewer, revision, "approve", "Looks good", revision.version)
    approved = Notification.objects.get(
        dedup_key__startswith=f"bpm-model-approve:{revision.pk}:", recipient=author
    )
    assert approved.recipient_id == author.pk
    assert approved.message == f"AS IS · {cycle.title}: Looks good"


def test_model_review_requests_settle_for_every_candidate_when_the_review_ends(
    actors, process, user_factory, unit
):
    from core.models import AccessRole, Notification, NotificationSeverity, RoleAssignment

    author, reviewer = actors
    second = user_factory(role=None)
    RoleAssignment.objects.create(user=second, role=AccessRole.objects.get(code="BPM_TEST"), unit=unit)
    cycle = start(author, process)
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    asked = Notification.objects.filter(
        dedup_key__startswith=f"bpm-model-submitted:{revision.pk}:", recipient__in=[reviewer, second]
    )
    assert asked.count() == 2
    assert {n.severity for n in asked} == {NotificationSeverity.ACTION}
    assert not asked.exclude(read_at=None).exists()

    revision.refresh_from_db()
    # One candidate returns it: the pool task closes and nobody is still asked to review it.
    bpm.model_decision(reviewer, revision, "return", "Needs more detail", revision.version)

    assert not asked.filter(read_at=None).exists()


def test_referral_reset_notifies_submitter_and_closes_review_task(actors, process):
    from core.models import Notification
    from work.models import Task, TaskStatus

    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    to_be = cycle.revisions.get(purpose="TO_BE")
    bpm.model_decision(author, to_be, "submit", "", to_be.version)
    to_be.refresh_from_db()
    # A second, distinct referral on the same DESIGN cycle invalidates the pending review.
    bpm.refer(
        author, cycle, kind="task", reason="Add training readiness", create=True, readiness_area="TRAINING"
    )
    to_be.refresh_from_db()
    assert to_be.state == "DRAFT"
    notification = Notification.objects.get(
        dedup_key__startswith=f"bpm-model-reset:{to_be.pk}:", recipient=author
    )
    assert notification.recipient_id == author.pk
    task = Task.objects.get(source_type="governance.processmodelrevision", source_object_id=str(to_be.pk))
    assert task.status == TaskStatus.DONE


def test_program_project_change_referrals_are_composable_and_idempotent(actors, process):
    actor = actors[0]
    cycle = start(actor, process)
    program = bpm.refer(actor, cycle, kind="program", reason="Coordinate benefits", create=True)
    project = bpm.refer(actor, cycle, kind="project", reason="Deliver redesign", create=True)
    assert bpm.refer(actor, cycle, kind="project", reason="Deliver redesign", create=True).pk == project.pk
    assert program.program.memberships.filter(project=project.project).exists()
    values = {
        "change_type": m.ReferenceValue.objects.get_or_create(
            kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
        )[0],
        "planned_start": timezone.now() + timedelta(days=1),
        "planned_end": timezone.now() + timedelta(days=1, hours=1),
        "likelihood": 2,
    }
    change = bpm.refer(actor, cycle, kind="change", reason="Controlled adoption", create=True, values=values)
    assert change.change.status == "DRAFT"
    assert change.change.target_nodes.filter(process=process).exists()
    assert not bpm.delivery_ready(change)


def test_scope_revocation_hides_cycle_and_its_models(actors, process, user_factory, unit, other_unit, client):
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    cycle = start(actors[0], process)
    other = m.ITProcess.objects.create(
        code="OTHER",
        name="Other",
        description="Other",
        purpose="Other",
        inputs="Other",
        outputs="Other",
        unit=other_unit,
        owner=actors[0],
        category=process.category,
        next_review=process.next_review,
    )
    cycle.participants.add(other)
    assert not bpm.visible(user).filter(pk=cycle.pk).exists()
    client.force_login(user)
    assert (
        client.get(reverse("management:bpm-model-data", args=[cycle.revisions.get().pk])).status_code == 404
    )
    with pytest.raises(PermissionDenied):
        bpm.refer(user, cycle, kind="task", reason="Outside scope", create=True)


def test_review_permissions_are_independent(actors, process, user_factory, unit):
    author = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    reviewer = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    cycle = start(author, process)
    revision = cycle.revisions.get()
    revision = bpm.model_decision(author, revision, "submit", "", revision.version)
    with pytest.raises(ValidationError):
        bpm.model_decision(author, revision, "approve", "Self review", revision.version)
    approved = bpm.model_decision(reviewer, revision, "approve", "Independent evidence", revision.version)
    assert approved.state == "APPROVED"


def test_pending_referral_can_be_resolved_without_reapproving_design(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get())
    cycle.refresh_from_db()
    pending = bpm.refer(author, cycle, kind="task", reason="Deliver training", required=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    snapshot = cycle.approval_snapshot
    resolved = bpm.refer(
        author, cycle, kind="task", reason=pending.reason, required=True, create=True, key=pending.key
    )
    assert resolved.pk == pending.pk and resolved.task_id
    cycle.refresh_from_db()
    assert cycle.approval_snapshot == snapshot and not bpm.scope_changed(cycle)
    with pytest.raises(ValidationError):
        bpm.refer(author, cycle, kind="project", reason="New scope", create=True)


def test_followup_uses_current_baseline_once(actors, process):
    cycle, _ = designed(actors, process)
    kwargs = {
        "title": cycle.title,
        "problem": "New evidence",
        "expected_outcome": cycle.expected_outcome,
        "due_date": cycle.due_date,
        "previous": cycle,
    }
    followup = bpm.start(actors[0], process, **kwargs)
    assert bpm.start(actors[0], process, **kwargs).pk == followup.pk
    assert followup.baseline_id == cycle.baseline_id
    # The follow-up replaces the open cycle instead of leaving two open.
    cycle.refresh_from_db()
    assert cycle.state == "CANCELLED"
    assert list(bpm.ProcessCycle.objects.filter(process=process).exclude(state__in=bpm.TERMINAL)) == [
        followup
    ]


def test_workspace_forms_and_editor_json(actors, process, client):
    author = actors[0]
    cycle = start(author, process)
    revision = cycle.revisions.get()
    client.force_login(author)
    for route, args in (
        ("bpm-workspace", [process.pk]),
        ("bpm-cycle", [cycle.pk]),
        ("bpm-edit", [cycle.pk]),
        ("bpm-model", [revision.pk]),
        ("bpm-referral", [cycle.pk, "project"]),
        ("bpm-referral", [cycle.pk, "change"]),
    ):
        response = client.get(reverse("management:" + route, args=args))
        assert response.status_code == 200, response.content[:2000]
    endpoint = reverse("management:bpm-model-data", args=[revision.pk])
    assert client.get(endpoint)["Content-Type"] == "application/xml"
    result = client.post(
        endpoint,
        json.dumps({"version": revision.version, "xml": revision.xml}),
        content_type="application/json",
    )
    assert result.status_code == 200, result.content
    assert "xml" not in result.json()  # nothing to recode
    assert (
        client.post(
            endpoint, json.dumps({"version": 1, "xml": revision.xml}), content_type="application/json"
        ).status_code
        == 409
    )


def test_control_reference_can_be_opened_linked_and_displayed(actors, process, client, catalog_factory, unit):
    author = actors[0]
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="BPM-CTRL", name="Process controls", unit=unit)
    _, item = configured_baseline(program, release, control, author)
    cycle = start(author, process)
    assert list(bpm.related(author, ProgramControl)) == [item]
    assert bpm.refer(author, cycle, kind="control", reason="Traceable control", target=item).control == item
    client.force_login(author)
    for route, args in (("bpm-referral", [cycle.pk, "control"]), ("bpm-cycle", [cycle.pk])):
        assert client.get(reverse("management:" + route, args=args)).status_code == 200


@pytest.mark.parametrize(
    ("route", "parameter"),
    [
        ("bpm-start", "previous"),
        ("bpm-start", "project"),
        ("bpm-launch", "project"),
        ("bpm-referral", "referral"),
    ],
)
def test_malformed_query_ids_return_404(actors, process, client, route, parameter):
    cycle = start(actors[0], process)
    client.force_login(actors[0])
    args = {
        "bpm-start": [process.pk],
        "bpm-launch": [],
        "bpm-referral": [cycle.pk, "task"],
    }[route]
    response = client.get(reverse("management:" + route, args=args), {parameter: "not-a-uuid"})
    assert response.status_code == 404


def test_incomplete_draft_can_be_saved_but_not_submitted(actors, process, client):
    cycle = start(actors[0], process)
    revision = cycle.revisions.get()
    client.force_login(actors[0])
    xml = f'<definitions xmlns="{bpm.BPMN}"><process id="P"><task id="T"/></process></definitions>'
    response = client.post(
        reverse("management:bpm-model-data", args=[revision.pk]),
        json.dumps({"version": revision.version, "xml": xml}),
        content_type="application/json",
    )
    assert response.status_code == 200
    revision.refresh_from_db()
    assert revision.xml == xml.replace('"P"', '"P-0007"').replace('"T"', '"T-0008"')
    with pytest.raises(ValidationError):
        bpm.model_decision(actors[0], revision, "submit", "", revision.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT"


@pytest.mark.parametrize("operation", [None, "unknown"])
def test_invalid_cycle_action_preserves_analysis_navigation(actors, process, client, operation):
    cycle = start(actors[0], process)
    cycle = bpm.transition(actors[0], cycle, "defer", evidence="Wait", version=cycle.version)
    cycle = bpm.transition(actors[0], cycle, "resume", evidence="Continue", version=cycle.version)
    assert cycle.state == "ANALYZE"
    client.force_login(actors[0])
    data = {"version": cycle.version, "evidence": "Decision"}
    if operation is not None:
        data["operation"] = operation
    response = client.post(reverse("management:bpm-cycle", args=[cycle.pk]), data)
    assert response.status_code == 200
    assert response.context["form"].non_field_errors()
    assert {op for op, _ in response.context["actions"]} == {"defer", "cancel"}
    assert reverse("management:bpm-edit", args=[cycle.pk]) in response.content.decode()
    version = cycle.version
    cycle.refresh_from_db()
    assert cycle.state == "ANALYZE" and cycle.version == version


def test_process_only_improvement_creates_one_task(actors, process, client):
    cycle = start(actors[0], process)
    client.force_login(actors[0])
    url = reverse("management:bpm-referral", args=[cycle.pk, "improvement"])
    data = {"mode": "create", "reason": cycle.expected_outcome}
    for _ in range(2):
        response = client.post(url, data)
        assert response.status_code == 302, response.content[:3000]
    improvement = cycle.deliveries.get(kind="improvement").improvement
    assert improvement.process_id == process.pk and improvement.service_id is None
    assert cycle.deliveries.filter(task=improvement.task).count() == 1


def test_more_than_one_project_reuses_program_membership(actors, process):
    actor = actors[0]
    cycle = start(actor, process)
    program = bpm.refer(actor, cycle, kind="program", reason="Coordinate", create=True)
    first = bpm.refer(actor, cycle, kind="project", reason="First delivery", create=True)
    second = bpm.refer(
        actor,
        cycle,
        kind="project",
        reason="Second delivery",
        create=True,
        key="project:second",
        values={"title": "Second project"},
    )
    assert first.project_id != second.project_id
    assert program.program.memberships.count() == 2


def test_process_only_demand_triage_reuses_process_owner(actors, process):
    from governance.services.planning_assurance import triage

    actor = actors[0]
    cycle = start(actor, process)
    demand = bpm.refer(actor, cycle, kind="demand", reason="Need redesign", create=True).demand
    result = triage(actor, demand, "IMPROVEMENT", "Procedure-only improvement")
    assert result.triage_improvement.process_id == process.pk
    assert result.triage_task.assignee_id == process.owner_id
    assert result.triage_improvement.task_id == result.triage_task_id


def test_incomplete_outcome_cannot_be_reported_effective(actors, process):
    from decimal import Decimal

    author, reviewer = actors
    indicator = m.PerformanceIndicator.objects.create(
        code="BPM-TIME",
        name="Response time",
        description="Elapsed days from request to response",
        unit=process.unit,
        process=process,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=m.ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="DAYS", defaults={"label": "Days"}
        )[0],
        direction="AT_MOST",
        target_value=Decimal("2"),
        warning_value=Decimal("3"),
        periodicity="MONTHLY",
        calculation_method="Case register",
    )
    cycle = start(author, process)
    cycle = bpm.update_analysis(
        author, cycle, version=cycle.version, values={"indicator": indicator, "target_value": Decimal("2")}
    )
    approve(author, reviewer, cycle.revisions.get())
    cycle.refresh_from_db()
    row = bpm.refer(author, cycle, kind="task", reason="Implement", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=row.task)
    task = work.transition_task(actor=author, task=row.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    cycle = bpm.transition(author, cycle, "adopt", evidence="Training accepted", version=cycle.version)
    measure = m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate(),
        period_end=timezone.localdate(),
        actual_value=Decimal("4"),
        measured_by=author,
        state="DRAFT",
        legacy_unplanned=True,
        reviewer=reviewer,
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    # New verification requires an explicitly authorized measurement commitment.
    plan_execution(indicator=indicator)
    measure.state = "APPROVED"
    measure.save()
    with pytest.raises(ValidationError):
        bpm.transition(
            reviewer,
            cycle,
            "verify",
            evidence="Still four days",
            version=cycle.version,
            outcome="EFFECTIVE",
            measurement=measure,
        )
    reviewed = bpm.transition(
        reviewer,
        cycle,
        "verify",
        evidence="Still four days; revise validation step",
        version=cycle.version,
        outcome="PARTIAL",
        measurement=measure,
    )
    assert reviewed.outcome == "PARTIAL"


def test_element_context_survives_derivation_and_blocks_orphans(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    row = bpm.refer(author, cycle, kind="task", reason="Implementation", create=True)
    revision = cycle.revisions.get()
    bpm.link_element(author, revision, "T-0003", row)
    revision.refresh_from_db()
    with pytest.raises(ValidationError):
        bpm.save_revision(
            author, revision, xml=revision.xml.replace("T-0003", "Task_2"), version=revision.version
        )
    approve(author, reviewer, revision)
    assert cycle.revisions.get(purpose="TO_BE").element_references.count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_referral_creates_one_destination(actors, process):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL transaction locks")
    actor = actors[0]
    cycle = start(actor, process)
    barrier = Barrier(2)

    def submit(_):
        close_old_connections()
        try:
            person = get_user_model().objects.get(pk=actor.pk)
            barrier.wait(timeout=10)
            return bpm.refer(person, cycle, kind="task", reason="One required delivery", create=True).pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(submit, range(2)))
    assert len(set(ids)) == 1
    assert cycle.deliveries.filter(kind="task").count() == 1


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_fulfilment_creates_one_destination(actors, process, user_factory, unit):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL transaction locks")
    author = actors[0]
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = start(author, process)
    row = bpm.refer(author, cycle, kind="task", reason="Train the service desk", assignee=maker)
    barrier = Barrier(2)

    def submit(_):
        close_old_connections()
        try:
            person = get_user_model().objects.get(pk=maker.pk)
            barrier.wait(timeout=10)
            try:
                return bpm.fulfil_referral(person, row).task_id
            except PermissionDenied:
                return None
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = [pk for pk in pool.map(submit, range(2)) if pk]
    assert len(ids) == 1


def test_cycle_cancellation_does_not_require_effectiveness_fields(actors, process, client):
    author, reviewer = actors
    cycle, delivery = designed(actors, process)
    from tests.support.planning_helpers import plan_execution

    plan_execution(task=delivery.task)
    work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=delivery.task, target_status="DONE")
    cycle = bpm.transition(author, cycle, "adopt", evidence="Accepted", version=cycle.version)
    client.force_login(author)
    url = reverse("management:bpm-cycle", args=[cycle.pk])
    response = client.get(url)
    cancel = next(item for item in response.context["action_forms"] if item["operation"] == "cancel")
    assert set(cancel["form"].fields) == {"evidence", "version"}
    response = client.post(url, {"operation": "cancel", "version": cycle.version, "evidence": "Superseded"})
    assert response.status_code == 302
    cycle.refresh_from_db()
    assert cycle.state == "CANCELLED"


def test_cycle_failed_decision_retains_evidence(actors, process, client):
    cycle = start(actors[0], process)
    client.force_login(actors[0])
    response = client.post(
        reverse("management:bpm-cycle", args=[cycle.pk]),
        {
            "operation": "defer",
            "version": cycle.version - 1,
            "evidence": "Waiting for delivery funding",
        },
    )
    assert response.status_code == 200
    assert response.context["form"].errors
    action = next(item for item in response.context["action_forms"] if item["operation"] == "defer")
    assert action["form"]["evidence"].value() == "Waiting for delivery funding"
    cycle.refresh_from_db()
    assert cycle.state == "ANALYZE"


def test_model_return_uses_review_permission_without_approval(actors, process, user_factory, unit, client):
    author = actors[0]
    cycle = start(author, process)
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    role = AccessRole.objects.create(code="PROCESS_RETURN_ONLY", name="Return process models")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.review"])
    )
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
    client.force_login(reviewer)
    response = client.get(reverse("management:bpm-model", args=[revision.pk]))
    assert response.status_code == 200
    assert response.context["can_return"]
    assert not response.context["can_approve"]


def test_cycle_ui_hides_actions_without_participant_unit_permission(
    actors, process, unit, other_unit, user_factory, client
):
    from core.models import Role

    author = actors[0]
    role = AccessRole.objects.get(code="BPM_TEST")
    RoleAssignment.objects.create(user=author, role=role, unit=other_unit)
    participant = m.ITProcess.objects.create(
        code="PARTICIPANT",
        name="Other process",
        description="Other scope",
        purpose="Coordinate",
        inputs="Input",
        outputs="Output",
        category=process.category,
        unit=other_unit,
        owner=author,
        next_review=process.next_review,
    )
    cycle = bpm.start(
        author,
        process,
        title="Shared",
        problem="Problem",
        expected_outcome="Outcome",
        due_date=process.next_review,
        participants=[participant],
    )
    editor = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=editor, role_id=Role.VIEWER, unit=other_unit)
    client.force_login(editor)
    # A separate process read grant permits discovery without mutation in the second unit.
    read_role = AccessRole.objects.create(code="PROCESS_READ", name="Process read")
    read_role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    RoleAssignment.objects.create(user=editor, role=read_role, unit=other_unit)
    response = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    assert response.status_code == 200
    assert not response.context["can_edit"]
    assert response.context["actions"] == []


def test_second_task_referral_creates_another_delivery(actors, process, client):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    client.force_login(author)
    url = reverse("management:bpm-referral", args=[cycle.pk, "task"])
    for reason in ("First task", "Second task"):
        key = client.get(url).context["form"].fields["referral_key"].initial
        response = client.post(
            url, {"mode": "create", "reason": reason, "required": "on", "referral_key": key}
        )
        assert response.status_code == 302
    tasks = m.ProcessDelivery.objects.filter(cycle=cycle, kind="task").exclude(task=None)
    assert sorted(tasks.values_list("reason", flat=True)) == ["First task", "Second task"]
    assert len({row.task_id for row in tasks}) == 2


def test_refer_rejects_a_request_for_an_already_routed_delivery(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    first = bpm.refer(author, cycle, kind="task", reason="First", create=True)
    with pytest.raises(ValidationError):
        bpm.refer(author, cycle, kind="task", reason="Second", create=True, key=first.key)
    # Linking the same destination again stays idempotent.
    assert bpm.refer(author, cycle, kind="task", reason="First", target=first.task).task_id == first.task_id


def test_followup_button_points_to_the_existing_followup(actors, process, client):
    cycle, _ = designed(actors, process)
    followup = bpm.start(
        actors[0],
        process,
        title=cycle.title,
        problem="Again",
        expected_outcome=cycle.expected_outcome,
        due_date=cycle.due_date,
        previous=cycle,
    )
    client.force_login(actors[0])
    response = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    assert not response.context["can_followup"] and response.context["followup"] == followup
    start_url = reverse("management:bpm-start", args=[process.pk]) + f"?previous={cycle.pk}"
    assert (
        client.get(start_url)["Location"]
        .split("?")[0]
        .endswith(reverse("management:bpm-cycle", args=[followup.pk]))
    )


def test_one_open_improvement_cycle_per_process(actors, process, client):
    author, _ = actors
    cycle = start(author, process)
    with pytest.raises(ValidationError):
        start(author, process)
    client.force_login(author)
    response = client.get(reverse("management:bpm-start", args=[process.pk]))
    assert response.status_code == 302 and str(cycle.pk) in response["Location"]
    detail = client.get(reverse("management:process-detail", args=[process.pk]))
    assert detail.context["open_cycle"] == cycle
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "cancel", evidence="Superseded by a new analysis", version=cycle.version)
    assert start(author, process).pk != cycle.pk


def test_deferred_cycle_is_open_and_not_overdue(actors, process):
    author, _ = actors
    cycle = start(author, process)
    cycle.refresh_from_db()
    cycle = bpm.transition(author, cycle, "defer", evidence="Budget freeze", version=cycle.version)
    m.ProcessCycle.objects.filter(pk=cycle.pk).update(due_date=timezone.localdate() - timedelta(days=1))
    cycle.refresh_from_db()
    assert not cycle.is_overdue
    with pytest.raises(ValidationError):
        start(author, process)


def _open_task(instance):
    from work.models import Task

    return (
        Task.objects.filter(source_type=instance._meta.label_lower, source_object_id=str(instance.pk))
        .exclude(status__in=["DONE", "CANCELLED"])
        .first()
    )


def test_measure_stage_asks_independent_reviewers(actors, process):
    from tests.support.planning_helpers import plan_execution

    author, reviewer = actors
    cycle, delivery = designed(actors, process)
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "adopt", evidence="Procedure and training accepted", version=cycle.version)
    cycle.refresh_from_db()
    assert cycle.state == "MEASURE"
    task = _open_task(cycle)
    assert task.assignee_id is None
    assert task.required_capability_id == "portfolio.processes.review"
    assert reviewer.notifications.filter(dedup_key=f"bpm-verify:{cycle.pk}:{reviewer.pk}").exists()
    assert not author.notifications.filter(dedup_key__startswith="bpm-verify:").exists()


def test_bpm_reviews_reach_the_decision_strip(actors, process, user_factory, unit):
    from core.models import Notification
    from governance.services.grc_work import waiting_decisions
    from tests.support.planning_helpers import plan_execution

    author, reviewer = actors
    # Returning a model needs review; only approvers are asked to review it (as the task requires).
    role = AccessRole.objects.create(code="PROCESS_RETURN_ONLY", name="Return process models")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.review"])
    )
    returner = user_factory(role=None)
    RoleAssignment.objects.create(user=returner, role=role, unit=unit)

    def strip(user):
        return {entry["label"]: (entry["count"], entry["url"]) for entry in waiting_decisions(user)}

    cycle = start(author, process)
    revision = cycle.revisions.get()
    revision = bpm.model_decision(author, revision, "submit", "", revision.version)
    assert strip(reviewer)["Process models to review"] == (
        1,
        reverse("management:bpm-model", args=[revision.pk]),
    )
    assert "Process models to review" not in strip(author)
    assert not Notification.objects.filter(
        dedup_key__startswith="bpm-model-submitted:", recipient=returner
    ).exists()

    bpm.model_decision(reviewer, revision, "approve", "Reviewed with process participants", revision.version)
    assert "Process models to review" not in strip(reviewer)
    cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "adopt", evidence="Procedure and training accepted", version=cycle.version)
    assert strip(reviewer)["Process improvements to verify"] == (
        1,
        reverse("management:bpm-cycle", args=[cycle.pk]),
    )
    assert "Process improvements to verify" not in strip(author)
    # Who can neither approve models nor verify improvements skips the per-row checks on every render.
    editor_role = AccessRole.objects.create(code="PROCESS_EDIT_ONLY", name="Edit processes")
    editor_role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.update"])
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=editor_role, unit=unit)
    assert bpm.visible(editor).filter(pk=cycle.pk).exists()
    with CaptureQueriesContext(connection) as queries:
        assert bpm.reviews_waiting(editor) == ([], [])
    assert not [query for query in queries if "governance_processcycle" in query["sql"]]


def test_cancelling_a_cycle_closes_pending_model_reviews(actors, process):
    author, _ = actors
    cycle = start(author, process)
    revision = cycle.revisions.get(purpose="AS_IS")
    bpm.model_decision(author, revision, "submit", "", revision.version)
    assert _open_task(revision)
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "cancel", evidence="Out of scope", version=cycle.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT" and _open_task(revision) is None


def test_approving_a_model_closes_sibling_reviews(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    chosen = cycle.revisions.get(purpose="TO_BE")
    sibling = bpm.create_revision(author, cycle, "TO_BE")
    sibling = bpm.model_decision(author, sibling, "submit", "", sibling.version)
    approve(author, reviewer, chosen)
    sibling.refresh_from_db()
    assert sibling.state == "DRAFT" and _open_task(sibling) is None


def _designing(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    return cycle


def test_referral_goes_to_a_destination_manager_who_declines_or_creates(actors, process, user_factory, unit):
    from work.permissions import can_view_task

    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    outsider = user_factory(role=Role.VIEWER, unit=unit)
    cycle = _designing(actors, process)
    assert set(bpm.referral_candidates(cycle, "project")) >= {maker}
    assert outsider not in bpm.referral_candidates(cycle, "project")
    with pytest.raises(ValidationError):
        bpm.refer(author, cycle, kind="project", reason="Build a triage queue", assignee=outsider)
    row = bpm.refer(
        author,
        cycle,
        kind="project",
        reason="Build a triage queue",
        assignee=maker,
        values={"title": "Triage"},
    )
    assert (row.assignee, row.title, row.project) == (maker, "Triage", None)
    task = _open_task(row)
    assert task.assignee == maker and task.source_url.endswith(f"/process-referrals/{row.pk}/")
    # A Processes task that names the kind asked for, not a GRC one (R3-PROC-07).
    with translation.override("en"):
        assert (task.domain_label, task.display_title) == (
            "Processes",
            f"Fulfil process referral (Project): {cycle.title}",
        )
    # The maker cannot open the cycle, yet sees the task the referral gave them.
    assert not bpm.visible(maker).filter(pk=cycle.pk).exists() and can_view_task(maker, task)
    assert maker.notifications.get(about=f"governance.processdelivery:{row.pk}").read_at is None
    with pytest.raises(PermissionDenied):
        bpm.decline_referral(outsider, row, "Not mine")
    with pytest.raises(ValidationError):
        bpm.decline_referral(maker, row, " ")

    bpm.decline_referral(maker, row, "No capacity this quarter")
    row.refresh_from_db()
    assert row.assignee is None and _open_task(row) is None
    assert author.notifications.filter(
        dedup_key__startswith=f"bpm-referral-declined:{row.pk}:", message__contains="No capacity"
    ).exists()
    assert maker.notifications.get(about=f"governance.processdelivery:{row.pk}").read_at is not None

    cycle.refresh_from_db()
    row = bpm.refer(author, cycle, kind="project", reason=row.reason, assignee=maker, key=row.key)
    assert _open_task(row).assignee == maker
    row = bpm.fulfil_referral(maker, row)
    assert row.project.title == "Triage" and row.assignee is None and _open_task(row) is None
    assert author.notifications.filter(dedup_key=f"bpm-referral-fulfilled:{row.pk}").exists()
    with pytest.raises(PermissionDenied):
        bpm.fulfil_referral(maker, row)


def test_destination_manager_handles_the_referral_on_its_page(actors, process, user_factory, unit, client):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    outsider = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(
        author,
        cycle,
        kind="project",
        reason="Build a triage queue",
        assignee=maker,
        values={"title": "Triage"},
    )
    url = reverse("management:bpm-referral-detail", args=[row.pk])
    client.force_login(outsider)
    assert client.get(url).status_code == 404
    client.force_login(maker)
    page = client.get(url)
    assert page.status_code == 200
    assert (
        cycle.problem in page.text
        and "Build a triage queue" in page.text
        and person_label(author) in page.text
    )
    assert all(f'name="operation" value="{op}"' in page.text for op in ("create", "link", "decline"))
    assert client.post(url, {"operation": "decline", "reason": ""}).status_code == 200
    assert client.post(url, {"operation": "decline", "reason": "No capacity"}).status_code == 302
    row.refresh_from_db()
    assert row.assignee is None
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="project", reason=row.reason, assignee=maker, key=row.key)
    response = client.post(url, {"operation": "create", "title": "Triage queue"})
    row.refresh_from_db()
    assert response.url.startswith(reverse("management:project-detail", args=[row.project_id]))
    assert row.project.title == "Triage queue"
    client.force_login(author)
    assert client.get(url).status_code == 200


def test_requester_picks_the_destination_manager_on_the_referral_form(
    actors, process, user_factory, unit, client
):
    from core.models import CapabilityCode
    from core.permissions import action_capability_candidates

    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    client.force_login(author)
    url = reverse("management:bpm-referral", args=[cycle.pk, "project"])
    form = client.get(url).context["form"]
    assert maker in form.fields["assignee"].queryset and "pending" in dict(form.fields["mode"].choices)
    data = {"mode": "pending", "reason": "Build a triage queue", "required": "on", "title": "Triage"}
    data["referral_key"] = form.fields["referral_key"].initial
    assert client.post(url, data).status_code == 200
    assert not cycle.deliveries.filter(kind="project").exists()
    assert client.post(url, data | {"assignee": maker.pk}).status_code == 302
    row = cycle.deliveries.get(kind="project")
    assert (row.assignee, row.title) == (maker, "Triage")
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).text
    assert f"Waiting for {person_label(maker)}" in page
    assert reverse("management:bpm-referral-detail", args=[row.pk]) in page

    # Nobody in the unit can create a planning need: no one to ask, so no pending route.
    AccessRole.objects.get(code="BPM_TEST").capabilities.remove(
        *Capability.objects.filter(
            code__in=action_capability_candidates(CapabilityCode.PLANNING_MANAGE, "create")
        )
    )
    form = client.get(reverse("management:bpm-referral", args=[cycle.pk, "demand"])).context["form"]
    assert "pending" not in dict(form.fields["mode"].choices) and "assignee" not in form.fields
    assert "No one in the cycle unit can create this record" in str(form.fields["mode"].help_text)


def test_closed_or_deferred_cycle_cancels_the_destination_manager_task(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(author, cycle, kind="task", reason="Train the desk", assignee=maker)
    assert _open_task(row)
    cycle.refresh_from_db()
    cycle = bpm.transition(author, cycle, "defer", evidence="Budget freeze", version=cycle.version)
    assert _open_task(row) is None
    # Both pages say the referral waits for the cycle to resume.
    on_hold = "On hold until the improvement cycle resumes."
    client.force_login(maker)
    assert on_hold in client.get(reverse("management:bpm-referral-detail", args=[row.pk])).text
    client.force_login(author)
    assert on_hold in client.get(reverse("management:bpm-cycle", args=[cycle.pk])).text
    cycle = bpm.transition(author, cycle, "resume", evidence="Budget released", version=cycle.version)
    assert _open_task(row).assignee == maker
    bpm.transition(author, cycle, "cancel", evidence="Out of scope", version=cycle.version)
    assert _open_task(row) is None
    with pytest.raises(PermissionDenied):
        bpm.fulfil_referral(maker, row)


def test_deferring_a_cycle_resets_pending_model_reviews(actors, process):
    author, _ = actors
    cycle = start(author, process)
    revision = cycle.revisions.get(purpose="AS_IS")
    bpm.model_decision(author, revision, "submit", "", revision.version)
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "defer", evidence="Budget freeze", version=cycle.version)
    revision.refresh_from_db()
    assert revision.state == "DRAFT" and _open_task(revision) is None
    assert author.notifications.filter(dedup_key__startswith=f"bpm-model-reset:{revision.pk}:").exists()


def test_every_coauthor_is_excluded_from_model_approval(actors, process):
    author, coauthor = actors
    cycle = start(author, process)
    revision = cycle.revisions.get(purpose="AS_IS")
    revision = bpm.save_revision(coauthor, revision, xml=revision.xml, version=revision.version)
    revision = bpm.save_revision(author, revision, xml=revision.xml, version=revision.version)
    revision = bpm.model_decision(author, revision, "submit", "Ready", revision.version)
    with pytest.raises(ValidationError):
        bpm.model_decision(coauthor, revision, "approve", "Looks right", revision.version)
    assert coauthor.pk in bpm.model_authors(revision)


def test_submission_note_is_shown_on_the_model(actors, process, client):
    author, reviewer = actors
    cycle = start(author, process)
    revision = cycle.revisions.get(purpose="AS_IS")
    bpm.model_decision(author, revision, "submit", "Interviewed the service desk", revision.version)
    client.force_login(reviewer)
    response = client.get(reverse("management:bpm-model", args=[revision.pk]))
    assert "Interviewed the service desk" in response.content.decode()


def test_unlink_form_carries_the_version_the_editor_refreshes(actors, process, client):
    author, _reviewer = actors
    cycle = start(author, process)
    revision = cycle.revisions.get(purpose="AS_IS")
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the procedure", create=True)
    element = bpm.parse_xml(revision.xml)[0]["id"]
    bpm.link_element(author, revision, element, delivery)
    client.force_login(author)
    html = client.get(reverse("management:bpm-model", args=[revision.pk])).content.decode()
    assert "data-bpm-version" in html


def make_indicator(owner, owned, unit, code):
    return m.PerformanceIndicator.objects.create(
        code=f"I-{code}",
        name=f"Indicator {code}",
        description="Elapsed days",
        unit=unit,
        process=owned,
        owner=owner,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=m.ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="DAYS", defaults={"label": "Days"}
        )[0],
        direction="AT_MOST",
        target_value=Decimal("2"),
        warning_value=Decimal("3"),
        periodicity="MONTHLY",
        calculation_method="Case register",
    )


def test_cycle_page_speaks_plain_language(actors, process, client):
    author, _ = actors
    cycle = start(author, process)
    other = OrganizationUnit.objects.create(code="OTH", name="Other unit")
    foreign = m.ITProcess.objects.create(
        code="OTH",
        name="Other process",
        description="Elsewhere",
        purpose="Elsewhere",
        inputs="Request",
        outputs="Decision",
        unit=other,
        owner=author,
        category=process.category,
        next_review=process.next_review,
    )
    own = make_indicator(author, process, process.unit, "OWN")
    make_indicator(author, foreign, other, "OTH")
    client.force_login(author)
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).content.decode()
    assert "BPM_" not in page
    assert gettext("Improvement started") in page
    assert person_label(author) in page
    form = client.get(reverse("management:bpm-edit", args=[cycle.pk])).context["form"]
    assert list(form.fields["indicator"].queryset) == [own]
    assert form.fields["participants"].label == gettext("Participating processes")


def test_verify_measurements_start_at_adoption(actors, process):
    author, _ = actors
    indicator = make_indicator(author, process, process.unit, "VER")
    cycle = start(author, process)
    cycle = bpm.update_analysis(
        author, cycle, version=cycle.version, values={"indicator": indicator, "target_value": Decimal("2")}
    )
    reviewer = actors[1]
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle = bpm.transition(author, cycle, "adopt", evidence="Accepted", version=cycle.version)
    plan_execution(indicator=indicator)
    today = timezone.localdate()
    rows = {}
    for key, end in (("before", today - timedelta(days=10)), ("on", today)):
        rows[key] = m.IndicatorMeasurement.objects.create(
            indicator=indicator,
            period_start=end - timedelta(days=5),
            period_end=end,
            actual_value=Decimal("1"),
            measured_by=author,
            approved_by=reviewer,
            state="APPROVED",
        )
    form = cycle_decision_form(reviewer, cycle, "verify")
    assert list(form.fields["measurement"].queryset) == [rows["on"]]


def test_unreadable_delivery_is_restricted_not_blocking(actors, process, client, user_factory, unit):
    author, reviewer = actors
    cycle, _delivery = designed(actors, process)
    role = AccessRole.objects.create(code="BPM_READER", name="Process reader")
    role.capabilities.add(*Capability.objects.filter(code__in=granular_codes_for_capability(bpm.CAP)))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    response = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    rows = [row for row in response.context["deliveries"] if row["row"].target]
    assert rows and all(row["restricted"] for row in rows)
    assert 'text-danger">' + gettext("Required before adoption") not in response.content.decode()


def test_followup_prefills_problem_when_previous_has_no_verification(actors, process, client):
    author, _ = actors
    cycle = start(author, process)
    cycle = bpm.transition(author, cycle, "cancel", evidence="No longer needed", version=cycle.version)
    assert not cycle.verification
    client.force_login(author)
    response = client.get(reverse("management:bpm-start", args=[process.pk]) + f"?previous={cycle.pk}")
    assert response.context["form"].initial["problem"] == cycle.problem


def test_followup_is_not_offered_while_another_cycle_is_open(actors, process, client):
    author, _ = actors
    first = start(author, process)
    bpm.transition(author, first, "cancel", evidence="Superseded by a new analysis", version=first.version)
    second = start(author, process)
    client.force_login(author)
    assert not client.get(reverse("management:bpm-cycle", args=[first.pk])).context["can_followup"]
    response = client.get(reverse("management:bpm-start", args=[process.pk]) + f"?previous={first.pk}")
    assert response.status_code == 302 and str(second.pk) in response["Location"]


def test_reviewer_sees_model_review_as_next_action(actors, process, client):
    author, reviewer = actors
    cycle = start(author, process)
    url = reverse("management:bpm-cycle", args=[cycle.pk])
    client.force_login(author)
    page = client.get(url)
    assert page.context["next_action"]["step"] == 1
    revision = cycle.revisions.get()
    bpm.model_decision(author, revision, "submit", "", revision.version)
    model_url = reverse("management:bpm-model", args=[revision.pk])
    page = client.get(url)
    assert not page.context["next_action"].get("viewer_decides")
    assert "Waiting for an independent reviewer" in page.text
    client.force_login(reviewer)
    next_action = client.get(url).context["next_action"]
    assert next_action["viewer_decides"] and next_action["decide_url"] == model_url


def test_readiness_names_the_waiting_referral_and_the_unfinished_task(actors, process, client):
    author, reviewer = actors
    cycle = _designing(actors, process)
    delivery = bpm.refer(author, cycle, kind="task", reason="Train the service desk", create=True)
    bpm.refer(author, cycle, kind="project", reason="Build a triage queue")
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    issues = bpm.readiness(cycle)
    assert "Waiting for referral: Project" in issues
    task_issue = next(issue for issue in issues if issue.startswith("Complete the task"))
    assert task_issue == f"Complete the task '{delivery.task.title}' (status: To do)"
    assert task_issue.url == reverse("management:task-detail", args=[delivery.task_id])
    client.force_login(author)
    next_action = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).context["next_action"]
    assert next_action["step"] == 3 and task_issue in next_action["pending"]


def test_finished_cycle_reads_not_carried_out_and_numbers_its_models(actors, process, client):
    author, reviewer = actors
    cycle, delivery = designed(actors, process)
    cycle = bpm.transition(author, cycle, "redesign", evidence="Simplify the form", version=cycle.version)
    first = cycle.revisions.get(purpose="TO_BE")
    second = bpm.create_revision(author, cycle, "TO_BE", parent=first)
    bpm.refer(author, cycle, kind="demand", reason="Budget the queue", required=False)
    approve(author, reviewer, second)
    plan_execution(task=delivery.task)
    work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=delivery.task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "adopt", evidence="Adopted", version=cycle.version)
    client.force_login(author)
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    labels = {row["label"]: row["state"] for row in page.context["models"]}
    assert labels == {"AS IS v1": "Approved", "TO BE v1": "Approved", "TO BE v2": "Adopted"}
    assert page.context["baseline_label"] == "TO BE v2"
    assert "Not carried out: the cycle has moved past implementation." in page.text
    assert "Awaiting referral" not in page.text
    # Each model step names its model, linked (R5-PROC-02).
    model = reverse("management:bpm-model", args=[second.pk])
    assert f'Model approved: <a href="{model}?' in page.text and ">TO BE v2</a>" in page.text
    assert "Identify the applicable preparation work" not in page.text
    assert not page.context["next_action"]["viewer_decides"]
    client.force_login(reviewer)
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    assert page.context["next_action"]["decide_url"].endswith("#decision-verify")
    assert page.context["next_action"]["viewer_decides"] and 'id="decision-verify" open' in page.text


def test_task_from_a_cycle_takes_its_contribution_and_links_back(actors, process, client):
    author, _reviewer = actors
    cycle = _designing(actors, process)
    task = bpm.refer(
        author, cycle, kind="task", reason="Train the service desk\nOne session per shift", create=True
    ).task
    assert task.title == "Train the service desk" and cycle.title in task.description
    client.force_login(author)
    page = client.get(reverse("management:task-detail", args=[task.pk]))
    cycle_url = reverse("management:bpm-cycle", args=[cycle.pk])
    assert page.context["provenance"] == {"label": f"Improvement cycle {cycle.title}", "url": cycle_url}
    assert cycle_url in page.text


@pytest.mark.locale("pt-br")
def test_editor_texts_and_record_dates_follow_the_reader_language(actors, process, client, unit):
    from datetime import date

    from django.utils.text import format_lazy

    from core.localization import localized_date

    author, _reviewer = actors
    cycle = _designing(actors, process)
    task = work.create_task(
        actor=author,
        title=format_lazy("{} · {}", "Check", localized_date(date(2026, 6, 30))),
        unit=unit,
        assignee=author,
    )
    client.force_login(author)
    field = (
        client.get(reverse("management:bpm-referral", args=[cycle.pk, "task"]))
        .context["form"]
        .fields["target"]
    )
    assert field.label_from_instance(task) == f"Check · 30/06/2026 · A fazer · {person_label(author)}"
    page = client.get(reverse("management:bpm-model", args=[cycle.revisions.get(purpose="TO_BE").pk]))
    texts = page.context["editor_texts"]
    assert texts["General"] == "Geral" and texts["Run on the platform"] == "Executar na plataforma"
    # A start "Starts on" a record type, not a date; the moments of a record are events.
    assert (texts["Starts on"], texts["Created"], texts["{field} becomes"]) == (
        "Inicia com",
        "Criação",
        "{field} passa a",
    )
    assert 'id="bpm-translations"' in page.text


def test_destination_manager_creates_a_task_named_by_the_contribution(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(
        author, cycle, kind="task", reason="Train the service desk\nOne per shift", assignee=maker
    )
    url = reverse("management:bpm-referral-detail", args=[row.pk])
    client.force_login(maker)
    title = client.get(url).context["create_form"]["title"].initial
    assert title == "Train the service desk"
    assert client.post(url, {"operation": "create", "title": title}).status_code == 302
    row.refresh_from_db()
    assert row.task.title == "Train the service desk" and cycle.title in row.task.description
    # A second submit of the same form finds it handled, not a refusal.
    response = client.post(url, {"operation": "create", "title": title}, follow=True)
    assert "This referral was already handled." in response.text
    assert cycle.deliveries.filter(kind="task").exclude(task=None).count() == 1


def test_reassigned_referral_settles_the_previous_request(actors, process, user_factory, unit):
    author, _reviewer = actors
    first, second = (user_factory(role=Role.PROJECT_MANAGER, unit=unit) for _ in range(2))
    cycle = _designing(actors, process)
    row = bpm.refer(author, cycle, kind="project", reason="Build a triage queue", assignee=first)
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="project", reason=row.reason, assignee=second, key=row.key)
    about = f"governance.processdelivery:{row.pk}"
    assert first.notifications.get(about=about).read_at is not None
    assert second.notifications.get(about=about).read_at is None
    assert _open_task(row).assignee == second


def test_owner_resolves_an_assigned_referral_from_the_routing_form(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(author, cycle, kind="task", reason="Train the desk", assignee=maker)
    task = _open_task(row)
    client.force_login(author)
    url = reverse("management:bpm-referral", args=[cycle.pk, "task"]) + f"?referral={row.pk}"
    data = {"mode": "create", "reason": row.reason, "required": "on", "referral_key": row.key}
    assert client.post(url, data).status_code == 302
    row.refresh_from_db()
    task.refresh_from_db()
    assert row.task_id and row.assignee is None and task.status == "CANCELLED"


def test_readiness_links_the_routing_form_only_for_who_can_route(actors, process, user_factory, unit):
    author, reviewer = actors
    role = AccessRole.objects.create(code="BPM_READER", name="Process reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    cycle = _designing(actors, process)
    bpm.refer(author, cycle, kind="task", reason="Train the desk", create=True)
    bpm.refer(author, cycle, kind="project", reason="Build a triage queue")
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()

    def waiting(viewer):
        return next(i for i in bpm.readiness(cycle, viewer=viewer) if i.startswith("Waiting for referral"))

    assert waiting(author).url and waiting(reader).url is None


def test_owner_sees_adoption_as_next_action_once_ready(actors, process, client):
    author, _reviewer = actors
    cycle, delivery = designed(actors, process)
    plan_execution(task=delivery.task)
    work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=delivery.task, target_status="DONE")
    client.force_login(author)
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    next_action = page.context["next_action"]
    assert next_action["viewer_decides"] and next_action["decide_url"].endswith("#decision-adopt")
    assert 'id="decision-adopt" open' in page.text


def test_cancelling_a_deferred_cycle_forgets_its_resume_stage(actors, process, client):
    author, _reviewer = actors
    cycle = start(author, process)
    cycle = bpm.transition(author, cycle, "defer", evidence="Budget freeze", version=cycle.version)
    cycle = bpm.transition(author, cycle, "cancel", evidence="Out of scope", version=cycle.version)
    assert cycle.resume_state == ""
    client.force_login(author)
    assert client.get(reverse("management:bpm-cycle", args=[cycle.pk])).context["next_action"]["step"] == 0


def test_destination_manager_refused_the_cycle_project_sees_why(actors, process, user_factory, unit, client):
    from core.models import CapabilityCode

    author, _reviewer = actors
    role = AccessRole.objects.create(code="TASKS_ONLY", name="Tasks only")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.TASKS_MANAGE))
    )
    maker = user_factory(role=None)
    RoleAssignment.objects.create(user=maker, role=role, unit=unit)
    cycle = _designing(actors, process)
    bpm.refer(author, cycle, kind="project", reason="Build a triage queue", create=True)
    cycle.refresh_from_db()
    row = bpm.refer(author, cycle, kind="task", reason="Train the desk", assignee=maker)
    client.force_login(maker)
    url = reverse("management:bpm-referral-detail", args=[row.pk])
    response = client.post(url, {"operation": "create", "title": "Train the desk"})
    assert response.status_code == 200 and "This destination is outside your access." in response.text
    row.refresh_from_db()
    assert row.assignee == maker and row.task_id is None


def test_submit_after_the_cycle_was_deferred_says_it_is_on_hold(actors, process, user_factory, unit, client):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(author, cycle, kind="task", reason="Train the desk", assignee=maker)
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "defer", evidence="Budget freeze", version=cycle.version)
    client.force_login(maker)
    url = reverse("management:bpm-referral-detail", args=[row.pk])
    response = client.post(url, {"operation": "create", "title": "Train the desk"}, follow=True)
    assert response.redirect_chain[-1][0].startswith(url)
    assert "On hold until the improvement cycle resumes." in response.text
    assert "This referral was already handled." not in response.text


def test_the_destination_manager_leads_what_they_create_and_keeps_reading_the_referral(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(
        author,
        cycle,
        kind="project",
        reason="Integrate the HR system with the directory",
        assignee=maker,
        values={"title": "Triage"},
    )
    row = bpm.fulfil_referral(maker, row)
    # R3-PROC-01: the maker manages the project, which says what the cycle expects of it.
    assert row.project.manager == maker
    assert "Integrate the HR system with the directory" in row.project.description
    # R3-PROC-06: the referral page stays readable for who fulfilled it, without the cycle.
    assert not bpm.visible(maker).filter(pk=cycle.pk).exists()
    client.force_login(maker)
    page = client.get(reverse("management:bpm-referral-detail", args=[row.pk]))
    assert page.status_code == 200 and "Fulfilled by you:" in page.text and "Triage" in page.text


def test_a_declined_referral_tells_the_cycle_who_declined_and_why(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    cycle = _designing(actors, process)
    row = bpm.refer(author, cycle, kind="project", reason="Build a triage queue", assignee=maker)
    bpm.decline_referral(maker, row, "No capacity this quarter")
    cycle_url = reverse("management:bpm-cycle", args=[cycle.pk])
    client.force_login(author)
    page = client.get(cycle_url).text
    assert f"Declined by {person_label(maker)}: No capacity this quarter" in page
    assert "Choose another route" in page
    # Who declined still reads the referral and the reason they gave.
    client.force_login(maker)
    detail = client.get(reverse("management:bpm-referral-detail", args=[row.pk]))
    assert detail.status_code == 200 and "No capacity this quarter" in detail.text
    # Routed again, the decline no longer stands.
    cycle.refresh_from_db()
    bpm.refer(author, cycle, kind="project", reason=row.reason, assignee=maker, key=row.key)
    client.force_login(author)
    page = client.get(cycle_url).text
    assert "Declined by" not in page and f"Waiting for {person_label(maker)}" in page


def test_the_cycle_history_has_one_line_per_step_and_the_decline_reason(
    actors, process, user_factory, unit, client
):
    import uuid
    from contextlib import contextmanager

    from core.audit import audit_request_id
    from core.models import AuditEvent

    @contextmanager
    def web_request():
        token = audit_request_id.set(uuid.uuid4())
        try:
            yield
        finally:
            audit_request_id.reset(token)

    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    with web_request():
        cycle = _designing(actors, process)
    with web_request():
        row = bpm.refer(author, cycle, kind="project", reason="Build a triage queue", assignee=maker)
    # An edit made on its own is not a step: it keeps its line, even right before a step's rows.
    with web_request():
        cycle.refresh_from_db()
        cycle.due_date += timedelta(days=1)
        cycle.save()
    with web_request():
        bpm.decline_referral(maker, row, "No capacity this quarter")
    client.force_login(author)
    history = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).context["history"]
    actions = [event.action for event in history]
    # Newest first: each step saved twice (UPDATE row and named event) shows once; the lone edit stays.
    assert actions[:3] == ["WORKFLOW_BPM_REFERRAL_DECLINED", "UPDATE", "WORKFLOW_BPM_REFERRED"]
    assert actions.count("WORKFLOW_BPM_REFERRED") == 1 and actions.count("UPDATE") == 1
    assert "CREATE" not in actions and actions[-1] == "WORKFLOW_BPM_STARTED"
    assert AuditEvent.objects.filter(object_id=str(cycle.pk), action="UPDATE").count() > 5
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).text
    # R4-PROC-02: each referral step names its kind, and a routing whom it went to.
    assert f"{person_label(maker)} · Referral declined: Project — No capacity this quarter</li>" in page
    assert page.count(f"Delivery routed: Project → {person_label(maker)}</li>") == 1


def test_routing_shows_each_route_its_fields_and_offers_open_tasks_with_status(actors, process, client):
    from work.models import Task

    author, _reviewer = actors
    cycle = _designing(actors, process)
    open_task = work.create_task(actor=author, title="Open work", unit=process.unit, assignee=author)
    closed = work.create_task(actor=author, title="Dropped work", unit=process.unit, assignee=author)
    Task.objects.filter(pk=closed.pk).update(status="CANCELLED")
    client.force_login(author)
    # R3-PROC-09: every route is secondary; the primary button is the next action's.
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).text
    improvement = reverse("management:bpm-referral", args=[cycle.pk, "improvement"])
    assert ">Service improvement</a>" in page and f'ui-button-primary" href="{improvement}"' not in page
    # R3-PROC-11: terminal tasks are not offered; each option tells its status and assignee.
    response = client.get(reverse("management:bpm-referral", args=[cycle.pk, "task"]))
    target = response.context["form"].fields["target"]
    labels = [label for value, label in target.choices if value]
    assert f"Open work · {open_task.get_status_display()} · {person_label(author)}" in labels
    assert not any("Dropped work" in label for label in labels)
    assert target.widget.attrs["data-searchable"]
    # R3-PROC-05: each route hides what it does not use; the destination manager is marked for a request.
    page = client.get(reverse("management:bpm-referral", args=[cycle.pk, "project"])).text
    assert 'data-hides-fields="link:assignee link:title create:target create:assignee pending:target"' in page
    assert 'data-field-name="assignee" data-required-when="mode=pending"' in page


def _process_reader(user_factory, unit):
    role = AccessRole.objects.create(code="BPM_READER", name="Process reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    return reader


def test_the_cycle_history_names_the_fulfilled_record_for_who_can_read_it(
    actors, process, user_factory, unit, client
):
    author, _reviewer = actors
    maker = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    reader = _process_reader(user_factory, unit)
    cycle = _designing(actors, process)
    row = bpm.refer(
        author,
        cycle,
        kind="project",
        reason="Build a triage queue",
        assignee=maker,
        values={"title": "Triage"},
    )
    row = bpm.fulfil_referral(maker, row)
    url = reverse("management:bpm-cycle", args=[cycle.pk])
    client.force_login(author)
    page = client.get(url).text
    link = reverse("management:project-detail", args=[row.project.pk])
    assert (
        f'Referral fulfilled: Project <a href="{link}?' in page and f">{escape(row.project)}</a></li>" in page
    )
    client.force_login(reader)
    assert "Referral fulfilled: Project Restricted record</li>" in client.get(url).text


def test_owner_waives_a_declined_change_and_adopts_without_returning_to_design(
    actors, process, user_factory, unit, client
):
    from core.models import AuditEvent

    author, reviewer = actors
    reason = "The directory project already covers recertification"
    cycle = _designing(actors, process)
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    cycle.refresh_from_db()
    change = bpm.refer(author, cycle, kind="change", reason="Configure recertification", assignee=reviewer)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    bpm.decline_referral(reviewer, change, "Not a separate change")
    plan_execution(task=delivery.task)
    work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=delivery.task, target_status="DONE")
    cycle.refresh_from_db()
    assert cycle.state == "IMPLEMENT" and bpm.readiness(cycle) == ["Waiting for referral: Change"]
    waive = reverse("management:bpm-referral-waive", args=[change.pk])
    # Only who may route the cycle waives it, and only a declined referral.
    client.force_login(_process_reader(user_factory, unit))
    assert client.post(waive, {"reason": reason}).status_code == 302 and bpm.waivers(cycle) == {}
    with pytest.raises(ValidationError):
        bpm.waive_referral(author, delivery, reason)
    url = reverse("management:bpm-cycle", args=[cycle.pk])
    client.force_login(author)
    page = client.get(url).text
    assert page.count("Waive this delivery (accept the decline)") == 1
    assert (
        'Justification <span class="field-required"' in page
    )  # marked as the other cycle forms (R5-PROC-03)
    client.post(waive, {"reason": reason})
    cycle.refresh_from_db()
    assert bpm.readiness(cycle) == []
    assert not author.notifications.filter(
        about=f"governance.processdelivery:{change.pk}", read_at=None
    ).exists()
    page = client.get(url)
    assert f"Waived by {person_label(author)}: {reason}" in page.text
    assert "Waive this delivery (accept the decline)" not in page.text
    assert page.context["next_action"]["viewer_decides"]
    assert page.context["next_action"]["pending"] == [f"Waived: Change — {reason}"]
    assert page.text.count(f"Delivery waived: Change — {reason}</li>") == 1
    assert AuditEvent.objects.filter(object_id=str(cycle.pk), action=bpm.WAIVED).count() == 1
    cycle = bpm.transition(author, cycle, "adopt", evidence="Procedure in use", version=cycle.version)
    assert cycle.state == "MEASURE"
    # Past implementation, whoever declined still reads the waiver, as on the cycle page (R5-PROC-01).
    client.force_login(reviewer)
    referral = client.get(reverse("management:bpm-referral-detail", args=[change.pk])).text
    assert f"Waived by {person_label(author)}: {reason}" in referral and "Not carried out" not in referral


def _add_task(xml, ident):
    return xml.replace("</process>", f'<userTask id="{ident}" name="Check" /></process>')


def test_save_codes_new_elements_and_returns_the_coded_model(actors, process, client):
    author = actors[0]
    cycle = start(author, process)
    revision = cycle.revisions.get()
    process.refresh_from_db()
    # The starter diagram is coded when the model is created: P-0001, SE-0002, T-0003, EE-0004, SF-0005/6.
    assert 'id="T-0003"' in revision.xml and process.next_element_seq == 7
    stale = m.ITProcess.objects.get(pk=process.pk)
    client.force_login(author)
    endpoint = reverse("management:bpm-model-data", args=[revision.pk])
    result = client.post(
        endpoint,
        json.dumps({"version": revision.version, "xml": _add_task(revision.xml, "Activity_0x7")}),
        content_type="application/json",
    ).json()
    revision.refresh_from_db()
    assert (
        result["xml"] == revision.xml
        and 'id="UT-0007"' in revision.xml
        and "Activity_0x7" not in revision.xml
    )
    assert result["digest"] == hashlib.sha256(revision.xml.encode()).hexdigest()
    stale.name = "Case handling and triage"
    stale.save()  # an edit made from a copy loaded before the model save
    process.refresh_from_db()
    assert (process.name, process.next_element_seq) == ("Case handling and triage", 8)
    page = client.get(reverse("management:bpm-model", args=[revision.pk])).context["editor_config"]
    assert (page["next_seq"], page["process_code"], page["prefixes"]["userTask"]) == (8, "BPM", "UT")


def test_derived_revisions_keep_codes_and_siblings_never_share_a_number(actors, process):
    author = actors[0]
    cycle = start(author, process)
    source = cycle.revisions.get()
    first, second = (bpm.create_revision(author, cycle, source.purpose, parent=source) for _ in range(2))
    assert first.xml == second.xml == source.xml
    created = AuditEvent.objects.filter(action="WORKFLOW_BPM_MODEL_CREATED", metadata__revision=str(first.pk))
    assert "id_map" not in created.get().metadata
    # Both editors opened with next_seq 7 and drew a user task UT-0007: the second save is recoded.
    first = bpm.save_revision(author, first, xml=_add_task(first.xml, "UT-0007"), version=first.version)
    second = bpm.save_revision(author, second, xml=_add_task(second.xml, "UT-0007"), version=second.version)
    assert 'id="UT-0007"' in first.xml and 'id="UT-0008"' in second.xml and 'id="UT-0007"' not in second.xml
    # Saving again keeps the codes this revision already has.
    again = bpm.save_revision(author, second, xml=second.xml, version=second.version)
    assert again.xml == second.xml
    process.refresh_from_db()
    assert process.next_element_seq == 9


def test_legacy_random_ids_are_coded_with_their_element_links(actors, process):
    author = actors[0]
    cycle = start(author, process)
    source = cycle.revisions.get()
    # A model saved before element codes existed, with an activity linked to the cycle context.
    m.ProcessModelRevision.objects.filter(pk=source.pk).update(xml=bpm.starter(process))
    source.refresh_from_db()
    row = bpm.refer(author, cycle, kind="task", reason="Implementation", create=True)
    bpm.link_element(author, source, "Task_1", row)
    derived = bpm.create_revision(author, cycle, source.purpose, parent=source)
    assert 'id="T-0009"' in derived.xml and "Task_1" not in derived.xml
    assert list(derived.element_references.values_list("element_id", flat=True)) == ["T-0009"]
    created = AuditEvent.objects.get(action="WORKFLOW_BPM_MODEL_CREATED", metadata__revision=str(derived.pk))
    assert created.metadata["id_map"]["Task_1"] == "T-0009"
    # The legacy draft itself is coded on its next save, and its link follows.
    source.refresh_from_db()
    source = bpm.save_revision(author, source, xml=source.xml, version=source.version)
    assert list(source.element_references.values_list("element_id", flat=True)) == ["T-0015"]


def test_a_save_that_takes_no_number_leaves_the_process_unaudited(actors, process):
    author = actors[0]
    revision = start(author, process).revisions.get()
    trail = AuditEvent.objects.filter(object_type="governance.itprocess", object_id=str(process.pk))
    before = trail.count()
    revision = bpm.save_revision(author, revision, xml=revision.xml, version=revision.version)
    assert trail.count() == before
    bpm.save_revision(author, revision, xml=_add_task(revision.xml, "Activity_0x7"), version=revision.version)
    assert trail.count() == before + 1


def _executable(*, performer="owner"):
    """Four top-level starts (a person, a message, a timer cycle, a record event) into one task."""
    task = {"govtic__performer": performer} if performer else {}
    body = (
        element("startEvent", "SE-0951")
        + element(
            "startEvent",
            "SE-0952",
            '<bpmn:messageEventDefinition id="MED_1" messageRef="MSG-0950" />',
        )
        + element(
            "startEvent",
            "SE-0953",
            '<bpmn:timerEventDefinition id="TED_1"><bpmn:timeCycle>R2/PT1H</bpmn:timeCycle></bpmn:timerEventDefinition>',
        )
        + element(
            "startEvent",
            "SE-0954",
            '<bpmn:conditionalEventDefinition id="CED_1"><bpmn:condition xsi:type="bpmn:tFormalExpression">'
            "record.priority == 'HIGH'</bpmn:condition></bpmn:conditionalEventDefinition>",
            govtic__trigger="state:status:DONE",
            govtic__objectType="work.task",
        )
        + element("userTask", "UT-0955", name="Handle", **task)
        + element("endEvent", "EE-0956")
        + "".join(flow(f"SF-0{n}", f"SE-0{n - 5}", "UT-0955") for n in range(956, 960))
        + flow("SF-0960", "UT-0955", "EE-0956")
    )
    return definitions(body, root='<bpmn:message id="MSG-0950" name="Intake" />')


def _design_executable(actors, process, xml):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    revision = cycle.revisions.get(purpose="TO_BE")
    revision = bpm.save_revision(author, revision, xml=xml, version=revision.version)
    return cycle, delivery, revision


def test_only_a_to_be_model_can_be_executable(actors, process):
    author = actors[0]
    revision = start(author, process).revisions.get(purpose="AS_IS")
    revision = bpm.save_revision(author, revision, xml=_executable(), version=revision.version)
    with pytest.raises(ValidationError, match="Only a TO BE model can be executable."):
        bpm.model_decision(author, revision, "submit", "", revision.version)


def test_an_invalid_executable_model_lists_its_problems_at_submission(actors, process):
    author = actors[0]
    _cycle, _delivery, revision = _design_executable(actors, process, _executable(performer=None))
    with pytest.raises(ValidationError) as caught:
        bpm.model_decision(author, revision, "submit", "", revision.version)
    assert caught.value.messages == ["Handle (UT-0955): Choose who performs this task."]
    revision.refresh_from_db()
    assert revision.state == "DRAFT"


def test_approving_an_executable_to_be_deploys_it_live_from_owner_adoption(actors, process):
    author, reviewer = actors
    cycle, delivery, revision = _design_executable(actors, process, _executable())
    approve(author, reviewer, revision)
    deployment = m.ProcessDeployment.objects.get(revision=revision)
    assert (deployment.process, deployment.digest) == (process, revision.digest)
    assert deployment.graph["starts"] == ["SE-0951", "SE-0952", "SE-0953", "SE-0954"]
    triggers = {t.element_id: t for t in deployment.triggers.all()}
    assert {key: t.kind for key, t in triggers.items()} == {
        "SE-0951": "none",
        "SE-0952": "message",
        "SE-0953": "timer",
        "SE-0954": "event",
    }
    assert triggers["SE-0952"].message_name == "Intake"
    assert triggers["SE-0953"].next_due > timezone.now()
    event = triggers["SE-0954"]
    assert (event.object_type, event.message_name, event.filter, event.condition) == (
        "work.task",
        "state:status:DONE",
        {},
        "record.priority == 'HIGH'",
    )
    assert not deployment.is_live
    with pytest.raises(ValidationError):
        deployment.save()
    with pytest.raises(ValidationError):
        deployment.delete()

    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    bpm.transition(author, cycle, "adopt", evidence="Procedure accepted", version=cycle.version)
    assert deployment.is_live


def test_adoption_waits_for_the_task_pools_the_version_gives_tasks_to_to_be_open(
    actors, process, client, user_factory
):
    from urllib.parse import urlencode

    from work.models import TaskPoolPolicy

    author, reviewer = actors
    role = AccessRole.objects.get(pk="BPM_TEST")
    cycle, delivery, revision = _design_executable(actors, process, _executable(performer=f"role:{role.id}"))
    approve(author, reviewer, revision)
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    closed = (
        f"Open the task pool {process.unit.code} · {role.display_name}: the process gives it tasks that nobody "
        "can take while it is closed."
    )
    query = urlencode({"unit": process.unit_id, "required_role": role.pk})
    assert [(issue, issue.url) for issue in bpm.readiness(cycle, viewer=author)] == [
        (closed, f"{reverse('management:pool-policy-create')}?{query}")
    ]
    # Whoever cannot configure the pools of that unit reads who opens it, instead of a link.
    reader = user_factory(role=Role.VIEWER, unit=process.unit)
    assert [(issue, issue.url) for issue in bpm.readiness(cycle, viewer=reader)] == [
        (f"{closed} A task manager of {process.unit.code} opens it.", None)
    ]
    with pytest.raises(ValidationError, match="Open the task pool"):
        bpm.transition(author, cycle, "adopt", evidence="Procedure accepted", version=cycle.version)
    client.force_login(author)
    page = client.get(reverse("management:bpm-cycle", args=[cycle.pk])).text
    assert escape(closed) in page
    # A policy that keeps self-claim off is edited to open the pool.
    policy = TaskPoolPolicy.objects.create(unit=process.unit, required_role=role, configured_by=author)
    edit = reverse("management:pool-policy-edit", args=[policy.pk])
    assert [issue.url for issue in bpm.readiness(cycle, viewer=author)] == [edit]
    TaskPoolPolicy.objects.filter(pk=policy.pk).update(self_claim_enabled=True)
    assert bpm.readiness(cycle) == []
    bpm.transition(author, cycle, "adopt", evidence="Procedure accepted", version=cycle.version)
    assert m.ProcessDeployment.objects.get(revision=revision).is_live


def test_a_cycle_decision_lists_each_blocker_and_a_capability_pool_links_by_its_code(actors, process, client):
    from urllib.parse import urlencode

    author, reviewer = actors
    role = AccessRole.objects.get(pk="BPM_TEST")
    capability = Capability.objects.get(code="portfolio.processes.update")
    xml = simple(
        ("userTask", "UT-0002", {"name": "Review", "govtic__performer": f"role:{role.id}"}),
        ("userTask", "UT-0003", {"name": "Check", "govtic__performer": f"capability:{capability.code}"}),
    )
    cycle, delivery, revision = _design_executable(actors, process, xml)
    approve(author, reviewer, revision)
    plan_execution(task=delivery.task)
    task = work.transition_task(actor=author, task=delivery.task, target_status="IN_PROGRESS")
    work.transition_task(actor=author, task=task, target_status="DONE")
    cycle.refresh_from_db()
    closed = [
        f"Open the task pool {process.unit.code} · {holder.display_name}: the process gives it tasks that "
        "nobody can take while it is closed."
        for holder in (capability, role)
    ]
    issues = bpm.readiness(cycle, viewer=author)
    assert [str(issue) for issue in issues] == closed
    query = urlencode({"unit": process.unit_id, "required_capability": capability.code})
    assert issues[0].url == f"{reverse('management:pool-policy-create')}?{query}"
    client.force_login(author)
    page = client.post(
        reverse("management:bpm-cycle", args=[cycle.pk]),
        {"operation": "adopt", "evidence": "Procedure accepted", "version": cycle.version},
    ).text
    assert all(f"<li>{escape(text)}</li>" in page for text in closed)  # each blocker its own item


def test_a_documentary_model_is_not_deployed(actors, process, client):
    cycle, _delivery = designed(actors, process)
    assert not m.ProcessDeployment.objects.exists()
    client.force_login(actors[0])
    page = client.get(reverse("management:bpm-model", args=[cycle.selected_id])).content.decode()
    assert ">Executable</span>" not in page


def test_the_model_page_shows_executable_and_deployed(actors, process, client):
    author, reviewer = actors
    _cycle, _delivery, revision = _design_executable(actors, process, _executable())
    client.force_login(author)
    page = client.get(reverse("management:bpm-model", args=[revision.pk])).content.decode()
    assert ">Executable</span>" in page and "Deployed" not in page
    approve(author, reviewer, revision)
    page = client.get(reverse("management:bpm-model", args=[revision.pk])).content.decode()
    assert "Deployed · not live" in page


def test_improvement_cycle_can_start_from_executable_process_operational_origin(actors, process):
    from governance.services import bpms_engine as engine
    from tests.support.bpms import adopt, run_jobs
    from work.models import Task

    owner, reviewer = actors
    xml = simple(("userTask", "UT-0002", {"name": "Step", "govtic__performer": "owner"}))
    adopt(actors, process, xml)
    adopt_cycle = m.ProcessCycle.objects.get(process=process)
    bpm.transition(
        reviewer, adopt_cycle, "verify", outcome="EFFECTIVE", evidence="Verified", version=adopt_cycle.version
    )
    instance = engine.start(owner, process, business_key="OP-1")
    run_jobs()
    task = Task.objects.get(
        source_type="governance.processtoken",
        source_object_id__in=[str(pk) for pk in instance.tokens.values_list("pk", flat=True)],
    )
    work.transition_task(actor=owner, task=task, action="done")
    run_jobs()

    today = timezone.localdate()
    cycle = bpm.start(
        owner,
        process,
        title="Improve executable process",
        problem="Observed deviation",
        expected_outcome="Faster execution",
        due_date=today + timedelta(days=30),
        origin_operation=(f"itprocess:{process.pk}", "COMPLETED", today - timedelta(days=1), today),
    )
    assert cycle.origin_snapshot["kind"] == "operational"
    assert cycle.origin_snapshot["process_key"] == f"itprocess:{process.pk}"
    other = m.ITProcess.objects.create(
        code="OTH-OP",
        name="Other process",
        description="Other",
        purpose="Other",
        inputs="In",
        outputs="Out",
        unit=process.unit,
        owner=owner,
        category=process.category,
        next_review=process.next_review,
    )
    foreign_cycle = m.ProcessCycle(
        process=other,
        unit=process.unit,
        owner=owner,
        created_by=owner,
        title="Mismatched origin",
        problem="Observed deviation",
        expected_outcome="Faster execution",
        due_date=today + timedelta(days=30),
        origin_snapshot=cycle.origin_snapshot,
    )
    with pytest.raises(ValidationError, match="workflow that supports this process"):
        foreign_cycle.full_clean()


def test_cycle_supports_multiple_service_improvement_deliveries(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    first = bpm.refer(author, cycle, kind="improvement", reason="Primary procedure update", create=True)
    second = bpm.refer(
        author,
        cycle,
        kind="improvement",
        reason="Staff training rollout",
        create=True,
        readiness_area="TRAINING",
    )
    assert first.improvement_id != second.improvement_id
    assert first.improvement.source_key == f"bpm:{cycle.pk}"
    assert second.improvement.source_key == f"bpm:{cycle.pk}:improvement:TRAINING:primary"

    long_key = "x" * 98
    third = bpm.refer(
        author,
        cycle,
        kind="improvement",
        reason="Long key improvement delivery",
        create=True,
        key=long_key,
    )
    assert third.key == long_key
    assert third.improvement.source_key == f"bpm:{cycle.pk}:{long_key}"
    linked_task = cycle.deliveries.get(kind="task", task=third.improvement.task)
    assert len(linked_task.key) <= 100
    replayed = bpm.refer(
        author,
        cycle,
        kind="improvement",
        reason="Long key improvement delivery",
        create=True,
        key=long_key,
    )
    assert replayed.pk == third.pk
