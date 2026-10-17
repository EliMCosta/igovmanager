# ruff: noqa: F811
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.services.planning import create_plan_revision, submit_plan_revision
from tests.support.compliance_assessment_tests import assessment_setup as assessment_setup
from tests.support.compliance_assessment_tests import catalog_factory as catalog_factory
from tests.support.planning import (
    _approve_plan,
    _approved_foundation,
    _cycle,
    _decision,
    _revision,
    _strategic_content,
    _tactical_content,
    _tactical_plan,
)
from tests.support.project_workspace import project_setup as project_setup
from tests.support.work import grant_work_management
from work.execution import execution_summary, link_execution
from work.models import PlanningActionProjectLink, PlanningActionTaskLink, Task
from work.services import create_task, transition_task

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


@pytest.mark.parametrize("level", ["STRATEGIC", "TACTICAL", "OPERATIONAL"])
def test_approve_direct_alignment_without_artificial_objectives(unit, user_factory, level):
    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, suffix=level)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("STRATEGIC"))
    strategic.refresh_from_db()
    revision = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    action, _, _ = _tactical_content(revision, objective, need, manager)
    if level != "OPERATIONAL":
        operational = action.operational_objective
        tactical = operational.tactical_objective
        action.goal = None
        action.operational_objective = None
        if level == "STRATEGIC":
            action.objective = objective
        else:
            action.tactical_objective = tactical
        if level == "STRATEGIC":
            action.goal = strategic.planninggoals.get()
        else:
            old_goal = operational.goals.get()
            old_goal.indicator_commitments.clear()
            old_goal.operational_objective = None
            old_goal.tactical_objective = tactical
            old_goal.save()
            from tests.support.planning import _indicator

            old_indicator = operational.indicator_commitments.get()
            indicator = _indicator(old_indicator.indicator, "DIRECT-KPI", "TACTICAL")
            commitment = m.PlanningIndicatorCommitment.objects.create(
                plan_revision=revision,
                tactical_objective=tactical,
                indicator=indicator,
                baseline_value=old_indicator.baseline_value,
                target_value=old_indicator.target_value,
                target_date=old_indicator.target_date,
            )
            old_goal.indicator_commitments.add(commitment)
            action.goal = old_goal
        action.solution.goals.set([action.goal])
        action.save()
        operational.goals.all().delete()
        operational.indicator_commitments.all().delete()
        operational.delete()
        if level == "STRATEGIC":
            tactical.delete()
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("TACTICAL"))
    revision.refresh_from_db()
    assert revision.state == "APPROVED"
    assert action.strategic_objective == objective
    if level == "STRATEGIC":
        assert not m.PlanningTacticalObjective.objects.filter(plan_revision=revision).exists()
    copied = create_plan_revision(revision.plan, manager)
    copy = copied.planningactions.get(code=action.code)
    assert copy.strategic_objective == objective
    assert copy.predecessor_action_id == action.pk


@pytest.fixture
def linked_task(project_setup, unit):
    actor, project = project_setup
    action = PlanningActionProjectLink.objects.get(project=project).action
    planner = action.owner
    grant_work_management(planner)
    task = create_task(
        actor=actor,
        title="Standalone",
        assignee=actor,
        unit=unit,
        due_date=timezone.localdate() + timedelta(days=5),
    )
    link_execution(actor=planner, action=action, target=task, kind="tasks")
    return actor, planner, action, task, project


def test_start_direct_done_and_reopen_revalidate(linked_task):
    actor, planner, action, task, project = linked_task
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    for command in ("start", "done"):
        with pytest.raises(ValidationError, match="current plan|authorized plan action"):
            transition_task(actor=actor, task=task, action=command)
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="APPROVED")
    task = transition_task(actor=actor, task=task, action="start")
    assert task.planning_started_at
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    task = transition_task(actor=actor, task=task, action="done")
    task = transition_task(actor=actor, task=task, action="reopen", justification="New cycle")
    assert task.planning_started_at is None
    with pytest.raises(ValidationError, match="current plan|authorized plan action"):
        transition_task(actor=actor, task=task, action="done")


def test_activity_picker_offers_only_open_unlinked_execution_work(linked_task, unit, client):
    from work.execution import eligible_targets

    actor, planner, action, task, _project = linked_task

    def standalone(title):
        return create_task(actor=actor, title=title, assignee=actor, unit=unit)

    open_task, done, mirror = standalone("Open"), standalone("Done"), standalone("Mirror")
    Task.objects.filter(pk=done.pk).update(status="DONE")
    # A synced task that only mirrors a measurement's review runs under the indicator gate.
    Task.objects.filter(pk=mirror.pk).update(
        source_managed=True,
        source_type="governance.indicatormeasurement",
        source_snapshot={"model_label": "governance.indicatormeasurement"},
    )

    offered = set(eligible_targets(planner, action, "tasks", unlinked=True).values_list("pk", flat=True))
    assert open_task.pk in offered
    assert not offered & {task.pk, done.pk, mirror.pk}
    client.force_login(planner)
    page = client.get(reverse("management:planning-action-projects", args=[action.pk])).content.decode()
    assert 'id="id_tasks_target_search"' in page and 'aria-controls="id_tasks_target"' in page
    assert "data-searchable-origin" in page
    assert 'data-origin-key="MANUAL"' in page
    assert "Open · Manual" in page
    # A refused submission re-renders the same picker, origins included.
    page = client.post(
        reverse("management:planning-action-projects", args=[action.pk]),
        {"kind": "tasks", "target": "00000000-0000-0000-0000-000000000000"},
    ).content.decode()
    assert 'data-origin-key="MANUAL"' in page


def test_activity_origin_filter_names_every_origin(linked_task, unit, client):
    actor, planner, action, _task, _project = linked_task
    # A synced task without a module domain (a flow step) is grouped by its origin, not under "module:".
    # Assigned to the reader: a flow step is seen by its assignee or by readers of its run's record.
    step = create_task(actor=actor, title="Flow step", assignee=planner, unit=unit)
    Task.objects.filter(pk=step.pk).update(
        source_managed=True, source_type="work.flowrun", source_key="step-1", domain=""
    )
    client.force_login(planner)
    page = client.get(reverse("management:planning-action-projects", args=[action.pk])).content.decode()
    assert "Flow step" in page
    assert 'value="module:"' not in page
    assert '<option value=""></option>' not in page


def test_reuse_links_offer_only_tasks_the_picker_accepts(linked_task, unit, client):
    from tests.support.planning_helpers import plan_execution

    actor, planner, action, task, _project = linked_task
    done, mirror, kept = (
        create_task(actor=actor, title=title, assignee=actor, unit=unit)
        for title in ("Done", "Mirror", "Kept")
    )
    plan_execution(task=kept)
    previous = PlanningActionTaskLink.objects.get(task=kept).action
    for item in (task, done, mirror):
        PlanningActionTaskLink.objects.create(
            action=previous, task=item, kind="EXECUTION", created_by=planner
        )
    m.PlanningAction.objects.filter(pk=action.pk).update(predecessor_action=previous)
    Task.objects.filter(pk=done.pk).update(status="DONE")
    Task.objects.filter(pk=mirror.pk).update(
        source_managed=True,
        source_type="governance.indicatormeasurement",
        source_snapshot={"model_label": "governance.indicatormeasurement"},
    )
    client.force_login(planner)
    page = client.get(reverse("management:planning-action-projects", args=[action.pk])).content.decode()
    reuse = page.split("Execution from the previous action", 1)[1]
    # Already linked here, done, or a review mirror: the form would refuse them, so no button.
    assert f'value="{kept.pk}"' in reuse
    assert not any(f'value="{item.pk}"' in reuse for item in (task, done, mirror))


def test_linking_to_an_action_outside_its_window_warns_and_the_gate_names_the_window(
    linked_task, unit, client
):
    from datetime import timedelta

    from django.utils import timezone

    actor, planner, action, _task, project = linked_task
    ahead = timezone.localdate() + timedelta(days=30)
    m.PlanningAction.objects.filter(pk=action.pk).update(
        planned_start=ahead, planned_end=ahead + timedelta(days=30)
    )
    standalone = create_task(actor=actor, title="Ahead of time", assignee=actor, unit=unit)
    client.force_login(planner)
    url = reverse("management:planning-action-projects", args=[action.pk])
    response = client.get(url)
    assert response.context["execution_window_notice"]
    assert "You may prepare links now" in response.content.decode()
    response = client.post(url, {"kind": "tasks", "target": standalone.pk}, follow=True)
    assert PlanningActionTaskLink.objects.filter(action=action, task=standalone).exists()
    assert_warned_once(response)
    with pytest.raises(ValidationError, match="starts on|outside its planned"):
        transition_task(actor=actor, task=standalone, action="start")
    # A project linked ahead of time gets the same warning.
    PlanningActionProjectLink.objects.filter(action=action, project=project).delete()
    response = client.post(url, {"kind": "projects", "project": project.pk}, follow=True)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).exists()
    assert_warned_once(response)


def assert_warned_once(response):
    """The page a link returns to states the window once: no flash message repeats it (R4-PLAN-04)."""
    from django.utils.html import escape

    notice = str(response.context["execution_window_notice"])
    assert "starts on" in notice or "outside its planned" in notice
    assert response.content.decode().count(escape(notice)) == 1
    assert not any(notice in str(message) for message in response.context["messages"])


def test_relinking_a_drifted_task_refreshes_its_scope(linked_task, client):
    actor, planner, action, task, _project = linked_task
    Task.objects.filter(pk=task.pk).update(title="Standalone, renamed")
    task.refresh_from_db()
    with pytest.raises(ValidationError, match="work scope changed"):
        transition_task(actor=actor, task=task, action="start")
    client.force_login(planner)
    url = reverse("management:planning-action-projects", args=[action.pk])
    assert "Confirm link" in client.get(url).content.decode()
    assert client.post(url, {"kind": "tasks", "target": task.pk}).status_code == 302
    link = PlanningActionTaskLink.objects.get(action=action, task=task)
    assert link.scope_snapshot["title"] == "Standalone, renamed"
    assert "Confirm link" not in client.get(url).content.decode()
    assert transition_task(actor=actor, task=task, action="start").planning_started_at
    # A closed task's drifted link cannot be confirmed again: it keeps only "Unlink".
    Task.objects.filter(pk=task.pk).update(title="Renamed again", status="DONE")
    assert "Confirm link" not in client.get(url).content.decode()


def test_link_does_not_grant_access_or_allow_project_conversion(
    linked_task, user_factory, other_unit, client
):
    actor, planner, action, task, project = linked_task
    outsider = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    with pytest.raises((PermissionDenied, Http404)):
        link_execution(actor=outsider, action=action, target=task, kind="tasks")
    task.project = project
    with pytest.raises(ValidationError, match="planning|Planning|links"):
        task.full_clean()
    task.refresh_from_db()
    with pytest.raises(IntegrityError), transaction.atomic():
        PlanningActionTaskLink.objects.bulk_create(
            [PlanningActionTaskLink(action=action, task=task, created_by=planner)]
        )
    assert execution_summary(planner, action)["tasks"][0]["id"] == str(task.pk)
    client.force_login(planner)
    response = client.get(reverse("management:planning-action-projects", args=[action.pk]))
    assert response.status_code == 200
    assert b"Standalone" in response.content


def test_principal_objective_database_guard(linked_task):
    _actor, _planner, action, _task, _project = linked_task
    with pytest.raises(IntegrityError), transaction.atomic():
        m.PlanningAction.objects.filter(pk=action.pk).update(objective=action.strategic_objective)


def test_source_obligation_gate_and_observed_external_fact(linked_task, unit, user_factory):
    from governance.services.execution_authority import external_observation
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    actor, planner, action, _task, _project = linked_task
    from core.models import RoleAssignment

    RoleAssignment.objects.create(user=planner, role=Role.CONTRACT_MANAGER)
    supplier = m.Supplier.objects.create(
        legal_name="Source supplier", tax_id="11222333000181", tax_country="BR"
    )
    contract = m.Contract.objects.create(
        number="1", year=2026, object="Services", supplier=supplier, unit=unit
    )
    obligation = m.ContractObligation.objects.create(
        contract=contract, owner=planner, title="Source obligation", description="Review service"
    )
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="governance",
            source_object_id=str(obligation.pk),
            responsibility_key="obligation-execution-test",
            title="Source task",
            unit_id=str(unit.pk),
            assignee_id=planner.pk,
            snapshot={"model_label": "governance.contractobligation", "domain_key": "obrigacoes"},
        )
    )
    link_execution(actor=planner, action=action, target=task, kind="tasks")
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://example.org/evidence"
    with pytest.raises(ValidationError, match="current plan|authorized plan action"):
        obligation.save()
    obligation.refresh_from_db()
    assert obligation.status == "PENDING"
    task.refresh_from_db()
    assert task.planning_started_at is None
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://example.org/evidence"
    with external_observation():
        obligation.save()
    task.refresh_from_db()
    assert task.planning_started_at is not None
    from core.models import AuditEvent

    assert AuditEvent.objects.filter(
        action="WORKFLOW_EXTERNAL_EXECUTION_WITHOUT_PLANNING", object_id=str(task.pk)
    ).exists()


def test_unlinked_obligation_records_compliance_without_a_plan_link(
    linked_task, unit, django_capture_on_commit_callbacks
):
    from core.models import RoleAssignment
    from work.models import Task

    _actor, planner, _action, _task, _project = linked_task
    RoleAssignment.objects.create(user=planner, role=Role.CONTRACT_MANAGER)
    supplier = m.Supplier.objects.create(
        legal_name="Routine supplier", tax_id="11222333000181", tax_country="BR"
    )
    contract = m.Contract.objects.create(
        number="2", year=2026, object="Support", supplier=supplier, unit=unit
    )
    with django_capture_on_commit_callbacks(execute=True):
        obligation = m.ContractObligation.objects.create(
            contract=contract, owner=planner, title="Monthly report", description="Send the report"
        )
    assert Task.objects.filter(source_object_id=str(obligation.pk), source_managed=True).exists()
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://example.org/evidence"
    obligation.save()
    obligation.refresh_from_db()
    assert obligation.status == "COMPLIANT"


def test_context_task_never_blocks_formal_decision(linked_task):
    actor, planner, action, task, project = linked_task
    link_execution(actor=planner, action=action, target=task, kind="tasks", remove=True)
    task.kind = "REVIEW"
    task.save()
    link_execution(actor=planner, action=action, target=task, kind="tasks")
    assert task.planning_action_links.get().kind == "CONTEXT"
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    assert transition_task(actor=actor, task=task, action="start").status == "IN_PROGRESS"


def test_effort_deduplicates_shared_work_and_hides_unreadable_targets(linked_task, user_factory, other_unit):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from work.execution import consolidated_effort
    from work.models import TaskTimeEntry

    actor, planner, action, task, project = linked_task
    TaskTimeEntry.objects.create(task=task, user=actor, spent_on=timezone.localdate(), hours=2)
    totals = consolidated_effort(planner, [action, action])
    assert totals["logged_hours"] == 2
    role = AccessRole.objects.create(code="PLANNING_ONLY", name="Planning only")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    reader = user_factory(role=role)
    RoleAssignment.objects.create(user=reader, role=Role.PROJECT_MANAGER, unit=other_unit)
    summary = execution_summary(reader, action)
    assert summary["tasks"] == []
    assert summary["routines"] == []
    assert summary["effort"] == {"task_count": 0, "logged_hours": 0}


def test_recurring_task_uses_routine_authority_and_cannot_link_directly(linked_task, unit):
    from work import routines

    actor, planner, action, _task, _project = linked_task
    today = timezone.localdate()
    routine = routines.save_routine(
        planner,
        {"title": "Controlled routine", "unit": unit, "owner": planner, "assignee": actor},
        schedule_values={"start_date": today, "effective_from": today, "frequency": "DAILY"},
    )
    routine = routines.change_state(planner, routine, "activate")
    routines.generate(routine.pk)
    occurrence = routine.occurrences.get()
    link_execution(actor=planner, action=action, target=routine, kind="routines")
    with pytest.raises(PermissionDenied):
        link_execution(actor=planner, action=action, target=occurrence.task, kind="tasks")
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    with pytest.raises(ValidationError, match="current plan|authorized plan action"):
        transition_task(actor=actor, task=occurrence.task, action="done")
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="APPROVED")
    completed = transition_task(actor=actor, task=occurrence.task, action="done")
    assert completed.status == "DONE"
    action.refresh_from_db()
    assert action.baseline_progress_percent == 0


def test_direct_alignment_rejects_wrong_goal_and_hides_restricted_reference(linked_task, client):
    from governance.services.action_alignment import alignment_payload

    actor, planner, action, task, project = linked_task
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    objective = action.strategic_objective
    action.objective = objective
    action.operational_objective = None
    with pytest.raises(ValidationError, match="goal"):
        action.save()
    action.goal = None
    action.save()
    m.ICTStrategicObjectiveVersion.objects.filter(pk=objective.pk).update(visibility="RESTRICTED")
    action.refresh_from_db()
    assert alignment_payload(action, restricted=False)["alignment"]["objective"] == ""
    assert alignment_payload(action, public=True)["alignment"]["objective"] == ""
    assert alignment_payload(action)["alignment"]["objective"] == objective.code


def test_compliance_child_evidence_cannot_bypass_source_gate(linked_task, assessment_setup):
    from compliance.models import ControlAssessment, TestExecution
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    assessment, _manager, _reviewer = assessment_setup
    actor, planner, action, _task, _project = linked_task
    ControlAssessment.objects.filter(pk=assessment.pk).update(actual_maturity=None, result="")
    assessment.refresh_from_db()
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="compliance",
            source_object_id=str(assessment.pk),
            responsibility_key="assessment-executor-test",
            title="Evaluate control",
            unit_id=None,
            assignee_id=assessment.executor_id,
            snapshot={"model_label": "compliance.controlassessment", "domain_key": "conformidade"},
        )
    )
    # This test exercises the source gate; the planner also has explicit source access.
    from core.models import RoleAssignment

    RoleAssignment.objects.create(user=planner, role=Role.COMPLIANCE_MANAGER)
    link_execution(actor=planner, action=action, target=task, kind="tasks")
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    with pytest.raises(ValidationError, match="current plan|authorized plan action"):
        TestExecution.objects.create(assessment=assessment, result="PASS", notes="Observed evidence")
    assert not assessment.test_runs.exists()
    task.refresh_from_db()
    assert task.planning_started_at is None


def test_linking_keeps_authorization_and_unlink_survives_scope_change(linked_task):
    from governance.services.pdca import action_definition

    actor, planner, action, task, project = linked_task
    definition = action_definition(action)
    link_execution(actor=planner, action=action, target=task, kind="tasks", remove=True)
    assert action_definition(action) == definition
    link_execution(actor=planner, action=action, target=task, kind="tasks")
    # The task left the cycle scope (unit moved, module toggled): it stays listed and removable.
    with patch("work.execution.eligible_targets", return_value=Task.objects.none()):
        assert str(task.pk) in {row["id"] for row in execution_summary(planner, action)["tasks"]}
        link_execution(actor=planner, action=action, target=task, kind="tasks", remove=True)
    assert not PlanningActionTaskLink.objects.filter(action=action, task=task).exists()


def test_legacy_goal_patch_realigns_and_strategic_goal_lists_own_actions(unit, user_factory):
    from governance.serializers import PlanningActionSerializer
    from governance.services.planning_workspace import objective_tree

    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, suffix="LEGACY")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, manager)
    first, _ = _strategic_content(strategic, manager)
    second, _ = _strategic_content(strategic, manager, code="OBJ-002")
    macro = strategic.planningactions.get(code="MACRO-OBJ-001")
    assert macro.objective == first
    from types import SimpleNamespace

    serializer = PlanningActionSerializer(
        macro,
        data={"goal": second.goals.get().pk},
        partial=True,
        context={"request": SimpleNamespace(user=manager)},
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.save().objective == second
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("STRATEGIC"))
    strategic.refresh_from_db()
    revision = _revision(_tactical_plan(cycle), foundation, manager, strategic=strategic)
    action, _, _ = _tactical_content(revision, first, need, manager)
    action.operational_objective, action.objective, action.goal = None, second, second.goals.get()
    action.save()
    objective_tree(second, strategic, [], manager, cycle)
    listed = {a.pk for goal in second.ui_goals for a in goal.ui_actions}
    assert macro.pk in listed and action.pk not in listed


@pytest.mark.parametrize(("path", "moved"), [("retarget", False), ("retarget", True), ("clone", False)])
def test_direct_action_goal_follows_new_strategy_by_objective_and_code(unit, user_factory, path, moved):
    from governance.services.action_alignment import validate_action_alignment
    from governance.services.planning import _retarget_dependent_tactical

    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, suffix="GOALMAP")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan, tactical_plan = cycle.plans.get(kind="STRATEGIC"), _tactical_plan(cycle)
    v1 = _revision(strategic_plan, foundation, manager)
    objective_v1, _ = _strategic_content(v1, manager)
    m.ICTPlanRevision.objects.filter(pk=v1.pk).update(state="APPROVED")
    v1.refresh_from_db()
    tactical = _revision(tactical_plan, foundation, manager, strategic=v1)
    action, _, _ = _tactical_content(tactical, objective_v1, need, manager)
    action.operational_objective, action.objective, action.goal = None, objective_v1, objective_v1.goals.get()
    action.save()
    if path == "clone":
        m.ICTPlanRevision.objects.filter(pk=tactical.pk).update(state="APPROVED")
        tactical_plan.current_revision = tactical
        tactical_plan.save()
    v2 = _revision(strategic_plan, foundation, manager, predecessor=v1)
    objective_v2, _ = _strategic_content(v2, manager)
    if moved:
        # The goal code now sits under another objective: it has no correspondence.
        other, _ = _strategic_content(v2, manager, code="OBJ-002")
        m.PlanningGoal.objects.filter(plan_revision=v2, code="MACRO-OBJ-001").update(
            strategic_objective=other
        )
    m.ICTPlanRevision.objects.filter(pk=v1.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=v2.pk).update(state="APPROVED")
    v2.refresh_from_db()
    strategic_plan.current_revision = v2
    strategic_plan.save()

    if path == "retarget":
        _retarget_dependent_tactical(v2, manager)
        tactical.refresh_from_db()
        action.refresh_from_db()
        if moved:
            assert tactical.strategic_plan_revision_id == v1.pk
            assert action.goal.plan_revision_id == v1.pk
            return
    else:
        revised = create_plan_revision(tactical_plan, manager, strategic_plan_revision=v2)
        action = revised.planningactions.get(code=action.code)
    assert action.objective == objective_v2
    assert action.goal == objective_v2.goals.get()
    validate_action_alignment(action)


def test_unlinked_manual_task_runs_free_without_a_plan_action(project_setup, unit, client):
    actor, _project = project_setup
    task = create_task(actor=actor, title="Unlinked", assignee=actor, unit=unit)
    client.force_login(actor)
    content = client.get(reverse("management:task-detail", args=[task.pk])).content
    assert b"Plan action required" not in content
    assert b"planning-link-required" not in content
    assert transition_task(actor=actor, task=task, action="start").status == "IN_PROGRESS"
    assert transition_task(actor=actor, task=task, action="done").status == "DONE"


def test_linked_manual_task_stays_gated_by_its_action(project_setup, unit):
    actor, project = project_setup
    action = PlanningActionProjectLink.objects.get(project=project).action
    task = create_task(actor=actor, title="Linked", assignee=actor, unit=unit)
    grant_work_management(action.owner)
    link_execution(actor=action.owner, action=action, target=task, kind="tasks")
    m.ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    with pytest.raises(ValidationError, match="current plan|authorized plan action"):
        transition_task(actor=actor, task=task, action="start")


def test_unlinked_routine_occurrence_completes(project_setup, unit):
    from work import routines

    actor, _project = project_setup
    today = timezone.localdate()
    routine = routines.save_routine(
        actor,
        {"title": "Free routine", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={"start_date": today, "effective_from": today, "frequency": "DAILY"},
    )
    routine = routines.change_state(actor, routine, "activate")
    routines.generate(routine.pk)
    occurrence = routine.occurrences.get()
    assert transition_task(actor=actor, task=occurrence.task, action="done").status == "DONE"


def test_module_task_without_a_plan_action_explains_what_stays_blocked(unit, user_factory, client):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="MODULE-GATE",
        title="Module change",
        description="Module work keeps its gate",
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=actor,
        requester=actor,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="governance",
            source_object_id=str(change.pk),
            responsibility_key="change-correction-test",
            title="Correct the change",
            unit_id=str(unit.pk),
            assignee_id=actor.pk,
            snapshot={"model_label": "governance.changeassessment", "domain_key": "mudancas"},
        )
    )
    client.force_login(actor)
    content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "Plan action required" in content
    assert "Plan action required to start" not in content
    assert (
        "its execution step (such as completing a change or running a release stage) stays blocked" in content
    )
    assert "the start stays blocked until then" not in content
    # The source module completes the task, so the page offers no Start or Finish to disable.
    assert "Start/resume" not in content
    with pytest.raises(ValidationError, match="authorized plan action"):
        transition_task(actor=actor, task=task, action="start")


# The modules that refuse execution until their work is linked to a plan action (R3-PROC-03,
# R3-XCUT-05): changes, releases and their stages, control assessments, external-audit diligences
# and finding actions. Indicators and continuity run under their own commitment gates.
GATED_SOURCES = {
    "governance.changeassessment",
    "governance.release",
    "governance.releasestage",
    "compliance.controlassessment",
    "compliance.externalauditdiligence",
    "compliance.findingaction",
}


def _source_tasks_of_every_module(unit, assignee):
    """One open EXECUTE task per source model the upsert_source_task callers sync, keyed by model."""
    from uuid import uuid4

    from governance.services.grc_work import PENDING
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task
    from work.signals import OPERATION_SOURCE_MODELS, RESPONSIBILITY_SOURCE_MODELS

    sources = [
        # reconciliation.py (responsibilities, including those its signals do not watch)
        *(
            (label.split(".")[0], label)
            for label in RESPONSIBILITY_SOURCE_MODELS
            | {
                "governance.serviceimprovement",
                "governance.serviceagreement",
                "governance.itemversion",
                "governance.planningimprovement",
                "governance.acquisitionitem",
            }
        ),
        *(("operation", label) for label in OPERATION_SOURCE_MODELS),
        # grc_work.pending_task, including the sources without a registered adapter
        *(
            (label, label)
            for label in {
                *PENDING,
                "governance.risktreatmentaction",
                "governance.planningoperationalhandover",
            }
        ),
        ("release", "governance.release"),  # release_services.reconcile_release_tasks
        ("work.flowrun", "work.flowrun"),  # flows.py
    ]
    return [
        (
            label,
            upsert_source_task(
                SourceTaskSpec(
                    source_type=source_type,
                    source_object_id=str(uuid4()),
                    responsibility_key="execute",
                    title=label,
                    unit_id=str(unit.pk),
                    assignee_id=assignee.pk,
                    snapshot={"model_label": label},
                )
            )[0],
        )
        for source_type, label in sources
    ]


def test_the_banner_and_the_start_refusal_follow_the_modules_that_gate(unit, user_factory):
    from work.execution import planning_link_required, require_task_start

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    banner, refused = set(), set()
    for label, task in _source_tasks_of_every_module(unit, actor):
        if planning_link_required(task):
            banner.add(label)
        try:
            require_task_start(task)
        except ValidationError:
            refused.add(label)
    assert banner == refused == GATED_SOURCES


def test_guiding_document_and_service_improvement_tasks_run_free(
    unit, user_factory, client, django_capture_on_commit_callbacks
):
    from governance.models import GuidingDocument, ServiceImprovement
    from governance.services import service_management
    from governance.services.guiding_documents import approve_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision
    from work.reconciliation import reconcile_responsibilities

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(author, unit=unit)
    release, control = _catalog(author)
    document = GuidingDocument.objects.create(code="POL-FREE", kind="POLICY", unit=unit, owner=author)
    revision = _draft_revision(document, release, control, author)
    improvement = ServiceImprovement.objects.create(
        title="Restore target",
        owner=author,
        unit=unit,
        source_key="free",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    reconcile_responsibilities({author.pk})
    tasks = [
        Task.objects.get(source_object_id=str(source.pk), kind="EXECUTE")
        for source in (revision, improvement)
    ]
    client.force_login(author)
    for task in tasks:
        content = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
        assert 'id="planning-link-required"' not in content and "Plan action required" not in content

    # Their modules carry them through without a plan action; the synced tasks then close.
    with django_capture_on_commit_callbacks(execute=True):
        submit_revision(revision, author, reviewer)
        approve_revision(revision, reviewer)
        service_management.start_treatment(actor=author, record=improvement)
        service_management.record_improvement_action(actor=author, record=improvement, notes="Added a node")
    reconcile_responsibilities({author.pk, reviewer.pk})
    for task in tasks:
        task.refresh_from_db()
        assert task.status == "DONE"


def _gated_change_task(unit, planner, assignee=None):
    """A change of the unit with its source-managed task: module work that keeps the planning gate."""
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="LINK-GATE",
        title="Gated change",
        description="Module work keeps its gate",
        unit=unit,
        change_type=ReferenceValue.objects.get(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL"),
        owner=planner,
        requester=planner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="governance",
            source_object_id=str(change.pk),
            responsibility_key="change-owner-test",
            title="Assess the change",
            source_url=reverse("management:change-detail", args=[change.pk]),
            unit_id=str(unit.pk),
            assignee_id=(assignee or planner).pk,
            snapshot={"model_label": "governance.changeassessment", "domain_key": "mudancas"},
        )
    )
    return change, task


def test_a_cycle_manager_links_a_gated_task_from_its_banner(linked_task, unit, user_factory, client):
    import re

    _actor, planner, action, _task, _project = linked_task
    change, task = _gated_change_task(unit, planner)
    with pytest.raises(ValidationError, match="authorized plan action"):
        transition_task(actor=planner, task=task, action="start")
    detail = reverse("management:task-detail", args=[task.pk])
    execution = reverse("management:planning-action-projects", args=[action.pk])

    # Who cannot link is told whom to ask, and gets no list and no way to the cycle list.
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(colleague, unit=unit)
    client.force_login(colleague)
    content = client.get(detail).content.decode()
    assert 'id="planning-link-required"' in content and "Ask:" in content
    assert 'id="plan-action-links"' not in content
    assert reverse("management:planning-list") not in content.split('id="planning-link-required"')[1][:2000]

    # The cycle manager picks the in-force action; its execution page arrives with the task chosen.
    client.force_login(planner)
    content = client.get(detail).content.decode()
    links = content.split('id="plan-action-links"', 1)[1].split("</ul>", 1)[0]
    assert f"{execution}?task={task.pk}" in links and action.code in links
    # An action the start check would refuse (outside its window, solution not selected) is not
    # offered: linking it would not unblock the task.
    solution = type(action.solution).objects.filter(pk=action.solution_id)
    own = m.PlanningAction.objects.filter(pk=action.pk)
    for rows, broken, restored in (
        (
            own,
            {"planned_start": timezone.localdate() + timedelta(days=3)},
            {"planned_start": action.planned_start},
        ),
        (own, {"execution_scope": " "}, {"execution_scope": action.execution_scope}),
        (solution, {"state": "DRAFT"}, {"state": "SELECTED"}),
    ):
        rows.update(**broken)
        content = client.get(detail).content.decode()
        assert f"{execution}?task=" not in content
        assert "No plan action in force covers this unit yet." in content
        rows.update(**restored)
    # The change page's gate offers the same list.
    change_page = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert f"{execution}?task={task.pk}" in change_page.split('id="planning-gate"', 1)[1]
    page = client.get(execution, {"task": task.pk})
    field = page.context["task_form"]["target"]
    assert str(field.value()) == str(task.pk) and task in field.field.queryset
    assert re.search(rf'<option value="{task.pk}"[^>]*selected', page.content.decode())
    linked = client.post(execution, {"kind": "tasks", "target": task.pk}, follow=True)
    # The way back to the change it came from (R4-XCUT-08).
    back = reverse("management:change-detail", args=[change.pk])
    assert (
        f'<a href="{back}">Back to Assess the change</a>' in [str(m) for m in linked.context["messages"]][0]
    )
    assert 'id="planning-link-required"' not in client.get(detail).content.decode()
    # What was offered authorizes the task: it starts.
    assert transition_task(actor=planner, task=task, action="start").planning_started_at


def test_the_task_banner_names_an_administrator_when_nobody_can_link(linked_task, unit, user_factory, client):
    from django.contrib.auth import get_user_model

    _actor, planner, _action, _task, _project = linked_task
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(colleague, unit=unit)
    _change, task = _gated_change_task(unit, planner)
    # The cycle's coordination is nobody who can act: the banner falls back like the change page's gate.
    get_user_model().objects.exclude(pk=colleague.pk).update(is_active=False)
    client.force_login(colleague)
    banner = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    banner = banner.split('id="planning-link-required"', 1)[1].split("</div>", 1)[0]
    assert "No IT planning manager covers this unit; ask an administrator." in banner
    assert "Ask:" not in banner
