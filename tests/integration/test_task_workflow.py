# ruff: noqa: F811
from copy import deepcopy

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from tests.support.client import without_analysis_html
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for as task_for
from tests.support.task_workflow import policy as policy
from work.models import CalendarException, Task, TaskDependency
from work.project_services import ProjectConflict, execution_start, move_card
from work.services import transition_task, update_project
from work.task_workflow import STATUSES, default_task_workflow, validate_task_workflow

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("source,target", [(s, t) for s in STATUSES for t in STATUSES if s != t])
def test_all_transitions_preserve_single_event(project_setup, source, target):
    actor, project = project_setup
    task = task_for(actor, project, "Flexible task")
    Task.objects.filter(pk=task.pk).update(
        status=source, closed_at=timezone.now() if source in {"DONE", "CANCELLED"} else None
    )
    task.refresh_from_db()
    count = task.activities.count()
    changed = transition_task(actor=actor, task=task, target_status=target, justification="Reviewed")
    assert changed.status == target
    assert changed.activities.count() == count + 1
    event = changed.activities.get(event_type="STATUS_CHANGED")
    assert event.metadata["from"] == source
    assert event.metadata["to"] == target
    assert event.metadata["policy_version"] == 1
    assert bool(changed.closed_at) == (target in {"DONE", "CANCELLED"})


def test_execution_is_preserved_and_reasons_required(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Execution history")
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="WAITING")
    task = transition_task(actor=actor, task=task, target_status="WAITING", justification="Waiting for input")
    assert execution_start(task) is None
    task = transition_task(actor=actor, task=task, target_status="IN_PROGRESS")
    started = execution_start(task)
    task = transition_task(actor=actor, task=task, target_status="TODO")
    task.refresh_from_db()
    assert execution_start(Task.objects.get(pk=task.pk)) == started
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="CANCELLED")
    task = transition_task(actor=actor, task=task, target_status="DONE")
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="IN_PROGRESS")
    task = transition_task(actor=actor, task=task, target_status="IN_PROGRESS", justification="Correction")
    assert execution_start(Task.objects.get(pk=task.pk)) == started


def test_optional_milestone_completion_rule(project_setup):
    restriction = "require_milestone_criteria"
    actor, project = project_setup
    task = task_for(
        actor,
        project,
        "Rule",
        structure_type="MILESTONE",
        due_date=timezone.localdate(),
    )
    result = transition_task(actor=actor, task=task, target_status="DONE")
    assert result.transition_warnings
    transition_task(actor=actor, task=result, target_status="TODO", justification="Reopen")
    policy(actor, project, **{restriction: True})
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="DONE")


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("entry", ["service", "authorized", "card", "board", "html", "api", "gantt"])
def test_checklist_is_mandatory_at_every_entry(project_setup, client, required, entry):
    from work.board_views import move_task
    from work.gantt_services import apply_gantt, editor_data, simulate_gantt
    from work.services import toggle_checklist_item

    actor, project = project_setup
    policy(actor, project, require_checklist=required)
    task = task_for(actor, project, "Checklist required")
    item = task.checklist.create(title="Validate result", position=1)
    activity_count = task.activities.count()
    client.force_login(actor)

    def attempt():
        task.refresh_from_db()
        if entry in {"service", "authorized"}:
            return transition_task(
                actor=actor, task=task, target_status="DONE", authorized=entry == "authorized"
            )
        if entry in {"card", "board"}:
            return (move_card if entry == "card" else move_task)(
                actor=actor, task=task, version=task.updated_at.isoformat(), target_status="DONE"
            )
        if entry == "html":
            return client.post(
                reverse("management:task-transition", args=[task.pk, "transition"]),
                {"target_status": "DONE"},
                follow=True,
            )
        if entry == "api":
            return client.post(
                f"/api/v1/tasks/{task.pk}/transition/",
                {"target_status": "DONE"},
                content_type="application/json",
            )
        return simulate_gantt(
            actor=actor,
            project=project,
            version=editor_data(actor=actor, project=project)["version"],
            operations=[{"type": "transition", "ref": str(task.pk), "target_status": "DONE"}],
        )

    if entry in {"service", "authorized", "card", "board"}:
        with pytest.raises(ValidationError, match="Complete all items in the checklist"):
            attempt()
    else:
        result = attempt()
        if entry == "api":
            assert result.status_code == 400, result.content
            assert "Complete all items in the checklist." in str(result.json())
        elif entry == "gantt":
            assert result["conflicts"] and not result["token"]
        else:
            assert [(m.level_tag, str(m)) for m in result.context["messages"]] == [
                ("error", "Complete all items in the checklist.")
            ]
    task.refresh_from_db()
    assert task.status == "TODO" and task.closed_at is None
    assert task.activities.count() == activity_count

    toggle_checklist_item(actor=actor, item=item)
    result = attempt()
    if entry == "api":
        assert result.status_code == 200, result.content
        assert not result.json()["warnings"]
    elif entry == "gantt":
        assert result["token"] and not result["conflicts"]
        apply_gantt(actor=actor, project=project, token=result["token"])
    task.refresh_from_db()
    assert task.status == "DONE" and task.closed_at is not None
    assert task.activities.filter(event_type="STATUS_CHANGED").count() == 1


@pytest.mark.parametrize("with_project", [False, True])
@pytest.mark.parametrize("resolution", ["pending", "completed", "not_applicable", "empty"])
def test_checklist_completion_options_and_valid_resolutions(project_setup, with_project, resolution):
    from work.services import set_checklist_item_not_applicable, toggle_checklist_item
    from work.task_workflow import transition_options

    actor, project = project_setup
    policy(actor, project, require_checklist=False)
    task = task_for(actor, project if with_project else None, "Checklist resolutions")
    if resolution != "empty":
        item = task.checklist.create(title="Check result", position=1)
        if resolution == "completed":
            toggle_checklist_item(actor=actor, item=item)
        elif resolution == "not_applicable":
            set_checklist_item_not_applicable(
                actor=actor, item=item, not_applicable=True, reason="Outside this task's scope"
            )
    # Exercise the same prefetched checklist used to display transitions in task views.
    task = Task.objects.prefetch_related("checklist").get(pk=task.pk)
    option = next(o for o in transition_options(actor, task) if o["target_status"] == "DONE")
    assert option["allowed"] == (resolution != "pending")
    if resolution == "pending":
        assert option["reason"] == "Complete all items in the checklist."
        with pytest.raises(ValidationError, match="Complete all items in the checklist"):
            transition_task(actor=actor, task=task, action="done")
    else:
        assert transition_task(actor=actor, task=task, action="done").status == "DONE"


def test_checklist_requirement_cannot_be_disabled_in_project_form(project_setup, client):
    from work.forms import ProjectTaskWorkflowForm

    actor, project = project_setup
    policy(actor, project, require_checklist=False)
    project.refresh_from_db()
    form = ProjectTaskWorkflowForm(project=project)
    assert form.fields["require_checklist"].disabled
    assert form["require_checklist"].value() is True
    data = {name: form[name].value() for name in form.fields}
    data["require_checklist"] = False
    bound = ProjectTaskWorkflowForm(data=data, project=project)
    assert bound.is_valid(), bound.errors
    assert bound.cleaned_data["task_workflow"]["require_checklist"] is True
    client.force_login(actor)
    response = client.get(reverse("management:project-edit", args=[project.pk]))
    assert response.status_code == 200
    assert response.context["workflow_form"]["require_checklist"].value() is True


@pytest.mark.parametrize(
    "kind,target", [("FS", "IN_PROGRESS"), ("SS", "IN_PROGRESS"), ("FF", "DONE"), ("SF", "DONE")]
)
@pytest.mark.parametrize("entry", ["service", "card", "board", "html", "api", "gantt"])
def test_dependencies_same_policy_at_every_entry(project_setup, client, kind, target, entry):
    from work.board_views import move_task
    from work.gantt_services import editor_data, simulate_gantt

    actor, project = project_setup
    predecessor = task_for(actor, project, "Predecessor")
    task = task_for(actor, project, "Successor")
    TaskDependency.objects.create(
        predecessor=predecessor, successor=task, dependency_type=kind, lag=1, created_by=actor
    )
    client.force_login(actor)

    def attempt():
        task.refresh_from_db()
        if entry == "service":
            return transition_task(actor=actor, task=task, target_status=target)
        if entry in {"card", "board"}:
            return (move_card if entry == "card" else move_task)(
                actor=actor, task=task, version=task.updated_at.isoformat(), target_status=target
            )
        if entry == "html":
            return client.post(
                reverse("management:task-transition", args=[task.pk, "transition"]), {"target_status": target}
            )
        if entry == "api":
            return client.post(
                f"/api/v1/tasks/{task.pk}/transition/",
                {"target_status": target},
                content_type="application/json",
            )
        project.refresh_from_db()
        return simulate_gantt(
            actor=actor,
            project=project,
            version=editor_data(actor=actor, project=project)["version"],
            operations=[{"type": "transition", "ref": str(task.pk), "target_status": target}],
        )

    policy(actor, project, require_dependencies=True)
    if entry in {"service", "card", "board"}:
        with pytest.raises(ValidationError):
            attempt()
    else:
        result = attempt()
        if entry == "api":
            assert result.status_code == 400, result.content
        if entry == "gantt":
            assert result["conflicts"] and not result["token"]
    task.refresh_from_db()
    assert task.status == "TODO"
    policy(actor, project, require_dependencies=False)
    result = attempt()
    if entry == "api":
        assert result.status_code == 200, result.content
        assert result.json()["warnings"]
    if entry == "gantt":
        assert result["token"] and result["warnings"]
    else:
        task.refresh_from_db()
        assert task.status == target


def test_policy_versions_and_validation(project_setup, client):
    actor, project = project_setup
    client.force_login(actor)
    original = deepcopy(project.task_workflow)
    updated = policy(actor, project, require_checklist=True)
    assert updated.task_workflow_version == 2
    assert updated.activities.filter(metadata__before__task_workflow=original).exists()
    with pytest.raises(ProjectConflict):
        update_project(actor=actor, project=project, task_workflow=original, task_workflow_version=1)
    response = client.patch(
        f"/api/v1/portfolio/projects/{project.pk}/",
        {"task_workflow": original, "task_workflow_version": 1},
        content_type="application/json",
    )
    assert response.status_code == 409, response.content
    response = client.get(reverse("management:project-edit", args=[project.pk]))
    assert response.status_code == 200
    assert len(response.context["workflow_form"].rows) == 6
    invalid = default_task_workflow()
    invalid["transitions"]["TODO"].pop("DONE")
    with pytest.raises(ValidationError):
        validate_task_workflow(invalid)


@pytest.mark.parametrize("key", ["require_dependencies", "protect_predecessor_reopening"])
def test_cross_project_policy_belongs_to_affected_project(project_setup, key):
    from tests.support.planning_helpers import plan_execution
    from work.services import create_project, transition_project

    actor, project = project_setup
    other = create_project(
        actor=actor,
        manager=actor,
        code="OTHER",
        title="Other project",
        description="Cross-project policy",
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    plan_execution(project=other)
    other = transition_project(actor=actor, project=other, target_status="ACTIVE")
    first = task_for(actor, project, "Cross predecessor")
    second = task_for(actor, other, "Cross successor")
    TaskDependency.objects.create(predecessor=first, successor=second, dependency_type="SS", created_by=actor)
    if key == "require_dependencies":
        policy(actor, project, require_dependencies=True)
        second = transition_task(actor=actor, task=second, target_status="IN_PROGRESS")
        assert second.transition_warnings
        transition_task(actor=actor, task=second, target_status="TODO")
        policy(actor, other, require_dependencies=True)
        with pytest.raises(ValidationError):
            transition_task(actor=actor, task=second, target_status="IN_PROGRESS")
    else:
        first = transition_task(actor=actor, task=first, target_status="DONE")
        transition_task(actor=actor, task=second, target_status="IN_PROGRESS")
        policy(actor, other, protect_predecessor_reopening=True)
        first = transition_task(actor=actor, task=first, target_status="TODO", justification="Review")
        first = transition_task(actor=actor, task=first, target_status="DONE")
        policy(actor, project, protect_predecessor_reopening=True)
        with pytest.raises(ValidationError):
            transition_task(actor=actor, task=first, target_status="TODO", justification="Review")


def test_policy_invalidates_gantt_preview_and_ambiguous_inputs(project_setup, client):
    from work.gantt_services import apply_gantt, editor_data, simulate_gantt

    actor, project = project_setup
    task = task_for(actor, project, "Preview")
    result = simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=[
            {"type": "transition", "ref": str(task.pk), "target_status": "WAITING", "justification": "Input"}
        ],
    )
    policy(actor, project, require_dependencies=True)
    with pytest.raises(ProjectConflict):
        apply_gantt(actor=actor, project=project, token=result["token"])
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, action="start", target_status="DONE")
    client.force_login(actor)
    response = client.post(
        f"/api/v1/tasks/{task.pk}/transition/",
        {"action": "start", "target_status": "DONE"},
        content_type="application/json",
    )
    assert response.status_code == 400


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_settings_use_one_version(project_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory locks")
    actor, project = project_setup
    barrier = Barrier(2)

    def save():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            update_project(
                actor=actor, project=project, task_workflow=default_task_workflow(), task_workflow_version=1
            )
            return "saved"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(save) for _ in range(2)]
        assert sorted(job.result(timeout=30) for job in jobs) == ["conflict", "saved"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_policy_write_serializes_with_task_move(project_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, connection, transaction

    from work.project_services import lock_graph

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory locks")
    actor, project = project_setup
    task = task_for(actor, project, "Concurrent move")
    locked, entered = Event(), Event()
    workflow = default_task_workflow()
    workflow["transitions"]["TODO"]["WAITING"] = "deny"

    def writer():
        close_old_connections()
        try:
            with transaction.atomic():
                lock_graph()
                locked.set()
                assert entered.wait(timeout=10)
                update_project(actor=actor, project=project, task_workflow=workflow, task_workflow_version=1)
        finally:
            close_old_connections()

    def mover():
        close_old_connections()
        try:
            assert locked.wait(timeout=10)
            entered.set()
            with pytest.raises(ValidationError):
                transition_task(actor=actor, task=task, target_status="WAITING")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(writer), pool.submit(mover)]
        for job in jobs:
            job.result(timeout=30)
    task.refresh_from_db()
    assert task.status == "TODO"


@pytest.mark.parametrize(
    "mode,reason,allowed",
    [("allow", "", True), ("reason", "", False), ("reason", "Reviewed", True), ("deny", "Reviewed", False)],
)
def test_manager_obeys_transition_matrix(project_setup, mode, reason, allowed):
    actor, project = project_setup
    task = task_for(actor, project, "Matrix rule")
    workflow = deepcopy(project.task_workflow)
    workflow["transitions"]["TODO"]["WAITING"] = mode
    update_project(actor=actor, project=project, task_workflow=workflow, task_workflow_version=1)
    if allowed:
        assert (
            transition_task(actor=actor, task=task, target_status="WAITING", justification=reason).status
            == "WAITING"
        )
    else:
        with pytest.raises(ValidationError):
            transition_task(actor=actor, task=task, target_status="WAITING", justification=reason)


def test_project_task_page_offers_the_next_step_as_a_button(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Next step")
    client.force_login(actor)
    html = without_analysis_html(client.get(reverse("management:task-detail", args=[task.pk])).text)
    panel = html.split('id="task-next-action"', 1)[1].split("</section>", 1)[0]
    start_url = reverse("management:task-transition", args=[task.pk, "start"])
    start = panel.split(f'action="{start_url}"', 1)[1].split("</form>", 1)[0]
    assert "ui-button-primary" in start and "Start work" in start and "justification" not in start
    # Only the transitions the policy asks a reason for carry a (required) reason field.
    assert 'id="transition-reason-WAITING" name="justification" required' in html
    done_url = reverse("management:task-transition", args=[task.pk, "done"])
    done = panel.split(f'action="{done_url}"', 1)[1].split("</form>", 1)[0]
    assert "Confirm completion" in done and "required" not in done


def test_task_history_shows_the_transition_reason(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Waits for input")
    transition_task(actor=actor, task=task, target_status="WAITING", justification="Supplier reply pending")
    client.force_login(actor)
    html = client.get(reverse("management:task-detail", args=[task.pk])).content.decode()
    assert "Reason: Supplier reply pending" in html


def test_waiting_does_not_bypass_institutional_approval(project_setup, monkeypatch):
    actor, project = project_setup
    task = task_for(actor, project, "Not started")
    task = transition_task(actor=actor, task=task, target_status="WAITING", justification="Waiting for input")

    def unavailable(project):
        raise ValidationError("Institutional approval unavailable")

    monkeypatch.setattr("governance.services.pdca.require_project", unavailable)
    with pytest.raises(ValidationError, match="Institutional"):
        transition_task(actor=actor, task=task, target_status="IN_PROGRESS")


def test_combined_completion_restrictions(project_setup):
    from work.task_workflow import RESTRICTIONS

    actor, project = project_setup
    # FF releases on the next working day; make today one so the scenario does not depend on the weekday.
    CalendarException.objects.create(
        project=project, date=timezone.localdate(), working=True, label="On-call shift"
    )
    policy(actor, project, **dict.fromkeys(RESTRICTIONS, True))
    predecessor = task_for(actor, project, "Predecessor")
    task = task_for(actor, project, "Milestone", structure_type="MILESTONE", due_date=timezone.localdate())
    item = task.checklist.create(title="Pending", position=1)
    TaskDependency.objects.create(
        predecessor=predecessor, successor=task, dependency_type="FF", created_by=actor
    )
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="DONE")
    transition_task(actor=actor, task=predecessor, target_status="DONE")
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="DONE")
    item.completed_at = timezone.now()
    item.completed_by = actor
    item.save()
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="DONE")
    Task.objects.filter(pk=task.pk).update(acceptance_criteria="Approved deliverable")
    assert transition_task(actor=actor, task=task, target_status="DONE").status == "DONE"


def test_return_to_pool_preserves_start_and_obeys_matrix(project_setup):
    from work.services import return_task_to_pool

    actor, project = project_setup
    task = task_for(actor, project, "Queue return")
    task.required_role = actor.role_assignments.get().role
    task.save()
    task = transition_task(actor=actor, task=task, target_status="IN_PROGRESS")
    workflow = deepcopy(project.task_workflow)
    workflow["transitions"]["IN_PROGRESS"]["TODO"] = "deny"
    update_project(actor=actor, project=project, task_workflow=workflow, task_workflow_version=1)
    with pytest.raises(ValidationError):
        return_task_to_pool(actor=actor, task=task, justification="Return")
    workflow["transitions"]["IN_PROGRESS"]["TODO"] = "allow"
    update_project(actor=actor, project=project, task_workflow=workflow, task_workflow_version=2)
    task = return_task_to_pool(actor=actor, task=task, justification="Return")
    assert execution_start(Task.objects.get(pk=task.pk)) == timezone.localdate()
    assert task.status == "TODO" and task.assignee_id is None


def test_closed_project_allows_terminal_correction_but_not_reopening(project_setup):
    from work.services import transition_project

    actor, project = project_setup
    task = task_for(actor, project, "Closed correction")
    task = transition_task(actor=actor, task=task, target_status="CANCELLED", justification="Cancelled")
    transition_project(actor=actor, project=project, target_status="CANCELLED", justification="Closed")
    task = transition_task(
        actor=actor, task=task, target_status="DONE", justification="Correct recorded result"
    )
    assert task.status == "DONE"
    with pytest.raises(ValidationError):
        transition_task(actor=actor, task=task, target_status="TODO", justification="Reopen")


def test_unrelated_project_update_preserves_workflow(project_setup, client):
    actor, project = project_setup
    changed = policy(actor, project, require_checklist=True)
    client.force_login(actor)
    response = client.patch(
        f"/api/v1/portfolio/projects/{project.pk}/", {"title": "Renamed"}, content_type="application/json"
    )
    assert response.status_code == 200
    project.refresh_from_db()
    assert project.task_workflow == changed.task_workflow
    assert project.task_workflow_version == changed.task_workflow_version


@pytest.mark.locale("en")
def test_pending_checklist_shows_error_and_preserves_task(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Checklist pending", due_date=timezone.localdate())
    task.checklist.create(title="Pending", position=1)
    client.force_login(actor)

    response = client.post(
        reverse("management:task-transition", args=[task.pk, "transition"]),
        {"target_status": "DONE"},
        follow=True,
    )

    shown = [(message.level_tag, str(message)) for message in response.context["messages"]]
    assert shown == [("error", "Complete all items in the checklist.")]
    task.refresh_from_db()
    assert task.status == "TODO"
    assert task.closed_at is None
    assert not task.activities.filter(event_type="STATUS_CHANGED").exists()


def test_pool_assignee_without_update_permission_can_return_project_task(project_setup, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment
    from work.models import ProjectMember, TaskPoolPolicy
    from work.services import claim_task, create_task, return_task_to_pool

    actor, project = project_setup
    worker_role = AccessRole.objects.create(code="POOL_WORKER", name="Pool worker")
    worker_role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                "portfolio.projects.read",
                "management.tasks.read",
                "management.tasks.execute",
                "management.tasks.assign",
            ]
        )
    )
    worker = user_factory(role=None)
    RoleAssignment.objects.create(user=worker, role=worker_role, unit=project.unit)
    ProjectMember.objects.create(project=project, user=worker, unit=project.unit, added_by=actor)
    TaskPoolPolicy.objects.create(
        unit=project.unit, required_role=worker_role, self_claim_enabled=True, configured_by=actor
    )
    today = timezone.localdate()
    task = create_task(
        actor=actor,
        project=project,
        title="Manual pool",
        parent=project.tasks.get(title="Main delivery"),
        required_role=worker_role,
        start_date=today,
        due_date=today,
    )
    task = claim_task(actor=worker, task=task)
    task = transition_task(actor=worker, task=task, target_status="IN_PROGRESS")
    task = return_task_to_pool(actor=worker, task=task, justification="Cannot continue")
    assert (task.status, task.assignee_id) == ("TODO", None)

    for status in ("WAITING", "BLOCKED"):
        task = claim_task(actor=worker, task=task)
        task = transition_task(actor=worker, task=task, target_status="IN_PROGRESS")
        task = transition_task(actor=worker, task=task, target_status=status, justification="Pause")
        task = return_task_to_pool(actor=worker, task=task, justification="Return from hold")
        assert (task.status, task.assignee_id) == ("TODO", None)

    # Project workflow deny still blocks returning from IN_PROGRESS -> TODO.
    task = claim_task(actor=worker, task=task)
    task = transition_task(actor=worker, task=task, target_status="IN_PROGRESS")
    workflow = deepcopy(project.task_workflow)
    workflow["transitions"]["IN_PROGRESS"]["TODO"] = "deny"
    update_project(actor=actor, project=project, task_workflow=workflow, task_workflow_version=1)
    with pytest.raises(ValidationError, match="disabled"):
        return_task_to_pool(actor=worker, task=task, justification="Blocked by workflow")
