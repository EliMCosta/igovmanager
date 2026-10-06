from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.urls import reverse
from django.utils import timezone

from core.models import Capability, Role
from tests.support.client import without_analysis, without_analysis_html
from tests.support.project_workspace import offered_transition as offered_transition
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for as task_for
from work.models import Project, ProjectMember, Task
from work.project_services import ProjectConflict, create_baseline, move_card
from work.services import create_project, transition_project, transition_task

project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("disabled", [False, True])
def test_kanban_drag_controls_follow_task_availability(project_setup, client, disabled):
    from core.models import ModuleConfiguration

    actor, project = project_setup
    task = task_for(actor, project, "Task on the board")
    if disabled:
        ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert task.title in body
    assert 'class="project-board-announcement" role="status"' in body
    for marker in ("data-card-handle", 'class="project-card-form"', 'class="project-card-actions"'):
        assert (marker in body) is not disabled


def test_read_only_project_creator_keeps_detail_access_without_membership(
    project_setup, client, user_factory
):
    from work.services import update_project

    actor, project = project_setup
    manager = user_factory(role=actor.role_assignments.get().role)
    project = update_project(actor=actor, project=project, manager=manager)
    project.tasks.filter(structure_type="PACKAGE", assignee=actor).update(assignee=project.manager)
    project.memberships.filter(user=actor).delete()
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-detail", args=[project.pk]))
    assert response.context["detailed"]
    assert not response.context["can_manage"]
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    assert "New Project Item" not in without_analysis_html(response.content.decode())


def test_kanban_execution_without_order_permission(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Run without ordering")
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "management.tasks.read",
            "management.tasks.execute",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert "data-card-handle" in html
    assert offered_transition(html, "IN_PROGRESS")
    assert "Move to the end of the column</option>" not in html
    assert not response.context["rows"][0]["can_order"]
    moved = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]),
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"},
    )
    assert moved.status_code == 200


def test_team_link_uses_assignment_permission(project_setup, client):
    actor, project = project_setup
    actor.role_assignments.get().role.capabilities.set(
        [
            "portfolio.projects.read",
            "portfolio.projects.assign",
            "management.tasks.read",
        ]
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "team"]))
    assert response.status_code == 200
    assert reverse("management:project-edit", args=[project.pk]) in without_analysis_html(
        response.content.decode()
    )


@pytest.mark.parametrize("tab", [None, "work", "kanban", "gantt"])
def test_closed_project_hides_task_creation(project_setup, client, tab):
    actor, project = project_setup
    project = transition_project(actor=actor, project=project, target_status="CANCELLED", justification="End")
    client.force_login(actor)
    url = (
        reverse("management:project-workspace", args=[project.pk, tab])
        if tab
        else reverse("management:project-detail", args=[project.pk])
    )
    response = client.get(url)
    assert response.status_code == 200
    assert not response.context.get("can_create_task", False)
    assert reverse("management:project-task-create", args=[project.pk]) not in without_analysis_html(
        response.content.decode()
    )


@pytest.mark.parametrize("tab", ["work", "kanban", "gantt", "team", "history", "management"])
def test_workspace_pages_and_api(project_setup, client, tab):
    actor, project = project_setup
    task_for(actor, project, "Prepare delivery")
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, tab]))
    assert response.status_code == 200
    api = client.get(f"/api/v1/portfolio/projects/{project.pk}/work/")
    assert api.status_code == 200
    assert any(row["title"] == "Prepare delivery" for row in api.json()["tasks"])


def test_workspace_summary_uses_filtered_leaves_and_excludes_finished_overdue(project_setup, client):
    actor, project = project_setup
    yesterday = timezone.localdate() - timedelta(days=1)
    package = task_for(actor, project, "Delivery", structure_type="PACKAGE", acceptance_criteria="Accepted")
    task_for(
        actor,
        project,
        "Pending portal",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
        priority="URGENT",
    )
    done = task_for(
        actor,
        project,
        "Portal delivered",
        scheduling_mode="MANUAL",
        parent=package,
        start_date=yesterday,
        due_date=yesterday,
    )
    transition_task(actor=actor, task=done, action="start")
    done.refresh_from_db()
    transition_task(actor=actor, task=done, action="done")
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "kanban"])
    response = client.get(url)
    assert response.context["workspace_summary"] == {
        "total": 2,
        "done": 1,
        "overdue": 1,
        "blocked": 0,
        "pending_dependency": 0,
    }
    response = client.get(url, {"priority": "URGENT"})
    assert response.context["workspace_summary"] == {
        "total": 1,
        "done": 0,
        "overdue": 1,
        "blocked": 0,
        "pending_dependency": 0,
    }


@pytest.mark.parametrize("as_json", [False, True])
def test_card_move_preserves_workspace_filters(project_setup, client, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Filtered")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=Filtered&priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    assert response.status_code == (200 if as_json else 302)
    assert (response.json()["url"] if as_json else without_analysis(response.url)) == reverse(
        "management:project-workspace", args=[project.pk, "kanban"]
    ) + "?q=Filtered&priority=NORMAL"


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_rejected_card_move_keeps_board_context(project_setup, client, as_json, stale):
    actor, project = project_setup
    project.task_workflow["transitions"]["TODO"]["WAITING"] = "deny"
    project.save()
    task = task_for(actor, project, "Pending task")
    client.force_login(actor)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?q=pending",
        {"version": "" if stale else task.updated_at.isoformat(), "action": "wait"},
        headers={"Accept": "application/json"} if as_json else {},
    )
    message = "The card changed" if stale else "This transition is disabled"
    if as_json:
        assert response.status_code == (409 if stale else 400)
        assert message in response.json()["message"]
        assert not list(get_messages(response.wsgi_request))
    else:
        assert response.status_code == 302
        assert without_analysis(response.url).endswith("/kanban/?q=pending")
        assert message in without_analysis_html(client.get(without_analysis(response.url)).content.decode())
    task.refresh_from_db()
    assert task.status == "TODO"


@pytest.mark.parametrize("viewer", ["assignee", "project_manager", "manager", "member"])
def test_kanban_only_offers_authorized_actions(project_setup, client, user_factory, viewer):
    actor, project = project_setup
    task = task_for(actor, project, "Protected card")
    if viewer == "project_manager":
        assignee = user_factory(role=actor.role_assignments.get().role)
        ProjectMember.objects.create(project=project, user=assignee, added_by=actor)
        task.assignee = assignee
        task.save()
        user = actor
    elif viewer == "assignee":
        user = actor
    else:
        role = actor.role_assignments.get().role if viewer == "manager" else Role.VIEWER
        user = user_factory(role=role)
        ProjectMember.objects.create(project=project, user=user, added_by=actor)
    client.force_login(user)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    html = without_analysis_html(response.content.decode())
    assert ("data-card-handle" in html) == (viewer != "member")
    assert offered_transition(html, "IN_PROGRESS") == (viewer in {"assignee", "project_manager"})
    assert offered_transition(html, "CANCELLED") == (viewer != "member")
    assert not offered_transition(html, "TODO")
    assert offered_transition(html, "WAITING") == (viewer in {"assignee", "project_manager"})
    if viewer == "member":
        assert 'class="project-card-form"' not in html
    task.refresh_from_db()
    assert task.status == "TODO"


def test_kanban_manager_can_move_member_card_through_execution(project_setup, client, user_factory):
    actor, project = project_setup
    member = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=member, added_by=actor)
    task = task_for(actor, project, "Managed execution")
    task.assignee = member
    task.save()
    client.force_login(actor)
    for action, status in [
        ("start", "IN_PROGRESS"),
        ("wait", "WAITING"),
        ("block", "BLOCKED"),
        ("start", "IN_PROGRESS"),
        ("done", "DONE"),
        ("reopen", "TODO"),
    ]:
        board = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
        assert offered_transition(without_analysis_html(board.content.decode()), status)
        response = client.post(
            reverse("management:project-card-move", args=[project.pk, task.pk]),
            {
                "version": task.updated_at.isoformat(),
                "action": action,
                "justification": "Update by the manager",
            },
            headers={"Accept": "application/json"},
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.status == status
        assert task.assignee_id == member.pk


@pytest.mark.parametrize(
    "permission,hidden_actions",
    [
        ("execute", {"start", "block", "done"}),
        ("delete", {"cancel"}),
    ],
)
def test_kanban_actions_respect_explicit_permissions(project_setup, client, permission, hidden_actions):
    actor, project = project_setup
    task_for(actor, project, "Granular permissions")
    actor.role_assignments.get().role.capabilities.remove(
        Capability.objects.get(pk=f"management.tasks.{permission}")
    )
    client.force_login(actor)
    response = client.get(reverse("management:project-workspace", args=[project.pk, "kanban"]))
    assert response.status_code == 200
    for action in {"start", "block", "done", "cancel"}:
        from work.task_workflow import ACTIONS

        assert offered_transition(without_analysis_html(response.content.decode()), ACTIONS[action]) == (
            action not in hidden_actions
        )


@pytest.mark.parametrize("as_json", [False, True])
def test_kanban_denied_move_returns_to_board_with_reason(project_setup, client, user_factory, as_json):
    actor, project = project_setup
    task = task_for(actor, project, "Sole assignee")
    manager = user_factory(role=actor.role_assignments.get().role)
    ProjectMember.objects.create(project=project, user=manager, added_by=actor)
    client.force_login(manager)
    response = client.post(
        reverse("management:project-card-move", args=[project.pk, task.pk]) + "?priority=NORMAL",
        {"version": task.updated_at.isoformat(), "action": "start"},
        headers={"Accept": "application/json"} if as_json else {},
        follow=True,
    )
    if as_json:
        assert response.status_code == 403
        assert (
            "Only the current person responsible or the project manager can perform this action."
            in response.json()["message"]
        )
    else:
        assert response.status_code == 200
        assert [(without_analysis(url), status) for url, status in response.redirect_chain] == [
            (reverse("management:project-workspace", args=[project.pk, "kanban"]) + "?priority=NORMAL", 302)
        ]
        assert (
            "Only the current person responsible or the project manager can perform this action."
            in without_analysis_html(response.content.decode())
        )
    task.refresh_from_db()
    assert task.status == "TODO"


def test_card_version_and_permission_enforcement(project_setup, client, user_factory):
    actor, project = project_setup
    task = task_for(actor, project, "Card")
    version = task.updated_at.isoformat()
    move_card(actor=actor, task=task, version=version, action="start")
    with pytest.raises(ProjectConflict):
        move_card(actor=actor, task=task, version=version, action="done")
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": version, "action": "done"},
        content_type="application/json",
    )
    assert response.status_code == 409
    task.refresh_from_db()
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/kanban/move/",
        {"task": str(task.pk), "version": task.updated_at.isoformat().replace("+00:00", "Z")},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    outsider = user_factory()
    client.force_login(outsider)
    assert client.get(f"/api/v1/portfolio/projects/{project.pk}/work/").status_code in {403, 404}


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_card_moves_and_database_evidence_protection(project_setup):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL")
    from django.db import DatabaseError, transaction

    actor, project = project_setup
    task = task_for(actor, project, "Concurrency")
    version = task.updated_at.isoformat()
    barrier = Barrier(2)

    def move():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            move_card(actor=actor, task=task, version=version)
            return "moved"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(move), pool.submit(move)]
        assert sorted(f.result(timeout=30) for f in futures) == ["conflict", "moved"]
    baseline = create_baseline(actor=actor, project=project, title="Protected", justification="Control")
    with pytest.raises(DatabaseError), transaction.atomic():
        type(baseline).objects.filter(pk=baseline.pk).update(title="Tampered")


def test_task_edit_form_uses_destination_project_parents(project_setup):
    from work.forms import TaskForm

    actor, project = project_setup
    task = task_for(actor, project, "Move")
    other = create_project(
        actor=actor,
        code="DEST",
        title="Destination",
        description="Destination",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    parent = task_for(actor, other, "Delivery", structure_type="PACKAGE")
    form = TaskForm(
        actor=actor,
        instance=task,
        data={"project": str(other.pk), "parent": str(parent.pk)},
    )
    assert form.fields["parent"].queryset.filter(pk=parent.pk).exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_partial_and_direct_page(project_setup, client, view):
    actor, project = project_setup
    task = task_for(actor, project, "Details in the workspace")
    client.force_login(actor)
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert direct.status_code == partial.status_code == 200
    assert b"management-shell" in direct.content
    assert b"data-project-task-content" not in direct.content
    assert b"management-shell" not in partial.content
    assert b"data-project-task-content" in partial.content
    assert "X-Project-Dialog" in partial.headers["Vary"]


def test_task_dialog_edit_validation_and_save(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Before editing")
    client.force_login(actor)
    url = reverse("management:task-edit", args=[task.pk])
    response = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    form = response.context["form"]
    values = {field.name: field.value() if field.value() is not None else "" for field in form}
    values["title"] = ""
    invalid = client.post(url, values, HTTP_X_PROJECT_DIALOG="1")
    assert invalid.status_code == 200
    assert b"data-form-invalid" in invalid.content
    task.refresh_from_db()
    assert task.title == "Before editing"
    values["title"] = "After editing"
    saved = client.post(url, values, HTTP_X_PROJECT_DIALOG="1", follow=True)
    assert saved.status_code == 200
    assert b"data-project-task-content" in saved.content
    assert b"data-form-invalid" not in saved.content
    task.refresh_from_db()
    assert task.title == values["title"]


def test_task_dialog_actions_return_partial_errors(project_setup, client):
    actor, project = project_setup
    task = task_for(actor, project, "Dialog action")
    client.force_login(actor)
    invalid = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": ""},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in invalid.content
    assert b"ui-alert-danger" in invalid.content
    saved = client.post(
        reverse("management:task-comment", args=[task.pk]),
        {"body": "Workspace comment"},
        HTTP_X_PROJECT_DIALOG="1",
        follow=True,
    )
    assert b"data-project-task-content" in saved.content
    assert task.comments.filter(body="Workspace comment").exists()


@pytest.mark.parametrize("view", ["task-detail", "task-edit"])
def test_task_dialog_keeps_access_checks(project_setup, client, user_factory, view):
    actor, project = project_setup
    task = task_for(actor, project, "Private task")
    client.force_login(user_factory())
    url = reverse(f"management:{view}", args=[task.pk])
    direct = client.get(url)
    partial = client.get(url, HTTP_X_PROJECT_DIALOG="1")
    assert partial.status_code == direct.status_code
    assert partial.status_code in {403, 404}
    assert b"data-project-task-content" not in partial.content


def test_closed_project_rejects_card_reorder_and_terminal_tasks_do_not_pin_its_start(project_setup):
    actor, project = project_setup
    early = task_for(actor, project, "Early", start_date=project.planned_start)
    Task.objects.filter(pk=early.pk).update(scheduling_mode="MANUAL")
    later = {
        str(project.pk): {"start": project.planned_start + timedelta(days=7), "end": project.planned_end}
    }

    def start_conflicts():
        from work.project_services import calculate_schedule, schedule_dependencies, schedule_tasks

        _, conflicts, _ = calculate_schedule(
            projects=[project],
            tasks=schedule_tasks([project]),
            dependencies=schedule_dependencies([project]),
            changes={},
            project_dates=later,
        )
        return [conflict for conflict in conflicts if "precede the project start" in conflict]

    assert start_conflicts()
    early = transition_task(actor=actor, task=early, action="cancel", justification="Dropped")
    assert not start_conflicts()
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    early.refresh_from_db()
    with pytest.raises(ValidationError, match="Closed projects"):
        move_card(actor=actor, task=early, version=early.updated_at.isoformat())


def test_wip_limit_warns_on_moves_over_the_limit(project_setup):
    actor, project = project_setup
    Project.objects.filter(pk=project.pk).update(kanban_enabled=True, kanban_wip_limits={"IN_PROGRESS": 1})
    first, second = task_for(actor, project, "First"), task_for(actor, project, "Second")
    moved = move_card(
        actor=actor, task=first, version=first.updated_at.isoformat(), target_status="IN_PROGRESS"
    )
    assert not moved.transition_warnings
    moved = move_card(
        actor=actor, task=second, version=second.updated_at.isoformat(), target_status="IN_PROGRESS"
    )
    assert "over its WIP limit of 1" in " ".join(moved.transition_warnings)
    project.kanban_wip_limits = {"DONE": 3}
    with pytest.raises(ValidationError):
        project.clean()
