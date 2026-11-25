"""Regression tests for Process Management backend hardening & cross-slice review fixes."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    ModuleConfiguration,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.unit_scope import UnitScope
from governance import models as m
from governance.bpm_views import EDITOR_TEXTS
from governance.forms import ITProcessForm
from governance.management_views.process_steps import steps_payload
from governance.management_views.project_processes import team_choices
from governance.process_reference_views import detail_context
from governance.services import bpm, bpms_engine, process_reference
from governance.services.portfolio import hide_retired_choices, retirement_blockers
from governance.services.topology import set_process_services
from governance.templatetags.analysis_scope import analysis_notice_state
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another, approve, designed, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import simple
from tests.support.bpms import go_live, implement, process_editor
from tests.support.planning_helpers import plan_execution
from tests.support.project_processes import begin, pool
from tests.support.project_processes import world as _fixture_world
from work import services as work
from work.models import (
    Program,
    ProjectStatus,
    Task,
    TaskStatus,
    TaskStructure,
)

actors = _fixture_actors
process = _fixture_process
world = _fixture_world

pytestmark = pytest.mark.django_db


def _role_with(code: str, *capabilities):
    role = AccessRole.objects.create(code=code, name=code)
    codes = set()
    for cap in capabilities:
        if "." in str(cap) and Capability.objects.filter(code=cap).exists():
            codes.add(cap)
        else:
            codes.update(granular_codes_for_capability(cap))
    role.capabilities.add(*Capability.objects.filter(code__in=codes))
    return role


def _finish_task(actor, task):
    plan_execution(task=task)
    task = work.transition_task(actor=actor, task=task, target_status="IN_PROGRESS")
    return work.transition_task(actor=actor, task=task, target_status="DONE")


def _make_process(unit, owner, code="PRC-FIX", **extra):
    category = m.ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="BPM", defaults={"label": "Management"}
    )[0]
    defaults = {
        "code": code,
        "name": f"Process {code}",
        "description": "Process description",
        "purpose": "Process purpose",
        "inputs": "Input",
        "outputs": "Output",
        "unit": unit,
        "owner": owner,
        "category": category,
        "next_review": timezone.localdate() + timedelta(days=90),
    }
    defaults.update(extra)
    return m.ITProcess.objects.create(**defaults)


def _make_indicator(process, unit, owner, code):
    uom = m.ReferenceValue.objects.get_or_create(
        kind="INDICATOR_UNIT", code="DAYS", defaults={"label": "Days"}
    )[0]
    return m.PerformanceIndicator.objects.create(
        code=code,
        name=f"Indicator {code}",
        description="Elapsed days",
        unit=unit,
        process=process,
        owner=owner,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=uom,
        direction="AT_MOST",
        target_value=Decimal("2"),
        warning_value=Decimal("3"),
        periodicity="MONTHLY",
        calculation_method="Average days",
    )


# ---------------------------------------------------------------------------
# P0 — Steps baseline visibility leak
# ---------------------------------------------------------------------------


def test_steps_payload_hides_baseline_whose_cycle_is_outside_caller_visibility(
    actors, process, unit, user_factory
):
    owner, reviewer = actors
    other_unit = OrganizationUnit.objects.create(code="EXT-U", name="External Unit")
    full_role = AccessRole.objects.get(code="BPM_TEST")
    RoleAssignment.objects.create(user=owner, role=full_role, unit=other_unit)
    RoleAssignment.objects.create(user=reviewer, role=full_role, unit=other_unit)
    other_process = _make_process(other_unit, owner, code="EXT-P")

    cycle = start(owner, process)
    cycle = bpm.update_analysis(
        owner,
        cycle,
        version=cycle.version,
        values={"participants": [other_process]},
    )
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    to_be = cycle.revisions.get(purpose="TO_BE")
    to_be = bpm.save_steps(
        owner,
        to_be,
        steps=[{"code": "", "name": "Secret step", "performer": "owner", "predecessors": []}],
        responsibilities=[],
        version=to_be.version,
        convert=True,
    )
    delivery = bpm.refer(owner, cycle, kind="task", reason="Roll out", create=True)
    approve(owner, reviewer, to_be)
    cycle.refresh_from_db()
    _finish_task(owner, delivery.task)
    bpm.transition(owner, cycle, "adopt", evidence="Adopted", version=cycle.version)

    # A reader with access ONLY to `unit` (not `other_unit`) reads the process, not the cross-unit baseline.
    unit_only_reader = user_factory(role=Role.VIEWER, unit=unit)
    payload_owner = steps_payload(owner, process)
    payload_limited = steps_payload(unit_only_reader, process)
    assert payload_owner["in_force"] is not None
    assert len(payload_owner["steps"]) == 1
    assert payload_limited["in_force"] is None
    assert payload_limited["steps"] == []


# ---------------------------------------------------------------------------
# P0 — Lock ordering in bpm.start (lock_graph before row locks)
# ---------------------------------------------------------------------------


def test_bpm_start_acquires_graph_lock_before_catalog_row_locks(actors, process):
    owner, _reviewer = actors
    events = []

    import work.catalog_links as cl
    import work.project_services as ps

    orig_graph = ps.lock_graph
    orig_catalog = cl.lock_catalog_links

    def track_graph():
        events.append("lock_graph")
        return orig_graph()

    def track_catalog(*args, **kwargs):
        events.append("lock_catalog_links")
        return orig_catalog(*args, **kwargs)

    with (
        patch.object(ps, "lock_graph", side_effect=track_graph),
        patch.object(cl, "lock_catalog_links", side_effect=track_catalog),
    ):
        bpm.start(
            owner,
            process,
            title="Lock order check",
            problem="Deadlock risk",
            expected_outcome="Safe order",
            due_date=timezone.localdate() + timedelta(days=15),
        )

    assert "lock_graph" in events and "lock_catalog_links" in events
    assert events.index("lock_graph") < events.index("lock_catalog_links")


def test_process_edit_and_api_update_acquire_graph_lock_before_process_row_lock(
    actors, process, unit, client
):
    owner, _reviewer = actors
    client.force_login(owner)

    from django.db.models.query import QuerySet

    import work.project_services as ps

    orig_graph = ps.lock_graph
    orig_sfu = QuerySet.select_for_update

    def run_and_capture(callback):
        events = []

        def track_graph():
            events.append("lock_graph")
            return orig_graph()

        def track_sfu(self, *args, **kwargs):
            if self.model is m.ITProcess:
                events.append("itprocess_select_for_update")
            return orig_sfu(self, *args, **kwargs)

        with (
            patch.object(ps, "lock_graph", side_effect=track_graph),
            patch.object(QuerySet, "select_for_update", track_sfu),
        ):
            response = callback()
        assert "lock_graph" in events and "itprocess_select_for_update" in events
        assert events.index("lock_graph") < events.index("itprocess_select_for_update")
        return response

    api_resp = run_and_capture(
        lambda: client.patch(
            f"/api/v1/portfolio/processes/{process.pk}/",
            {"name": "Updated via API"},
            content_type="application/json",
        )
    )
    assert api_resp.status_code == 200, api_resp.content

    process.refresh_from_db()
    html_resp = run_and_capture(
        lambda: client.post(
            reverse("management:process-edit", args=[process.pk]),
            {
                "code": process.code,
                "name": "Updated via HTML",
                "description": process.description,
                "purpose": process.purpose,
                "category": str(process.category_id),
                "unit": str(unit.pk),
                "owner": str(owner.pk),
                "criticality": process.criticality,
                "inputs": process.inputs,
                "outputs": process.outputs,
                "next_review": process.next_review.isoformat(),
                "visibility": process.visibility,
            },
        )
    )
    assert html_resp.status_code == 302


@pytest.mark.parametrize("via_api", [True, False], ids=["api", "html"])
def test_process_edit_preserves_adoption_committed_before_the_graph_lock(
    actors, process, client, user_factory, monkeypatch, via_api
):
    from work import project_services

    process.lifecycle = m.Lifecycle.PLANNED
    process.save(update_fields=["lifecycle"])
    cycle, delivery = implement(actors, process, simple())
    client.force_login(process_editor(user_factory, process.unit))
    original_lock = project_services.lock_graph
    adopted = False

    def adopt_before_lock():
        nonlocal adopted
        if not adopted:
            adopted = True
            go_live(actors, cycle, delivery)
            assert m.ITProcess.objects.get(pk=process.pk).lifecycle == m.Lifecycle.ACTIVE
        original_lock()

    monkeypatch.setattr(project_services, "lock_graph", adopt_before_lock)
    if via_api:
        response = client.patch(
            f"/api/v1/portfolio/processes/{process.pk}/",
            {"name": "Renamed process"},
            content_type="application/json",
        )
        assert response.status_code == 200
    else:
        response = client.post(
            reverse("management:process-edit", args=[process.pk]),
            {
                "code": process.code,
                "name": "Renamed process",
                "description": process.description,
                "purpose": process.purpose,
                "category": str(process.category_id),
                "criticality": process.criticality,
                "inputs": process.inputs,
                "outputs": process.outputs,
                "next_review": process.next_review.isoformat(),
                "visibility": process.visibility,
            },
        )
        assert response.status_code == 302

    process.refresh_from_db()
    assert adopted and process.name == "Renamed process"
    assert process.lifecycle == m.Lifecycle.ACTIVE
    assert not bpms_engine.start_blocker(process, is_test=False)


def test_bpm_api_referral_and_cycle_actions_return_403_before_400_for_unauthorized_callers(
    actors, process, unit, client, user_factory
):
    owner, reviewer = actors
    cycle = start(owner, process)
    as_is = cycle.revisions.get(purpose="AS_IS")
    delivery = bpm.refer(owner, cycle, kind="task", reason="Need task", assignee=reviewer)

    viewer = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(viewer)

    # Empty/invalid payloads must still return 403 (never 400) to unauthorized callers.
    assert (
        client.post(
            f"/api/v1/portfolio/process-cycles/{cycle.pk}/refer/", {}, content_type="application/json"
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-cycles/{cycle.pk}/cancel/", {}, content_type="application/json"
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/portfolio/process-cycles/{cycle.pk}/",
            {"due_date": "not-a-date"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-models/{as_is.pk}/submit/",
            {"version": "bad"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-referrals/{delivery.pk}/waive/", {}, content_type="application/json"
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-referrals/{delivery.pk}/fulfil/",
            {"target": "not-a-uuid"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-referrals/{delivery.pk}/decline/",
            {},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Even the cycle owner (not the assigned destination manager) gets 403 before 400 on fulfil/decline.
    client.force_login(owner)
    assert (
        client.post(
            f"/api/v1/portfolio/process-referrals/{delivery.pk}/fulfil/",
            {"target": "not-a-uuid"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/process-referrals/{delivery.pk}/decline/",
            {},
            content_type="application/json",
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# P0 — Owner transfer, RETIRING/RETIRED adoption block, SoD on verify
# ---------------------------------------------------------------------------


def test_adoption_and_publication_follow_current_owner_and_block_retiring_process(
    actors, process, unit, user_factory
):
    old_owner, reviewer = actors
    new_owner = user_factory(role=None)
    full_role = AccessRole.objects.get(code="BPM_TEST")
    RoleAssignment.objects.create(user=new_owner, role=full_role, unit=unit)

    cycle, delivery = designed(actors, process)
    _finish_task(old_owner, delivery.task)

    # Transfer live process ownership to new_owner.
    m.ITProcess.objects.filter(pk=process.pk).update(owner=new_owner)
    cycle.refresh_from_db()

    assert not bpm.may_adopt(old_owner, cycle)
    assert bpm.may_adopt(new_owner, cycle)
    with pytest.raises(PermissionDenied, match="process owner"):
        bpm.transition(old_owner, cycle, "adopt", evidence="Stale owner", version=cycle.version)

    # Retiring process cannot adopt a new version even by the current owner.
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.RETIRING)
    cycle.refresh_from_db()
    assert not bpm.may_adopt(new_owner, cycle)
    with pytest.raises(ValidationError, match="being retired"):
        bpm.transition(new_owner, cycle, "adopt", evidence="While retiring", version=cycle.version)

    # Restore ACTIVE and verify new_owner can adopt, and SoD blocks both process.owner and creator on verify.
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.ACTIVE)
    cycle.refresh_from_db()
    cycle = bpm.transition(new_owner, cycle, "adopt", evidence="Adopted by new owner", version=cycle.version)
    assert cycle.state == "MEASURE"
    assert not bpm.may_verify(old_owner, cycle)
    assert not bpm.may_verify(new_owner, cycle)
    assert bpm.may_verify(reviewer, cycle)
    with pytest.raises(ValidationError, match="independent reviewer"):
        bpm.transition(new_owner, cycle, "verify", evidence="Self verify", version=cycle.version)


def test_publish_blocks_retiring_process_and_enforces_non_light_analysis(actors, process):
    owner, _reviewer = actors
    revision = bpm.steps_draft(owner, process)
    m.ITProcess.objects.filter(pk=process.pk).update(lifecycle=m.Lifecycle.RETIRING)
    revision.refresh_from_db()
    reasons = bpm.publish_eligibility(owner, revision)
    assert any("being retired" in reason for reason in reasons)
    with pytest.raises(ValidationError, match="being retired"):
        bpm.publish(owner, revision, version=revision.version)

    # Non-light cycle in DESIGN without analysis/baseline_evidence cannot be published via steps shortcut.
    other = another(process, "NLG")
    m.ITProcess.objects.filter(pk=other.pk).update(lifecycle=m.Lifecycle.PLANNED)
    other.refresh_from_db()
    cycle = bpm.start(
        owner,
        other,
        title="Full cycle",
        problem="Need analysis",
        expected_outcome="Better flow",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    to_be = cycle.revisions.get(purpose="TO_BE")
    to_be = bpm.save_steps(
        owner,
        to_be,
        steps=[{"code": "", "name": "Step A", "performer": "owner", "predecessors": []}],
        responsibilities=[],
        version=to_be.version,
        convert=True,
    )
    bpm.refer(owner, cycle, kind="task", reason="Deliver", create=True)
    to_be.refresh_from_db()
    reasons = bpm.publish_eligibility(owner, to_be)
    assert any("analysis and baseline evidence" in reason for reason in reasons)


# ---------------------------------------------------------------------------
# P0 — BPMN XML parser hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_xml",
    [
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"><process id="P"><userTask id="  " name="Blank"/></process></definitions>',
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"><process id="P"><Script>alert(1)</Script></process></definitions>',
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"><process id="P"><IMPORT location="x"/></process></definitions>',
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"><process id="P"><userTask id="UT-1"/><sequenceFlow id="SF-1" sourceRef="UT-1"/></process></definitions>',
    ],
)
def test_parse_xml_rejects_blank_ids_mixed_case_forbidden_tags_and_missing_flow_endpoints(bad_xml):
    with pytest.raises(ValidationError):
        bpm.parse_xml(bad_xml)


# ---------------------------------------------------------------------------
# P0 — bpm.start permissions, previous visibility, atomic API fields, deactivated AS_IS author
# ---------------------------------------------------------------------------


def test_create_only_user_can_start_cycle_and_cannot_link_invisible_previous_cycle(
    actors, process, unit, user_factory
):
    owner, _reviewer = actors
    create_only_role = _role_with("BPM_CREATE_ONLY", "portfolio.processes.read", "portfolio.processes.create")
    starter = user_factory(role=create_only_role, unit=unit)

    cycle = bpm.start(
        starter,
        process,
        title="Started by creator",
        problem="Backlog",
        expected_outcome="Faster response",
        due_date=timezone.localdate() + timedelta(days=20),
        analysis="Initial analysis",
        baseline_evidence="Initial baseline",
    )
    assert cycle.analysis == "Initial analysis"
    assert cycle.baseline_evidence == "Initial baseline"
    assert cycle.revisions.filter(purpose="AS_IS").exists()

    # Previous cycle of the same process with an unauthorized cross-unit participant is rejected.
    other_unit = OrganizationUnit.objects.create(code="PREV-EXT", name="Other Unit")
    other_proc = _make_process(other_unit, owner, code="PREV-P")
    RoleAssignment.objects.create(user=owner, role=AccessRole.objects.get(code="BPM_TEST"), unit=other_unit)
    second_proc = another(process, "SEC")
    hidden_prev = start(owner, second_proc)
    hidden_prev = bpm.update_analysis(
        owner, hidden_prev, version=hidden_prev.version, values={"participants": [other_proc]}
    )
    bpm.transition(owner, hidden_prev, "cancel", evidence="Closed", version=hidden_prev.version)
    with pytest.raises(PermissionDenied):
        bpm.start(
            starter,
            second_proc,
            title="Bad follow-up",
            problem="Trying hidden cross-unit previous",
            expected_outcome="Blocked",
            due_date=timezone.localdate() + timedelta(days=20),
            previous=hidden_prev,
        )


def test_as_is_approval_succeeds_after_as_is_author_is_deactivated(actors, process, unit, user_factory):
    _owner, reviewer = actors
    drafter = user_factory(role=None)
    RoleAssignment.objects.create(user=drafter, role=AccessRole.objects.get(code="BPM_TEST"), unit=unit)

    cycle = start(drafter, process)
    as_is = cycle.revisions.get(purpose="AS_IS")
    as_is = bpm.model_decision(drafter, as_is, "submit", "", as_is.version)

    # Deactivate the AS_IS author (not the process owner, so no open owner task blocks deactivation).
    drafter.is_active = False
    drafter.save(update_fields=["is_active"])

    approved = bpm.model_decision(reviewer, as_is, "approve", "Approved", as_is.version)
    cycle.refresh_from_db()
    assert approved.state == "APPROVED"
    assert cycle.state == "DESIGN"
    assert cycle.revisions.filter(purpose="TO_BE", state="DRAFT").exists()


# ---------------------------------------------------------------------------
# P1 — Destination creation, terminal/unmanaged program skip, origin_measurement lock
# ---------------------------------------------------------------------------


def test_change_manager_creates_destination_even_when_cycle_has_inaccessible_linked_project(
    actors, process, unit, user_factory
):
    owner, reviewer = actors
    cycle = start(owner, process)
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()

    today = timezone.localdate()
    project = work.create_project(
        actor=owner,
        code="PRJ-LINKED",
        title="Linked Project",
        description="Desc",
        unit=unit,
        manager=owner,
        planned_start=today,
        planned_end=today + timedelta(days=60),
    )
    bpm.refer(owner, cycle, kind="project", reason="Link project", target=project)

    change_only_role = _role_with(
        "CHG_DEST_ONLY",
        CapabilityCode.CHANGES_MANAGE,
        "portfolio.processes.read",
    )
    change_mgr = user_factory(role=change_only_role, unit=unit)
    delivery = bpm.refer(owner, cycle, kind="change", reason="Need change record", assignee=change_mgr)

    change_type = m.ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    fulfilled = bpm.fulfil_referral(
        change_mgr,
        delivery,
        values={
            "change_type": change_type,
            "planned_start": timezone.now() + timedelta(days=1),
            "planned_end": timezone.now() + timedelta(days=1, hours=2),
            "likelihood": 2,
        },
    )
    assert fulfilled.change_id is not None


def test_associate_skips_terminal_and_unmanaged_programs(actors, process, unit):
    owner, reviewer = actors
    cycle = start(owner, process)
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()

    today = timezone.localdate()
    closed_program = Program.objects.create(
        code="PRG-CLOSED",
        title="Closed Program",
        description="Done",
        unit=unit,
        manager=owner,
        created_by=owner,
        planned_start=today - timedelta(days=30),
        planned_end=today - timedelta(days=1),
        status=ProjectStatus.COMPLETED,
    )
    bpm.refer(owner, cycle, kind="program", reason="Historical program", target=closed_program)

    delivery = bpm.refer(owner, cycle, kind="project", reason="Create project", create=True)
    assert delivery.project_id is not None
    assert not closed_program.memberships.filter(project_id=delivery.project_id).exists()


def test_origin_measurement_locks_cycle_indicator_in_model_and_service(actors, process, unit):
    owner, reviewer = actors
    ind_a = _make_indicator(process, unit, owner, "IND-A")
    ind_b = _make_indicator(process, unit, owner, "IND-B")
    plan_execution(indicator=ind_a)
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=ind_a,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate() - timedelta(days=1),
        actual_value=Decimal("4"),
        measured_by=owner,
        approved_by=reviewer,
        state="APPROVED",
        legacy_unplanned=True,
    )
    cycle = bpm.start(
        owner,
        process,
        title="From measurement",
        problem="Below target",
        expected_outcome="Reach target",
        due_date=timezone.localdate() + timedelta(days=30),
        indicator=ind_a,
        origin_measurement=measurement,
    )

    with pytest.raises(ValidationError, match="origin indicator"):
        bpm.update_analysis(owner, cycle, version=cycle.version, values={"indicator": ind_b})

    with pytest.raises(ValidationError, match="origin indicator"):
        bpm.update_analysis(owner, cycle, version=cycle.version, values={"indicator": None})

    cycle.indicator = ind_b
    with pytest.raises(ValidationError):
        cycle.full_clean()

    # Older versions could save a different indicator. Keep that choice and its evidence on edits.
    m.ProcessCycle.objects.filter(pk=cycle.pk).update(indicator=ind_b)
    cycle.refresh_from_db()
    cycle = bpm.update_analysis(
        owner, cycle, version=cycle.version, values={"indicator": ind_b, "analysis": "Updated analysis"}
    )
    cycle = bpm.transition(owner, cycle, "cancel", evidence="Stopped", version=cycle.version)
    cycle.refresh_from_db()
    assert cycle.state == m.ProcessCycle.State.CANCELLED
    assert (cycle.indicator_id, cycle.origin_measurement_id) == (ind_b.pk, measurement.pk)


# ---------------------------------------------------------------------------
# P1 — bpm_views & bpm_api hardening
# ---------------------------------------------------------------------------


def test_bpm_views_and_api_hardening(actors, process, unit, client, user_factory):
    owner, _reviewer = actors
    cycle = start(owner, process)
    as_is = cycle.revisions.get(purpose="AS_IS")

    # Non-creator gets 403 on launch.
    update_only_role = _role_with("BPM_NO_CREATE", "portfolio.processes.read", "portfolio.processes.update")
    no_create_user = user_factory(role=update_only_role, unit=unit)
    client.force_login(no_create_user)
    assert client.get(reverse("management:bpm-launch")).status_code == 403

    # Invalid UUID on model unlink returns 404 (not 500); boolean version in model_data returns 400.
    client.force_login(owner)
    assert (
        client.post(
            reverse("management:bpm-model", args=[as_is.pk]),
            {"operation": "unlink", "reference": "not-a-uuid", "version": as_is.version},
        ).status_code
        == 404
    )
    bool_resp = client.post(
        reverse("management:bpm-model-data", args=[as_is.pk]),
        {"xml": as_is.xml, "version": True},
        content_type="application/json",
    )
    assert bool_resp.status_code == 400

    # Workspace rejects POST with 405.
    assert client.post(reverse("management:bpm-workspace", args=[process.pk])).status_code == 405

    # API refer rejects contradictory create + target / assignee.
    task = work.create_task(actor=owner, title="Existing task", unit=unit, assignee=owner)
    refer_url = f"/api/v1/portfolio/process-cycles/{cycle.pk}/refer/"
    for bad in (
        {"kind": "task", "reason": "Both", "create": True, "target": str(task.pk)},
        {"kind": "task", "reason": "Both", "create": True, "assignee": owner.pk},
        {"kind": "task", "reason": "Both", "target": str(task.pk), "assignee": owner.pk},
    ):
        resp = client.post(refer_url, bad, content_type="application/json")
        assert resp.status_code == 400, bad

    # API waive with malformed UUID returns 404 (not 500).
    assert (
        client.post(
            "/api/v1/portfolio/process-referrals/not-a-uuid/waive/",
            {"reason": "No longer needed"},
            content_type="application/json",
        ).status_code
        == 404
    )

    # API fulfil rejects target + non-empty values.
    delivery = bpm.refer(owner, cycle, kind="task", reason="Need task", assignee=owner)
    fulfil_resp = client.post(
        f"/api/v1/portfolio/process-referrals/{delivery.pk}/fulfil/",
        {"target": str(task.pk), "values": {"title": "Contradictory"}},
        content_type="application/json",
    )
    assert fulfil_resp.status_code == 400


# ---------------------------------------------------------------------------
# P1 — process_steps HTML & API hardening + dynamic responsibility contract
# ---------------------------------------------------------------------------


def test_steps_api_403_before_400_and_html_dynamic_responsibility_in_one_save(
    actors, process, unit, client, user_factory
):
    owner, _reviewer = actors
    viewer = user_factory(role=Role.VIEWER, unit=unit)

    # API POST /steps/ returns 403 for viewer even with invalid body or on a PROCESS_GROUP.
    client.force_login(viewer)
    assert (
        client.post(
            f"/api/v1/portfolio/processes/{process.pk}/steps/",
            {"steps": []},
            content_type="application/json",
        ).status_code
        == 403
    )
    group = _make_process(
        unit,
        owner,
        code="GRP-403",
        classification_level=m.ITProcess.ClassificationLevel.PROCESS_GROUP,
    )
    assert (
        client.post(
            f"/api/v1/portfolio/processes/{group.pk}/steps/",
            {"steps": []},
            content_type="application/json",
        ).status_code
        == 403
    )

    # HTML steps view rejects invalid operation with 400 and allows dynamic responsibility + step in one save.
    draft = bpm.steps_draft(owner, process)
    client.force_login(owner)
    url = reverse("management:process-steps", args=[process.pk])
    assert client.post(url, {"operation": "bogus"}).status_code == 400

    # Duration=0 and margin>3650 are refused.
    bad_post = {
        "operation": "save",
        "version": draft.version,
        "process-margin": "5000",
        "responsibilities-TOTAL_FORMS": "1",
        "responsibilities-INITIAL_FORMS": "0",
        "responsibilities-MIN_NUM_FORMS": "0",
        "responsibilities-MAX_NUM_FORMS": "1000",
        "steps-TOTAL_FORMS": "1",
        "steps-INITIAL_FORMS": "0",
        "steps-MIN_NUM_FORMS": "0",
        "steps-MAX_NUM_FORMS": "1000",
        "steps-0-name": "Zero duration",
        "steps-0-performer": "owner",
        "steps-0-duration": "0",
    }
    resp = client.post(url, bad_post)
    assert resp.status_code == 200
    assert resp.context["formset"].forms[0].errors.get("duration")
    assert resp.context["margin_form"].errors.get("margin")

    # Adding a brand-new responsibility and assigning a step to it succeeds in one save (ui-author contract).
    one_save = {
        "operation": "save",
        "version": draft.version,
        "process-margin": "2",
        "responsibilities-TOTAL_FORMS": "1",
        "responsibilities-INITIAL_FORMS": "0",
        "responsibilities-MIN_NUM_FORMS": "0",
        "responsibilities-MAX_NUM_FORMS": "1000",
        "responsibilities-0-key": "legal_reviewer",
        "responsibilities-0-name": "Legal reviewer",
        "responsibilities-0-default": "",
        "steps-TOTAL_FORMS": "1",
        "steps-INITIAL_FORMS": "0",
        "steps-MIN_NUM_FORMS": "0",
        "steps-MAX_NUM_FORMS": "1000",
        "steps-0-name": "Check contract",
        "steps-0-performer": "binding:legal_reviewer",
        "steps-0-duration": "2",
        "steps-0-predecessors": "-",
    }
    ok_resp = client.post(url, one_save)
    assert ok_resp.status_code == 302
    draft.refresh_from_db()
    payload = steps_payload(owner, process)
    assert payload["responsibilities"] == [
        {"key": "legal_reviewer", "name": "Legal reviewer", "default": None}
    ]
    assert payload["steps"][0]["performer"] == "binding:legal_reviewer"

    # API rejects duplicate explicit step codes, deleted separate_from targets, and duplicate responsibility keys.
    saved_code = payload["steps"][0]["code"]
    steps_api = f"/api/v1/portfolio/processes/{process.pk}/steps/"
    dup_code = client.post(
        steps_api,
        {
            "steps": [
                {"code": saved_code, "name": "One", "performer": "owner", "predecessors": []},
                {"code": saved_code, "name": "Two", "performer": "owner", "predecessors": []},
            ]
        },
        content_type="application/json",
    )
    assert dup_code.status_code == 400

    dup_resp = client.post(
        steps_api,
        {
            "steps": [{"code": saved_code, "name": "One", "performer": "owner", "predecessors": []}],
            "responsibilities": [
                {"key": "approver", "name": "Approver A"},
                {"key": "approver", "name": "Approver B"},
            ],
        },
        content_type="application/json",
    )
    assert dup_resp.status_code == 400

    bad_sep = client.post(
        steps_api,
        {
            "steps": [
                {
                    "code": saved_code,
                    "name": "One",
                    "performer": "owner",
                    "predecessors": [],
                    "separate_from": [saved_code],
                }
            ],
        },
        content_type="application/json",
    )
    assert bad_sep.status_code == 400

    removed = one_save | {
        "version": draft.version,
        "responsibilities-INITIAL_FORMS": "1",
        "responsibilities-0-name": "",
        "responsibilities-0-DELETE": "on",
        "steps-INITIAL_FORMS": "1",
        "steps-0-code": saved_code,
        "steps-0-performer": "owner",
    }
    assert client.post(url, removed).status_code == 302
    assert steps_payload(owner, process)["responsibilities"] == []


def test_bpm_api_create_cycle_persists_analysis_and_baseline_evidence(actors, process, client):
    owner, _reviewer = actors
    client.force_login(owner)
    resp = client.post(
        "/api/v1/portfolio/process-cycles/",
        {
            "process": str(process.pk),
            "title": "API atomic start",
            "problem": "Manual work",
            "expected_outcome": "Automated",
            "due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            "analysis": "Root cause analysis",
            "baseline_evidence": "Current cycle time 5d",
        },
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert body["analysis"] == "Root cause analysis"
    assert body["baseline_evidence"] == "Current cycle time 5d"


# ---------------------------------------------------------------------------
# P1 — Process reference diagrams via DRF token auth & process_reference.adopt hardening
# ---------------------------------------------------------------------------


def test_reference_diagrams_work_with_drf_force_authenticate_and_reject_bad_uuid(actors, unit):
    owner, _reviewer = actors
    adopted, _created = process_reference.adopt(
        owner,
        "measurement-approval",
        unit=unit,
        owner=owner,
        next_review=timezone.localdate() + timedelta(days=180),
    )

    api = APIClient()
    api.force_authenticate(user=owner)

    ref_resp = api.get("/api/v1/portfolio/processes/reference/measurement-approval/diagram/")
    assert ref_resp.status_code == 200
    assert ref_resp["Content-Type"].startswith("application/xml")

    snap_resp = api.get(f"/api/v1/portfolio/processes/{adopted.pk}/reference/diagram/")
    assert snap_resp.status_code == 200
    assert snap_resp["Content-Type"].startswith("application/xml")

    bad_uuid_resp = api.get("/api/v1/portfolio/processes/not-a-uuid/reference/diagram/")
    assert bad_uuid_resp.status_code == 404


def test_process_reference_adopt_and_module_disabled_guard(actors, unit, user_factory):
    owner, _reviewer = actors
    inactive_owner = user_factory(role=Role.VIEWER, unit=unit)
    inactive_owner.is_active = False
    inactive_owner.save(update_fields=["is_active"])
    inactive_unit = OrganizationUnit.objects.create(code="OFF-U", name="Inactive Unit", active=False)
    RoleAssignment.objects.create(
        user=owner, role=AccessRole.objects.get(code="BPM_TEST"), unit=inactive_unit
    )

    with pytest.raises(ValidationError):
        process_reference.adopt(
            owner, "nonexistent-key", unit=unit, owner=owner, next_review=timezone.localdate()
        )
    with pytest.raises(ValidationError):
        process_reference.adopt(
            owner,
            "measurement-approval",
            unit=unit,
            owner=inactive_owner,
            next_review=timezone.localdate(),
        )
    with pytest.raises(ValidationError):
        process_reference.adopt(
            owner,
            "measurement-approval",
            unit=inactive_unit,
            owner=owner,
            next_review=timezone.localdate(),
        )
    with pytest.raises(PermissionDenied):
        process_reference.adopt(
            inactive_owner,
            "measurement-approval",
            unit=unit,
            owner=owner,
            next_review=timezone.localdate(),
        )

    # When the processes module is disabled, detail_context returns empty linked_processes.
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    req = RequestFactory().get("/")
    req.user = owner
    ctx = detail_context(req, "measurement-approval")
    assert list(ctx["linked_processes"]) == []


# ---------------------------------------------------------------------------
# P1 — ITProcess model, lifecycle, catalog API/form hardening
# ---------------------------------------------------------------------------


def test_it_process_model_clean_and_retirement_blockers_and_lifecycle_403_before_400(
    actors, process, unit, client, user_factory
):
    owner, _reviewer = actors
    inactive = user_factory(role=Role.VIEWER, unit=unit)
    inactive.is_active = False
    inactive.save(update_fields=["is_active"])

    # Owner required & active; flow_type must be registered; default requires flow_type.
    candidate = m.ITProcess(
        code="BAD-1",
        name="Bad",
        description="Desc",
        purpose="Purpose",
        inputs="In",
        outputs="Out",
        unit=unit,
        category=process.category,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    with pytest.raises(ValidationError) as exc:
        candidate.clean()
    assert "owner" in exc.value.message_dict

    candidate.owner = inactive
    with pytest.raises(ValidationError) as exc:
        candidate.clean()
    assert "owner" in exc.value.message_dict

    candidate.owner = owner
    candidate.flow_type = "does-not-exist"
    with pytest.raises(ValidationError) as exc:
        candidate.clean()
    assert "flow_type" in exc.value.message_dict

    candidate.flow_type = ""
    candidate.default_for_flow_type = True
    with pytest.raises(ValidationError) as exc:
        candidate.clean()
    assert "default_for_flow_type" in exc.value.message_dict

    # Changing unit is blocked when improvement cycles exist in the original unit.
    other_unit = OrganizationUnit.objects.create(code="MV-U", name="Move Unit")
    start(owner, process)
    process.unit = other_unit
    with pytest.raises(ValidationError) as exc:
        process.clean()
    assert "unit" in exc.value.message_dict
    process.refresh_from_db()

    # default_for_flow_type blocks retirement.
    default_proc = _make_process(
        unit, owner, code="DEF-RET", flow_type="procurement", default_for_flow_type=True
    )
    assert any("default process" in b for b in retirement_blockers(default_proc))

    # catalog_lifecycle returns 403 before 400 when viewer sends invalid change UUID.
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(viewer)
    resp = client.post(
        reverse("management:process-lifecycle", args=[process.pk]),
        {"target": m.Lifecycle.RETIRING, "reason": "Test", "change": "not-a-uuid"},
    )
    assert resp.status_code == 403


def test_it_process_api_rejects_retired_parent_and_services_and_clears_default(actors, process, unit, client):
    owner, _reviewer = actors
    client.force_login(owner)

    retired_parent = _make_process(unit, owner, code="RET-PAR", lifecycle=m.Lifecycle.RETIRED)
    retired_service = m.Service.objects.create(
        name="Retired Service",
        service_type=m.ServiceType.BUSINESS,
        description="Old",
        unit=unit,
        owner=owner,
        lifecycle=m.Lifecycle.RETIRED,
    )
    api_url = f"/api/v1/portfolio/processes/{process.pk}/"

    assert (
        client.patch(api_url, {"parent": str(retired_parent.pk)}, content_type="application/json").status_code
        == 400
    )
    assert (
        client.patch(
            api_url, {"services": [str(retired_service.pk)]}, content_type="application/json"
        ).status_code
        == 400
    )
    assert (
        client.patch(
            api_url, {"managed_services": [str(retired_service.pk)]}, content_type="application/json"
        ).status_code
        == 400
    )

    # Unauthorized retired service returns 403 (not 400, avoiding existence/lifecycle leak).
    ext_unit = OrganizationUnit.objects.create(code="EXT-SVC", name="Ext Unit")
    ext_retired_service = m.Service.objects.create(
        name="Ext Retired",
        service_type=m.ServiceType.BUSINESS,
        description="Old",
        unit=ext_unit,
        owner=owner,
        lifecycle=m.Lifecycle.RETIRED,
    )
    assert (
        client.patch(
            api_url, {"services": [str(ext_retired_service.pk)]}, content_type="application/json"
        ).status_code
        == 403
    )

    # ITProcessForm preserves an already-linked retired service on bound POST.
    other_proc = _make_process(unit, owner, code="KEEP-SVC")
    set_process_services(other_proc, [retired_service])
    form = ITProcessForm(
        {
            "code": other_proc.code,
            "name": other_proc.name,
            "description": other_proc.description,
            "purpose": other_proc.purpose,
            "category": str(other_proc.category_id),
            "unit": str(unit.pk),
            "owner": str(owner.pk),
            "criticality": other_proc.criticality,
            "inputs": other_proc.inputs,
            "outputs": other_proc.outputs,
            "next_review": other_proc.next_review.isoformat(),
            "services": [str(retired_service.pk)],
            "visibility": other_proc.visibility,
        },
        instance=other_proc,
        services_queryset=m.Service.objects.filter(unit=unit),
        processes_queryset=m.ITProcess.objects.filter(unit=unit),
        user=owner,
    )
    hide_retired_choices(form, ("services", "managed_services", "parent"))
    assert form.is_valid(), form.errors


# ---------------------------------------------------------------------------
# P1 — Project processes API 403-before-400, uppercase UUID, malformed source_object_id, inactive members
# ---------------------------------------------------------------------------


def test_project_process_api_403_before_400_and_list_resilience(client, world):
    w = world
    instance = begin(w, variables={"amount": 2})

    # Member (not project manager, not process operator) gets 403 before 400 on cancel & responsibilities.
    client.force_login(w.member)
    upper_id = str(instance.pk).upper()
    assert (
        client.post(
            f"/api/v1/portfolio/projects/{w.project.pk}/processes/{upper_id}/cancel/",
            {"reason": ""},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/projects/{w.project.pk}/processes/{upper_id}/responsibilities/",
            {},
            content_type="application/json",
        ).status_code
        == 403
    )

    # Non-UUID source_object_id on a project task does not crash project_process_list; POST returns 405.
    Task.objects.create(
        title="Legacy task",
        unit=w.unit,
        project=w.project,
        assignee=w.manager,
        source_type=bpms_engine.SOURCE,
        source_object_id="not-a-uuid",
        status=TaskStatus.TODO,
        structure_type=TaskStructure.ACTIVITY,
    )
    client.force_login(w.manager)
    list_url = reverse("management:project-processes", args=[w.project.pk])
    assert client.get(list_url).status_code == 200
    assert client.post(list_url).status_code == 405

    # Inactive members are excluded from team_choices (bypass open-task deactivation signal cleanly via update).
    type(w.member).objects.filter(pk=w.member.pk).update(is_active=False)
    choices = dict(team_choices(w.project))
    assert f"user:{w.member.pk}" not in choices
    assert f"user:{w.manager.pk}" in choices

    # project_process_start renders guidance cleanly instead of crashing if person_starts returns [].
    with patch.object(bpms_engine, "person_starts", return_value=[]):
        start_resp = client.get(
            reverse("management:project-process-start", args=[w.project.pk]) + f"?process={w.process.pk}"
        )
    assert start_resp.status_code == 200
    assert start_resp.context["guidance_only"] is True


# ---------------------------------------------------------------------------
# P2 — Cross-slice contracts: analysis_notice_state & EDITOR_TEXTS
# ---------------------------------------------------------------------------


def test_analysis_notice_state_covers_process_cycle_execution_instance_and_editor_texts_has_position(
    actors, process
):
    owner, _reviewer = actors
    other_unit = OrganizationUnit.objects.create(code="SC-OTHER", name="Other Scope Unit")
    req = RequestFactory().get("/manage/processes/")
    req.user = owner
    req.analysis_policy = "object"
    req.analysis_scope = UnitScope(
        unit_ids=frozenset({str(other_unit.pk)}),
        includes_institutional=False,
        mode="unit",
        content="local",
        unit_id=str(other_unit.pk),
    )

    cycle = start(owner, process)
    for key, obj in (
        ("process", process),
        ("cycle", cycle),
        ("execution", SimpleNamespace(unit_id=process.unit_id)),
        ("instance", SimpleNamespace(process=process)),
    ):
        state = analysis_notice_state({"request": req, key: obj})
        assert state["outside"] is True, key

    assert "Position" in EDITOR_TEXTS


def test_project_process_start_wires_expected_deployment_id(client, world):
    w = world
    live = bpms_engine.live_deployment(w.process)
    assert live is not None
    client.force_login(w.manager)
    start_url = reverse("management:project-process-start", args=[w.project.pk])

    # GET renders the live deployment UUID as a hidden input.
    get_resp = client.get(start_url)
    assert get_resp.status_code == 200
    assert f'name="deployment" value="{live.pk}"' in get_resp.content.decode()

    # POST with a stale deployment UUID warns and redirects without creating an instance.
    stale_resp = client.post(
        start_url + f"?process={w.process.pk}",
        {
            "business_key": "Stale run",
            "parent": w.delivery.pk,
            "resp_executor": f"user:{w.member.pk}",
            "resp_reviewer": pool(),
            "start_key": uuid4().hex,
            "deployment": str(uuid4()),
        },
    )
    assert stale_resp.status_code == 302
    assert stale_resp.url.startswith(f"{start_url}?process={w.process.pk}")
    assert not w.project.process_instances.exists()
    msgs = [str(item) for item in get_messages(stale_resp.wsgi_request)]
    assert any("deployment changed" in msg.lower() for msg in msgs)

    # POST with the current deployment UUID starts the process normally.
    ok_resp = client.post(
        start_url,
        {
            "business_key": "Current run",
            "parent": w.delivery.pk,
            "resp_executor": f"user:{w.member.pk}",
            "resp_reviewer": pool(),
            "start_key": uuid4().hex,
            "deployment": str(live.pk),
        },
    )
    assert ok_resp.status_code == 302
    assert ok_resp.url.startswith(reverse("management:project-processes", args=[w.project.pk]))
    assert w.project.process_instances.filter(business_key="Current run").exists()


def test_it_process_api_owner_locked_returns_403_before_open_cycle_400_and_allows_move_after_close(
    client, world, user_factory
):
    w = world
    other_unit = OrganizationUnit.objects.create(code="MV-CLOSED", name="Move After Close Unit")
    full_role = AccessRole.objects.get(code="BPM_TEST")
    RoleAssignment.objects.create(user=w.owner, role=full_role, unit=other_unit)

    editor_role = _role_with(
        "PROC_UPD_ONLY",
        "portfolio.processes.read",
        "portfolio.processes.update",
    )
    editor = user_factory(role=None)
    RoleAssignment.objects.create(user=editor, role=editor_role, unit=w.unit)
    RoleAssignment.objects.create(user=editor, role=editor_role, unit=other_unit)

    # Close the initial adoption cycle, then open a new pre-adoption cycle on the deployed process.
    initial_cycle = w.process.bpm_cycles.get()
    bpm.transition(
        w.operator,
        initial_cycle,
        "verify",
        outcome="EFFECTIVE",
        evidence="Confirmed",
        version=initial_cycle.version,
    )
    open_cycle = start(w.owner, w.process)
    api_url = f"/api/v1/portfolio/processes/{w.process.pk}/"

    # Non-operator gets 403 (OWNER_LOCKED) BEFORE 400 (open cycle clean() error).
    client.force_login(editor)
    unauth_resp = client.patch(api_url, {"unit": str(other_unit.pk)}, content_type="application/json")
    assert unauth_resp.status_code == 403

    # Authorized operator gets 400 while the pre-adoption cycle is open.
    client.force_login(w.owner)
    blocked_resp = client.patch(api_url, {"unit": str(other_unit.pk)}, content_type="application/json")
    assert blocked_resp.status_code == 400

    # Once the open cycle cancels/closes, historical cycles do not block the operator moving the unit.
    bpm.transition(w.owner, open_cycle, "cancel", evidence="Cancelled", version=open_cycle.version)
    moved_resp = client.patch(api_url, {"unit": str(other_unit.pk)}, content_type="application/json")
    assert moved_resp.status_code == 200, moved_resp.content
    w.process.refresh_from_db()
    assert w.process.unit_id == other_unit.pk
