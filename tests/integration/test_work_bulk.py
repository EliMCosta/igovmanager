from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.bulk import BULK_SELECTION_LIMIT
from core.models import Role
from tests.support.planning_helpers import plan_execution
from tests.support.work import grant_work_management
from work.models import ProjectStatus, Task, TaskOrigin, TaskStatus
from work.services import (
    claim_task,
    configure_pool_policy,
    create_project,
    create_task,
    transition_project,
)

pytestmark = pytest.mark.django_db


def _messages(response):
    return [(message.level_tag, str(message)) for message in get_messages(response.wsgi_request)]


def _pool(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    for user in (admin, first, second):
        grant_work_management(user, unit=None if user is admin else unit)
    role = first.role_assignments.get(role=Role.GOVERNANCE_MANAGER).role
    configure_pool_policy(actor=admin, unit=unit, required_role=role, self_claim_enabled=True)
    tasks = [
        create_task(actor=admin, title=f"Pool task {index}", unit=unit, required_role=role)
        for index in range(3)
    ]
    return admin, first, second, tasks


def test_bulk_claim_reports_each_refused_row_and_keeps_the_rest(client, unit, user_factory):
    _admin, first, second, tasks = _pool(unit, user_factory)
    claim_task(actor=second, task=tasks[1])
    client.force_login(first)
    next_url = reverse("management:task-list") + "?tab=pools"

    response = client.post(
        reverse("management:task-bulk"),
        {"action": "claim", "ids": [str(task.pk) for task in tasks], "next": next_url},
    )

    assert response.status_code == 302
    assert response["Location"].startswith(next_url)
    assignees = dict(Task.objects.filter(pk__in=[t.pk for t in tasks]).values_list("title", "assignee"))
    assert assignees == {"Pool task 0": first.pk, "Pool task 1": second.pk, "Pool task 2": first.pk}
    notices = _messages(response)
    assert notices[0][0] == "success"
    assert any(level == "error" and "Pool task 1" in text for level, text in notices)


def test_bulk_assign_requires_reason_and_checks_each_task(client, unit, other_unit, user_factory):
    admin, first, _second, tasks = _pool(unit, user_factory)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    grant_work_management(outsider, unit=other_unit)
    client.force_login(admin)
    ids = [str(task.pk) for task in tasks[:2]]

    response = client.post(
        reverse("management:task-bulk"), {"action": "assign", "ids": ids, "assignee": first.pk}
    )
    assert Task.objects.filter(pk__in=ids, assignee__isnull=False).count() == 0
    assert _messages(response)[0][0] == "error"

    response = client.post(
        reverse("management:task-bulk"),
        {"action": "assign", "ids": ids, "assignee": outsider.pk, "justification": "Rebalance the queue"},
    )
    assert Task.objects.filter(pk__in=ids, assignee__isnull=False).count() == 0
    refusals = [text for level, text in _messages(response) if "Pool task" in text]
    assert len(refusals) == 2

    client.post(
        reverse("management:task-bulk"),
        {"action": "assign", "ids": ids, "assignee": first.pk, "justification": "Rebalance the queue"},
    )
    assert set(Task.objects.filter(pk__in=ids).values_list("assignee", flat=True)) == {first.pk}


def test_bulk_error_keeps_the_selection_action_and_person(client, unit, user_factory):
    _admin, first, second, tasks = _pool(unit, user_factory)
    client.force_login(first)
    ids = [str(task.pk) for task in tasks[:2]]

    response = client.post(
        reverse("management:task-bulk"),
        {
            "action": "assign",
            "ids": ids,
            "assignee": second.pk,
            "next": reverse("management:task-list") + "?tab=pools",
        },
        follow=True,
    )

    page = response.content.decode()
    assert "State the reason for this bulk action." in page
    checked = [tag for tag in page.split("<input") if 'name="ids"' in tag and " checked" in tag]
    assert sorted(ids) == sorted(tag.split('value="')[1].split('"')[0] for tag in checked)
    assert '<option value="assign" selected>' in page
    assert f'<option value="{second.pk}" selected>' in page
    # The restored state is shown once.
    assert 'name="ids" value="' + ids[0] + '" form="task-bulk-form" data-bulk-item checked' not in (
        client.get(reverse("management:task-list") + "?tab=pools").content.decode()
    )


def test_bulk_cancel_hides_tasks_the_viewer_cannot_see(client, unit, other_unit, user_factory):
    admin, _first, _second, tasks = _pool(unit, user_factory)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    grant_work_management(manager, unit=other_unit)
    client.force_login(manager)

    response = client.post(
        reverse("management:task-bulk"),
        {"action": "cancel", "ids": [str(tasks[0].pk)], "justification": "No longer needed"},
    )

    tasks[0].refresh_from_db()
    assert tasks[0].status == TaskStatus.TODO
    notices = _messages(response)
    assert len(notices) == 1 and "Pool task 0" not in notices[0][1]

    client.force_login(admin)
    client.post(
        reverse("management:task-bulk"),
        {"action": "cancel", "ids": [str(tasks[0].pk)], "justification": "No longer needed"},
    )
    tasks[0].refresh_from_db()
    assert tasks[0].status == TaskStatus.CANCELLED


def test_bulk_rejects_unknown_actions_and_oversized_selections(client, unit, user_factory):
    admin, _first, _second, tasks = _pool(unit, user_factory)
    client.force_login(admin)
    url = reverse("management:task-bulk")
    assert client.post(url, {"action": "delete", "ids": [str(tasks[0].pk)]}).status_code == 400
    assert client.post(url, {"action": "claim", "ids": ["not-a-uuid"]}).status_code == 400
    too_many = [str(tasks[0].pk)] * (BULK_SELECTION_LIMIT + 1)
    assert client.post(url, {"action": "claim", "ids": too_many}).status_code == 400
    assert client.get(url).status_code == 405
    response = client.post(
        url, {"action": "claim", "ids": [str(tasks[0].pk)], "next": "https://evil.example/"}
    )
    assert response["Location"].startswith(reverse("management:task-list"))


def test_task_list_offers_row_selection_only_in_the_list_view(client, unit, user_factory):
    admin, _first, _second, _tasks = _pool(unit, user_factory)
    client.force_login(admin)
    content = client.get(reverse("management:task-list"), {"tab": "managed"}).content.decode()
    assert 'id="task-bulk-form"' in content
    assert content.count("data-bulk-item") == 3
    assert "js/bulk-select.js" in content
    board = client.get(reverse("management:task-list"), {"tab": "managed", "view": "kanban"}).content.decode()
    assert "task-bulk-form" not in board


def test_bulk_assignees_are_people_who_can_work_the_tasks(client, unit, user_factory):
    admin, first, _second, _tasks = _pool(unit, user_factory)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(admin)
    people = set(client.get(reverse("management:task-list"), {"tab": "managed"}).context["bulk_assignees"])
    assert first in people and reader not in people


def _project_with_tasks(unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(admin)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        code="bulk-1",
        title="Bulk cancellation",
        description="Project with open work.",
        manager=manager,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    plan_execution(project=project)
    transition_project(actor=admin, project=project, target_status=ProjectStatus.ACTIVE)
    tasks = [
        create_task(
            actor=manager,
            project=project,
            unit=unit,
            title=title,
            assignee=manager,
            start_date=today,
            due_date=today + timedelta(days=5),
        )
        for title in ("Draft the plan", "Train the team")
    ]
    return admin, project, tasks


def test_cancelling_a_project_names_open_tasks_unless_asked_to_cancel_them(unit, user_factory):
    admin, project, tasks = _project_with_tasks(unit, user_factory)

    with pytest.raises(ValidationError) as error:
        transition_project(
            actor=admin, project=project, target_status=ProjectStatus.CANCELLED, justification="Descoped"
        )
    assert "Draft the plan" in " ".join(error.value.messages)

    transition_project(
        actor=admin,
        project=project,
        target_status=ProjectStatus.CANCELLED,
        justification="Descoped",
        cancel_open_tasks=True,
    )
    project.refresh_from_db()
    assert project.status == ProjectStatus.CANCELLED
    for task in tasks:
        task.refresh_from_db()
        assert task.status == TaskStatus.CANCELLED
        assert task.activities.filter(metadata__justification="Descoped").exists()


def test_source_managed_tasks_block_bulk_project_cancellation(unit, user_factory):
    admin, project, tasks = _project_with_tasks(unit, user_factory)
    Task.objects.filter(pk=tasks[1].pk).update(
        origin=TaskOrigin.MODULE, source_managed=True, source_key="test:source"
    )

    with pytest.raises(ValidationError, match="Train the team"):
        transition_project(
            actor=admin,
            project=project,
            target_status=ProjectStatus.CANCELLED,
            justification="Descoped",
            cancel_open_tasks=True,
        )
    project.refresh_from_db()
    tasks[0].refresh_from_db()
    assert project.status == ProjectStatus.ACTIVE
    assert tasks[0].status == TaskStatus.TODO


def test_project_settings_offers_to_cancel_open_tasks(client, unit, user_factory):
    admin, project, _tasks = _project_with_tasks(unit, user_factory)
    client.force_login(admin)
    content = client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    assert 'name="cancel_open_tasks"' in content

    client.post(
        reverse("management:project-transition", args=[project.pk, "cancel"]),
        {"justification": "Descoped", "cancel_open_tasks": "1"},
    )
    project.refresh_from_db()
    assert project.status == ProjectStatus.CANCELLED


@pytest.mark.django_db(transaction=True)
def test_a_refused_task_leaves_the_project_and_every_task_unchanged(unit, user_factory, monkeypatch):
    from work import services

    admin, project, tasks = _project_with_tasks(unit, user_factory)
    original = services.transition_task

    def refuse_second(*, task, **kwargs):
        if task.title == "Train the team":
            raise ValidationError("Refused for the test.")
        return original(task=task, **kwargs)

    monkeypatch.setattr(services, "transition_task", refuse_second)
    with pytest.raises(ValidationError, match="Train the team: Refused for the test."):
        transition_project(
            actor=admin,
            project=project,
            target_status=ProjectStatus.CANCELLED,
            justification="Descoped",
            cancel_open_tasks=True,
        )
    project.refresh_from_db()
    assert project.status == ProjectStatus.ACTIVE
    assert set(Task.objects.filter(pk__in=[t.pk for t in tasks]).values_list("status", flat=True)) == {
        TaskStatus.TODO
    }
