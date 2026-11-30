# ruff: noqa: F811

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import ModuleConfiguration
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for as task_for
from tests.support.scrum import act as act
from tests.support.scrum import item_for as item_for
from tests.support.scrum import scrum_setup as scrum_setup
from tests.support.scrum import sprint_for as sprint_for
from work.board_views import move_task
from work.models import SprintItem, Task, TaskDependency
from work.project_services import ProjectConflict, move_card
from work.scrum_services import scrum_action
from work.services import transition_task

pytestmark = pytest.mark.django_db


def board_move(actor, project, item, destination=None, before=None, **overrides):
    item.refresh_from_db()
    allocation = item.sprint_entries.filter(allocated=True).first()
    values = dict(
        source=allocation.sprint_id if allocation else None,
        destination=destination,
        before=before,
        version=(allocation or item).updated_at.isoformat(),
    )
    values.update(overrides)
    return scrum_action(actor=actor, project=project, operation="move", item=item.pk, **values)


def test_task_columns_filters_and_independent_loading(project_setup, client):
    actor, project = project_setup
    tasks = [
        Task(
            project=project,
            assignee=actor,
            title=f"Task {i}",
            created_by=actor,
            priority="HIGH" if i == 22 else "NORMAL",
        )
        for i in range(23)
    ]
    Task.objects.bulk_create(tasks)
    done = task_for(actor, project, "Finished")
    transition_task(actor=actor, task=done, action="done")
    client.force_login(actor)
    url = reverse("management:task-list")
    response = client.get(url, {"view": "kanban"})
    assert response.status_code == 200
    columns = {c["id"]: c for c in response.context["columns"]}
    assert columns["TODO"]["total"] == 23
    assert len(columns["TODO"]["cards"]) == 20
    assert columns["TODO"]["cards"][0].priority == "HIGH"
    assert columns["DONE"]["total"] == 1
    response = client.get(url, {"view": "kanban", "page_todo": 2})
    columns = {c["id"]: c for c in response.context["columns"]}
    assert len(columns["TODO"]["cards"]) == 23
    assert len(columns["DONE"]["cards"]) == 1
    assert not columns["TODO"]["more_url"]
    response = client.get(url, {"view": "kanban", "q": "Finished", "status": "DONE"})
    assert sum(c["total"] for c in response.context["columns"]) == 1
    # The board is remembered for the session, so the list is asked for by name.
    response = client.get(url, {"view": "list"})
    assert not response.context["board_view"]
    assert done.pk not in [t.pk for t in response.context["page"]]


def test_task_columns_hide_old_terminal_cards_with_view_all_link(project_setup, client):
    actor, project = project_setup
    recent = task_for(actor, project, "Recently done")
    old = task_for(actor, project, "Done long ago")
    transition_task(actor=actor, task=recent, action="done")
    transition_task(actor=actor, task=old, action="done")
    Task.objects.filter(pk=old.pk).update(closed_at=timezone.now() - timedelta(days=20))
    client.force_login(actor)
    url = reverse("management:task-list")
    response = client.get(url, {"view": "kanban"})
    columns = {c["id"]: c for c in response.context["columns"]}
    assert columns["DONE"]["total"] == 1
    assert [card.pk for card in columns["DONE"]["cards"]] == [recent.pk]
    assert "status=DONE" in columns["DONE"]["view_all_url"]
    assert "view=list" in columns["DONE"]["view_all_url"]
    assert not columns["TODO"]["view_all_url"]
    all_done = client.get(columns["DONE"]["view_all_url"])
    assert not all_done.context["board_view"]
    assert {task.pk for task in all_done.context["page"]} == {recent.pk, old.pk}
    assert b"Done long ago" in all_done.content


def test_task_columns_use_board_position_only_when_filtered_to_one_project(project_setup, client):
    from work.services import create_project

    actor, project = project_setup
    today = timezone.localdate()
    other_project = create_project(
        actor=actor,
        code="PRJ-OTHER",
        title="Other project",
        description="Test",
        manager=actor,
        planned_start=today - timedelta(days=30),
        planned_end=today + timedelta(days=180),
        approach="TRADITIONAL",
        kanban_enabled=True,
    )
    high = task_for(actor, project, "High", priority="HIGH")
    normal = task_for(actor, project, "Normal", priority="NORMAL")
    move_card(actor=actor, task=normal, version=normal.updated_at.isoformat(), before=high.pk)
    client.force_login(actor)
    url = reverse("management:task-list")
    filtered = client.get(url, {"view": "kanban", "project": str(project.pk)})
    columns = {c["id"]: c for c in filtered.context["columns"]}
    assert [card.pk for card in columns["TODO"]["cards"]] == [normal.pk, high.pk]
    multi = client.get(url, {"view": "kanban", "project": [str(project.pk), str(other_project.pk)]})
    columns = {c["id"]: c for c in multi.context["columns"]}
    assert [card.pk for card in columns["TODO"]["cards"]] == [high.pk, normal.pk]
    unfiltered = client.get(url, {"view": "kanban"})
    columns = {c["id"]: c for c in unfiltered.context["columns"]}
    assert [card.pk for card in columns["TODO"]["cards"]] == [high.pk, normal.pk]


def test_task_board_standalone_transition_and_stale_version(project_setup, client):
    actor, _ = project_setup
    task = task_for(actor, None, "Standalone")
    original_order = task.board_position
    client.force_login(actor)
    url = reverse("management:task-board-move", args=[task.pk])
    payload = {"version": task.updated_at.isoformat(), "action": "start"}
    response = client.post(url, payload, HTTP_X_BOARD_REQUEST="1")
    assert response.status_code == 200
    task.refresh_from_db()
    assert task.status == "IN_PROGRESS"
    assert task.board_position == original_order
    assert client.post(url, payload, HTTP_X_BOARD_REQUEST="1").status_code == 409
    payload.update(version=task.updated_at.isoformat(), action="wait")
    assert client.post(url, payload, HTTP_X_BOARD_REQUEST="1").status_code == 400
    payload["justification"] = "Waiting for reply"
    assert client.post(url, payload, HTTP_X_BOARD_REQUEST="1").status_code == 200
    task.refresh_from_db()
    assert task.status == "WAITING"


def test_task_board_rejects_dependency_source_and_disabled_module(project_setup, client):
    actor, project = project_setup
    from tests.support.task_workflow import policy

    policy(actor, project, require_dependencies=True)
    predecessor = task_for(actor, project, "Dependency")
    task = task_for(actor, project, "Dependent")
    TaskDependency.objects.create(
        predecessor=predecessor, successor=task, dependency_type="FS", created_by=actor
    )
    with pytest.raises(ValidationError):
        move_task(actor=actor, task=task, version=task.updated_at.isoformat(), action="start")
    task = task_for(actor, None, "Source")
    Task.objects.filter(pk=task.pk).update(source_managed=True)
    task.refresh_from_db()
    with pytest.raises(ValidationError):
        move_task(actor=actor, task=task, version=task.updated_at.isoformat(), action="done")
    client.force_login(actor)
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    assert client.post(reverse("management:task-board-move", args=[task.pk]), {}).status_code == 403


def test_task_board_permissions_and_scope(project_setup, client, user_factory, unit, other_unit):
    actor, _ = project_setup
    outsider = user_factory()
    task = task_for(actor, None, "Private")
    client.force_login(outsider)
    url = reverse("management:task-board-move", args=[task.pk])
    assert client.post(url, {"version": task.updated_at.isoformat(), "action": "start"}).status_code in {
        403,
        404,
    }
    client.force_login(actor)
    Task.objects.filter(pk=task.pk).update(unit=other_unit)
    client.post(reverse("management:unit-scope-select"), {"unit": str(unit.pk)})
    response = client.get(reverse("management:task-list"), {"view": "kanban"})
    assert sum(c["total"] for c in response.context["columns"]) == 1
    personal = client.get(reverse("management:task-list"), {"view": "kanban", "personal_unit": str(unit.pk)})
    assert sum(c["total"] for c in personal.context["columns"]) == 0
    assert client.post(url, {"version": task.updated_at.isoformat(), "action": "start"}).status_code == 302


def test_scrum_board_transfer_order_and_history(scrum_setup, client):
    actor, project = scrum_setup
    first, second = item_for(actor, project, "First"), item_for(actor, project, "Second")
    sprint, target = sprint_for(actor, project), sprint_for(actor, project, "Sprint 2")
    board_move(actor, project, second, before=first.pk)
    assert list(project.backlog_items.values_list("pk", flat=True)) == [second.pk, first.pk]
    board_move(actor, project, first, sprint.pk)
    board_move(actor, project, second, target.pk)
    board_move(actor, project, first, target.pk, before=second.pk)
    previous = SprintItem.objects.get(item=first, sprint=sprint)
    assert not previous.allocated
    assert previous.result["outcome"] == "REMOVED"
    assert list(target.items.filter(allocated=True).values_list("item_id", flat=True)) == [
        first.pk,
        second.pk,
    ]
    board_move(actor, project, first)
    assert not first.sprint_entries.filter(allocated=True).exists()
    client.force_login(actor)
    response = client.get(
        reverse("management:project-workspace", args=[project.pk, "backlog"]), {"view": "kanban"}
    )
    assert response.status_code == 200
    assert b'data-work-board="scrum"' in response.content
    assert response.context["columns"][0]["cards"][0].pk == first.pk


def test_scrum_move_endpoint_requires_origin_and_returns_json(scrum_setup, client):
    actor, project = scrum_setup
    item, sprint = item_for(actor, project), sprint_for(actor, project)
    client.force_login(actor)
    url = reverse("management:project-scrum-action", args=[project.pk])
    payload = {
        "operation": "move",
        "item": item.pk,
        "destination": sprint.pk,
        "before": "",
        "source": "",
        "version": item.updated_at.isoformat(),
    }
    response = client.post(url, payload, HTTP_X_BOARD_REQUEST="1")
    assert response.status_code == 200, response.content
    assert item.sprint_entries.filter(sprint=sprint, allocated=True).exists()
    assert client.post(url, payload, HTTP_X_BOARD_REQUEST="1").status_code == 409
    del payload["source"]
    assert client.post(url, payload, HTTP_X_BOARD_REQUEST="1").status_code == 400


def test_scrum_transfer_rolls_back_on_invalid_reference_or_closed_target(scrum_setup):
    actor, project = scrum_setup
    item, other = item_for(actor, project), item_for(actor, project, "Other")
    source, target = sprint_for(actor, project), sprint_for(actor, project, "Target")
    board_move(actor, project, item, source.pk)
    with pytest.raises(ValidationError, match="destination position"):
        board_move(actor, project, item, target.pk, before=other.pk)
    entry = item.sprint_entries.get(allocated=True)
    assert entry.sprint_id == source.pk
    assert not entry.result
    assert not target.items.exists()
    act(actor, project, "cancel", sprint=target.pk, justification="Cancelled")
    with pytest.raises(ValidationError, match="consultation"):
        board_move(actor, project, item, target.pk)
    assert item.sprint_entries.get(allocated=True).sprint_id == source.pk
    with pytest.raises(ProjectConflict):
        board_move(actor, project, item, source=None)


def test_scrum_board_active_first_and_completed_allocations(scrum_setup, client):
    actor, project = scrum_setup
    item = item_for(actor, project)
    planned = sprint_for(actor, project, "Planned")
    active = sprint_for(actor, project, "Active")
    closed = sprint_for(actor, project, "Cancelled")
    act(actor, project, "cancel", sprint=closed.pk, justification="Cancelled")
    board_move(actor, project, item, active.pk)
    act(actor, project, "complete", item=item.pk)
    act(actor, project, "start", sprint=active.pk)
    client.force_login(actor)
    url = reverse("management:project-workspace", args=[project.pk, "backlog"])
    response = client.get(url, {"view": "kanban"})
    columns = response.context["columns"]
    assert [c["id"] for c in columns] == ["", str(active.pk), str(planned.pk)]
    assert not columns[0]["cards"]
    assert columns[1]["cards"][0].state == "DONE"
    with pytest.raises(ValidationError, match="pending item"):
        board_move(actor, project, item, planned.pk)
    assert item.sprint_entries.get(allocated=True).sprint_id == active.pk


def test_scrum_card_move_leaves_unaffected_cards_untouched(scrum_setup):
    actor, project = scrum_setup
    first, second, third = (item_for(actor, project, title) for title in ("First", "Second", "Third"))
    first.refresh_from_db()
    version = first.updated_at
    board_move(actor, project, third, before=second.pk)
    first.refresh_from_db()
    assert first.updated_at == version
    assert list(project.backlog_items.values_list("pk", flat=True)) == [first.pk, third.pk, second.pk]
