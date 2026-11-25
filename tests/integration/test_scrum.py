from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from tests.support.client import without_analysis_html
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for as task_for
from tests.support.scrum import act as act
from tests.support.scrum import item_for as item_for
from tests.support.scrum import scrum_setup as _fixture_scrum_setup
from tests.support.scrum import sprint_for as sprint_for
from work.models import BacklogItem, ProjectMember, Sprint, SprintItem
from work.project_services import ProjectConflict
from work.scrum_services import save_scrum, scrum_data, sprint_report, velocity
from work.services import transition_task, update_project, update_task

scrum_setup = _fixture_scrum_setup

pytestmark = pytest.mark.django_db


def test_optional_activation_and_history(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    sprint = sprint_for(actor, project)
    act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError, match="active sprint"):
        update_project(actor=actor, project=project, scrum_enabled=False)
    act(actor, project, "cancel", sprint=sprint.pk, justification="Replanning")
    project = update_project(actor=actor, project=project, scrum_enabled=False)
    assert project.scrum_visible
    with pytest.raises(ValidationError, match="Enable"):
        act(actor, project, "archive", item=item.pk)
    project = update_project(
        actor=actor, project=project, approach="TRADITIONAL", manager_role="PROJECT_MANAGER"
    )
    assert scrum_data(project, actor)["backlog"][0]["title"] == item.title
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, scrum_enabled=True)
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    act(actor, project, "archive", item=item.pk)
    act(actor, project, "reopen", item=item.pk)
    assert BacklogItem.objects.get(pk=item.pk).state == "PENDING"


def test_approach_requires_separate_deactivation(scrum_setup):
    actor, project = scrum_setup
    with pytest.raises(ValidationError, match="Disable"):
        update_project(
            actor=actor,
            project=project,
            approach="TRADITIONAL",
            manager_role="PROJECT_MANAGER",
            scrum_enabled=False,
        )


def test_sprint_lifecycle_and_snapshots(scrum_setup):
    actor, project = scrum_setup
    first, second = item_for(actor, project, "First"), item_for(actor, project, "Second")
    sprint = sprint_for(actor, project)
    for item in [first, second]:
        act(actor, project, "allocate", sprint=sprint.pk, item=item.pk)
    act(actor, project, "start", sprint=sprint.pk)
    act(actor, project, "complete", item=first.pk)
    act(actor, project, "close", sprint=sprint.pk)
    entries = list(sprint.items.order_by("position"))
    assert [e.result["outcome"] for e in entries] == ["DONE", "RETURNED"]
    assert not sprint.items.filter(allocated=True).exists()
    assert list(project.backlog_items.values_list("pk", flat=True)) == [first.pk, second.pk]
    act(actor, project, "reopen", item=first.pk)
    save_scrum(actor=actor, project=project, kind="backlog", pk=first.pk, values={"title": "Changed"})
    entries[0].refresh_from_db()
    assert entries[0].result["title"] == "First"
    assert entries[0].result["state"] == "DONE"
    with pytest.raises(ValidationError):
        act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError):
        save_scrum(actor=actor, project=project, kind="sprints", pk=sprint.pk, values={"title": "Changed"})
    another = sprint_for(actor, project, "Sprint 2")
    act(actor, project, "allocate", sprint=another.pk, item=second.pk)
    assert project.activities.filter(event_type="SCRUM_ACTION").exists()


def test_task_link_and_explicit_completion(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    other = item_for(actor, project, "Other")
    task = task_for(actor, project, "Execute")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    act(actor, project, "link_task", item=other.pk, task=task.pk)
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    with pytest.raises(ValidationError, match="open tasks"):
        act(actor, project, "complete", item=item.pk)
    with pytest.raises(ValidationError, match="same"):
        update_task(actor=actor, task=task, project=None)
    task = transition_task(actor=actor, task=task, action="start")
    task = transition_task(actor=actor, task=task, action="done")
    item.refresh_from_db()
    assert item.state == "PENDING"
    act(actor, project, "complete", item=item.pk)
    act(actor, project, "reopen", item=item.pk)
    destination = project.tasks.get(title="Main delivery")
    act(actor, project, "unlink_task", item=item.pk, task=task.pk, destination_parent=destination.pk)
    task.refresh_from_db()
    assert task.parent_id == destination.pk


def test_cancelled_tasks_not_automatic_completion(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Cancelled")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    transition_task(actor=actor, task=task, action="cancel", justification="Not needed")
    item.refresh_from_db()
    assert item.state == "PENDING"


def test_validation_and_ordering(scrum_setup):
    actor, project = scrum_setup
    a, b = item_for(actor, project, "A"), item_for(actor, project, "B")
    act(actor, project, "order_backlog", item=b.pk, direction="up")
    assert list(project.backlog_items.values_list("pk", flat=True)) == [b.pk, a.pk]
    s, other = sprint_for(actor, project), sprint_for(actor, project, "Other")
    act(actor, project, "allocate", sprint=s.pk, item=a.pk)
    with pytest.raises(ProjectConflict):
        act(actor, project, "allocate", sprint=other.pk, item=a.pk)
    act(actor, project, "allocate", sprint=s.pk, item=b.pk)
    act(actor, project, "order_sprint", sprint=s.pk, item=b.pk, direction="up")
    assert list(s.items.values_list("item_id", flat=True)) == [b.pk, a.pk]
    act(actor, project, "start", sprint=s.pk)
    with pytest.raises(ProjectConflict):
        act(actor, project, "start", sprint=other.pk)
    with pytest.raises(ValidationError):
        act(actor, project, "cancel", sprint=s.pk)
    with pytest.raises(ValidationError):
        act(actor, project, "archive", item=a.pk)
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, planned_end=project.planned_start)
    with pytest.raises(ValidationError):
        sprint_for(
            actor, project, end_date=project.planned_start.replace(year=project.planned_start.year - 1)
        )
    empty = sprint_for(actor, project, goal="")
    with pytest.raises(ValidationError, match="sprint goal"):
        act(actor, project, "start", sprint=empty.pk)


def test_permissions_and_restricted_tasks(scrum_setup, user_factory, client):
    actor, project = scrum_setup
    viewer = user_factory(role=actor.role_assignments.first().role)
    ProjectMember.objects.create(project=project, user=viewer, added_by=actor)
    item = item_for(actor, project)
    task = task_for(actor, project, "Restricted")
    act(actor, project, "link_task", item=item.pk, task=task.pk)
    assert scrum_data(project, viewer)["backlog"][0]["id"] == str(item.pk)
    with pytest.raises(PermissionDenied):
        act(viewer, project, "archive", item=item.pk)
    outsider = user_factory(role=actor.role_assignments.first().role)
    with pytest.raises(PermissionDenied):
        scrum_data(project, outsider)
    # Source policy can restrict a task even for a project manager.
    task.refresh_from_db()
    task.assignee = viewer
    task.source_managed = True
    task.source_type = "unavailable.source"
    task.save()
    assert scrum_data(project, actor)["backlog"][0]["tasks"] == []
    client.force_login(actor)
    response = client.get(reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk]))
    assert response.status_code == 200
    assert "Restricted" not in without_analysis_html(response.content.decode())


def test_api_and_html(scrum_setup, client):
    actor, project = scrum_setup
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.post(base + "scrum/backlog/", {"title": "API"}, content_type="application/json")
    assert response.status_code == 201, response.content
    item_id = response.json()["id"]
    response = client.patch(
        base + f"scrum/backlog/{item_id}/", {"description": "Edited"}, content_type="application/json"
    )
    assert response.status_code == 200
    response = client.post(
        base + "scrum/actions/", {"operation": "archive", "item": item_id}, content_type="application/json"
    )
    assert response.status_code == 200
    assert response.json()["backlog"][0]["state"] == "ARCHIVED"
    assert client.delete(base + f"scrum/backlog/{item_id}/").status_code == 405
    assert client.get(base + "scrum/backlog/" + "-" * 36 + "/").status_code == 400
    for tab in ["backlog", "sprints"]:
        assert client.get(reverse("management:project-workspace", args=[project.pk, tab])).status_code == 200
        assert (
            client.get(reverse("management:project-scrum-create", args=[project.pk, tab])).status_code == 200
        )
    sprint = sprint_for(actor, project)
    assert (
        client.get(
            reverse("management:project-scrum-detail", args=[project.pk, "sprints", sprint.pk])
        ).status_code
        == 200
    )
    update_project(actor=actor, project=project, scrum_enabled=False)
    response = client.post(base + "scrum/backlog/", {"title": "Blocked"}, content_type="application/json")
    assert response.status_code == 400
    response = client.get(reverse("management:project-workspace", args=[project.pk, "backlog"]))
    assert "read-only" in without_analysis_html(response.content.decode())
    assert "Create Delivery" not in without_analysis_html(response.content.decode())


@pytest.mark.parametrize("operation", [["allocate"], {"action": "allocate"}])
def test_scrum_actions_reject_non_string_operation(scrum_setup, client, operation):
    actor, project = scrum_setup
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk]) + "scrum/actions/"
    response = client.post(url, {"operation": operation}, content_type="application/json")
    assert response.status_code == 400
    assert "operation" in response.json()["error"]["detail"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["start", "allocate"])
def test_concurrent_sprints(scrum_setup, operation):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent locking requires PostgreSQL")
    actor, project = scrum_setup
    a, b = sprint_for(actor, project), sprint_for(actor, project, "Other")
    item = item_for(actor, project)
    barrier = Barrier(2)

    def execute(sprint):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            act(
                actor,
                project,
                operation,
                sprint=sprint.pk,
                **({"item": item.pk} if operation == "allocate" else {}),
            )
            return "ok"
        except ProjectConflict:
            return "conflict"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, [a, b]))
    assert sorted(results) == ["conflict", "ok"]
    if operation == "start":
        assert Sprint.objects.filter(project=project, state="ACTIVE").count() == 1
    else:
        assert SprintItem.objects.filter(item=item, allocated=True).count() == 1


def test_existing_projects_default_and_api_activation(project_setup, client):  # noqa: F811
    actor, project = project_setup
    assert not project.scrum_enabled
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk])
    assert client.patch(url, {"scrum_enabled": True}, content_type="application/json").status_code == 400
    assert (
        client.get(reverse("management:project-workspace", args=[project.pk, "backlog"])).status_code == 404
    )
    response = client.patch(
        url,
        {"approach": "SCRUM", "manager_role": "TECHNICAL_LEAD", "scrum_enabled": True},
        content_type="application/json",
    )
    assert response.status_code == 200
    assert response.json()["scrum_enabled"] is True


def test_remove_and_reallocate_preserve_order(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    sprint = sprint_for(actor, project)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    act(actor, project, "remove", item=item.pk, sprint=sprint.pk)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    assert sprint.items.filter(allocated=True).count() == 1
    assert sprint.items.get().result == {}


def test_cross_project_links_rejected(scrum_setup):
    from django.http import Http404

    from work.services import create_project

    actor, project = scrum_setup
    item = item_for(actor, project)
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Other project",
        description="Other project",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    task = task_for(actor, other, "Task from another project")
    with pytest.raises(Http404):
        act(actor, project, "link_task", item=item.pk, task=task.pk)
    task.refresh_from_db()
    assert task.parent.project_id == other.pk


def test_disabled_task_module_blocks_link_actions(scrum_setup, client):
    from core.models import ModuleConfiguration

    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Task")
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    client.force_login(actor)
    payload = {"operation": "link_task", "item": str(item.pk), "task": str(task.pk)}
    assert (
        client.post(
            reverse("project-detail", args=[project.pk]) + "scrum/actions/",
            payload,
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(reverse("management:project-scrum-action", args=[project.pk]), payload).status_code == 403
    )
    body = without_analysis_html(
        client.get(
            reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk])
        ).content.decode()
    )
    assert "Move existing task to this delivery" not in body


def test_closed_sprint_api_reads_and_rejects_edits(scrum_setup, client):
    actor, project = scrum_setup
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.post(
        base + "scrum/sprints/",
        {
            "title": "API Sprint",
            "goal": "Goal",
            "start_date": project.planned_start.isoformat(),
            "end_date": project.planned_end.isoformat(),
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    sprint = response.json()["id"]
    assert client.get(base + f"scrum/sprints/{sprint}/").status_code == 200
    for operation in ["start", "close"]:
        response = client.post(
            base + "scrum/actions/",
            {"operation": operation, "sprint": sprint},
            content_type="application/json",
        )
        assert response.status_code == 200
    assert (
        client.patch(
            base + f"scrum/sprints/{sprint}/", {"title": "Change"}, content_type="application/json"
        ).status_code
        == 400
    )


def test_project_cannot_end_with_active_sprint(scrum_setup):
    from work.services import transition_project

    actor, project = scrum_setup
    sprint = sprint_for(actor, project)
    act(actor, project, "start", sprint=sprint.pk)
    with pytest.raises(ValidationError, match="active sprint"):
        transition_project(actor=actor, project=project, target_status="COMPLETED")
    act(actor, project, "close", sprint=sprint.pk)
    project = transition_project(actor=actor, project=project, target_status="COMPLETED")
    with pytest.raises(ValidationError, match="only allow consultation"):
        item_for(actor, project)


def test_delivery_identity_and_refinement(scrum_setup, client):
    from work.models import Task
    from work.services import create_task

    actor, project = scrum_setup
    item = item_for(actor, project, "Single delivery")
    assert item.delivery.structure_type == "PACKAGE"
    assert item.delivery.project_id == project.pk
    assert Task.objects.filter(project=project, title=item.title).count() == 1
    task = create_task(actor=actor, project=project, title="Refine", assignee=actor, parent=item.delivery)
    subtask = create_task(actor=actor, project=project, title="Detail", assignee=actor, parent=task)
    assert set(item.tasks.values_list("pk", flat=True)) == {task.pk, subtask.pk}
    update_task(actor=actor, task=item.delivery, title="Expected outcome")
    item.refresh_from_db()
    assert item.title == "Expected outcome"
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk]) + f"scrum/backlog/{item.pk}/"
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["delivery_id"] == str(item.delivery_id)
    assert response.json()["title"] == "Expected outcome"
    response = client.get(reverse("management:project-workspace", args=[project.pk, "backlog"]))
    assert "Expected outcome" in without_analysis_html(response.content.decode())
    assert "Refine" not in without_analysis_html(response.content.decode())


def test_add_existing_delivery_and_reject_invalid_identity(scrum_setup):
    actor, project = scrum_setup
    delivery = task_for(actor, project, "Existing", structure_type="PACKAGE")
    item = save_scrum(actor=actor, project=project, kind="backlog", values={"delivery_id": delivery.pk})
    assert item.delivery_id == delivery.pk
    with pytest.raises(ProjectConflict, match="already belongs"):
        save_scrum(actor=actor, project=project, kind="backlog", values={"delivery_id": delivery.pk})
    with pytest.raises(ValidationError, match="remain"):
        update_task(
            actor=actor,
            task=delivery,
            structure_type="ACTIVITY",
            parent=project.tasks.get(title="Main delivery"),
        )
    with pytest.raises(ValidationError):
        save_scrum(
            actor=actor,
            project=project,
            kind="backlog",
            values={"delivery_id": delivery.pk, "title": "Duplicate"},
        )


@pytest.mark.parametrize("scrum_disabled", [False, True])
def test_acceptance_guards_descendants_and_content(scrum_setup, scrum_disabled):
    from work.services import create_task

    actor, project = scrum_setup
    item = item_for(actor, project)
    task = task_for(actor, project, "Execute", parent=item.delivery)
    transition_task(actor=actor, task=task, action="start")
    transition_task(actor=actor, task=task, action="done")
    item.refresh_from_db()
    assert item.delivery.status == "DONE"
    assert item.state == "PENDING"
    update_task(actor=actor, task=item.delivery, description="Ready for acceptance")
    act(actor, project, "complete", item=item.pk)
    if scrum_disabled:
        project = update_project(actor=actor, project=project, scrum_enabled=False)
    with pytest.raises(ValidationError, match="Reopen"):
        transition_task(actor=actor, task=task, action="reopen", justification="New work")
    with pytest.raises(ValidationError, match="Reopen"):
        create_task(actor=actor, project=project, title="New work", assignee=actor, parent=item.delivery)
    with pytest.raises(ValidationError, match="Reopen"):
        update_task(actor=actor, task=item.delivery, title="Change after acceptance")
    if scrum_disabled:
        project = update_project(actor=actor, project=project, scrum_enabled=True)
    act(actor, project, "reopen", item=item.pk)
    new = create_task(actor=actor, project=project, title="New work", assignee=actor, parent=item.delivery)
    assert item.tasks.filter(pk=new.pk).exists()
    with pytest.raises(ValidationError, match="open tasks"):
        act(actor, project, "complete", item=item.pk)


@pytest.mark.parametrize("parent_first", [True, False])
def test_overlapping_sprint_allocations_rejected(scrum_setup, parent_first):
    actor, project = scrum_setup
    parent = item_for(actor, project, "Larger delivery")
    child = item_for(actor, project, "Smaller delivery")
    update_task(actor=actor, task=child.delivery, parent=parent.delivery)
    first, second = (parent, child) if parent_first else (child, parent)
    sprint = sprint_for(actor, project)
    other = sprint_for(actor, project, "Other")
    act(actor, project, "allocate", item=first.pk, sprint=sprint.pk)
    for target in (sprint, other):
        with pytest.raises(ProjectConflict, match="ancestral or descending"):
            act(actor, project, "allocate", item=second.pk, sprint=target.pk)


def test_reparenting_cannot_introduce_allocation_overlap(scrum_setup):
    actor, project = scrum_setup
    first, second = item_for(actor, project, "A"), item_for(actor, project, "B")
    sprint = sprint_for(actor, project)
    for item in (first, second):
        act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    with pytest.raises(ValidationError, match="ancestral or descending"):
        update_task(actor=actor, task=second.delivery, parent=first.delivery)
    second.delivery.refresh_from_db()
    assert second.delivery.parent_id is None


def test_operational_lists_exclude_packages_and_milestones(scrum_setup, client):
    from work.services import emit_deadline_alerts

    actor, project = scrum_setup
    item = item_for(actor, project, "Package hidden from the queue")
    task = task_for(actor, project, "Executable work")
    milestone = task_for(
        actor,
        project,
        "Project milestone",
        structure_type="MILESTONE",
        due_date=project.planned_start,
        start_date=project.planned_start,
    )
    client.force_login(actor)
    for tab in ("mine", "managed", "following", "pools", "operation"):
        response = client.get(reverse("management:task-list"), {"tab": tab})
        ids = {t.pk for t in response.context["page"]}
        assert item.delivery_id not in ids and milestone.pk not in ids
        assert response.context["counters"]["open"] == len(ids)
    response = client.get(reverse("task-list"))
    data = response.json()
    rows = data["results"] if isinstance(data, dict) else data
    assert {t["id"] for t in rows} == {str(task.pk)}
    assert client.get(reverse("task-detail", args=[item.delivery_id])).status_code == 200
    from django.utils import timezone

    from work.models import Task

    Task.objects.filter(pk__in=[item.delivery_id, milestone.pk]).update(due_date=timezone.localdate())
    assert emit_deadline_alerts()["sent"] == 0


def test_task_create_in_delivery_context_and_generic_type_guard(scrum_setup, client):
    actor, project = scrum_setup
    item = item_for(actor, project)
    client.force_login(actor)
    url = reverse("management:project-task-create", args=[project.pk]) + f"?parent={item.delivery_id}"
    payload = {
        "title": "Created in context",
        "assignee": actor.pk,
        "structure_type": "ACTIVITY",
        "priority": "NORMAL",
        "kind": "EXECUTE",
        "position": 0,
    }
    assert client.post(url, payload).status_code == 302
    assert item.tasks.filter(title=payload["title"]).exists()
    payload.update(title="Improper package", structure_type="PACKAGE", project=str(project.pk))
    response = client.post(reverse("management:task-create"), payload)
    assert response.status_code == 200
    assert "structure_type" in response.context["form"].errors


def test_existing_delivery_form(scrum_setup, client):
    actor, project = scrum_setup
    delivery = task_for(actor, project, "Delivery outside the backlog", structure_type="PACKAGE")
    client.force_login(actor)
    url = reverse("management:project-scrum-create", args=[project.pk, "backlog"]) + "?existing=1"
    assert client.post(url, {"delivery_id": str(delivery.pk)}).status_code == 302
    assert project.backlog_items.get().delivery_id == delivery.pk


@pytest.mark.parametrize("historical", [False, True])
def test_restricted_deliveries_hidden_across_scrum_views(scrum_setup, client, user_factory, historical):
    actor, project = scrum_setup
    item = item_for(actor, project, "Confidential delivery")
    sprint = sprint_for(actor, project)
    act(actor, project, "allocate", item=item.pk, sprint=sprint.pk)
    if historical:
        act(actor, project, "remove", item=item.pk, sprint=sprint.pk)
    item.delivery.assignee = user_factory()
    item.delivery.source_managed = True
    item.delivery.source_type = "unavailable.source"
    item.delivery.save()
    client.force_login(actor)
    base = reverse("project-detail", args=[project.pk])
    response = client.get(base + "scrum/")
    assert response.status_code == 200
    assert response.json()["backlog"] == []
    assert response.json()["sprints"][0]["items"] == []
    for url in (
        reverse("management:project-workspace", args=[project.pk, "backlog"]),
        reverse("management:project-workspace", args=[project.pk, "backlog"]) + "?view=kanban",
        reverse("management:project-scrum-detail", args=[project.pk, "sprints", sprint.pk]),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert item.title not in without_analysis_html(response.content.decode())
    for url in (
        base + f"scrum/backlog/{item.pk}/",
        reverse("management:project-scrum-detail", args=[project.pk, "backlog", item.pk]),
        reverse("management:project-scrum-edit", args=[project.pk, "backlog", item.pk]),
    ):
        assert client.get(url).status_code == 403
    assert (
        client.patch(base + f"scrum/backlog/{item.pk}/", {}, content_type="application/json").status_code
        == 403
    )
    for operation in ("complete", "archive", "order_backlog", "allocate", "remove", "order_sprint"):
        response = client.post(
            base + "scrum/actions/",
            {"operation": operation, "item": str(item.pk), "sprint": str(sprint.pk), "direction": "up"},
            content_type="application/json",
        )
        assert response.status_code == 403
    item.refresh_from_db()
    assert item.state == "PENDING"


@pytest.mark.parametrize("scrum_disabled", [False, True])
def test_accepted_delivery_cannot_lose_descendants_to_another_project(scrum_setup, scrum_disabled):
    from work.services import create_project

    actor, project = scrum_setup
    item = item_for(actor, project)
    child = task_for(actor, project, "Child package", structure_type="PACKAGE", parent=item.delivery)
    act(actor, project, "complete", item=item.pk)
    if scrum_disabled:
        project = update_project(actor=actor, project=project, scrum_enabled=False)
    other = create_project(
        actor=actor,
        code="OTHER",
        title="Other project",
        description="Other project",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    with pytest.raises(ValidationError, match="Reopen"):
        update_task(actor=actor, task=child, project=other, parent=None)
    child.refresh_from_db()
    assert child.parent_id == item.delivery_id
    assert child.project_id == project.pk
    if scrum_disabled:
        project = update_project(actor=actor, project=project, scrum_enabled=True)
    act(actor, project, "reopen", item=item.pk)
    child = update_task(actor=actor, task=child, project=other, parent=None)
    assert child.project_id == other.pk


def test_hidden_scrum_data_is_not_served(project_setup):  # noqa: F811
    actor, project = project_setup
    assert not project.scrum_visible
    with pytest.raises(Http404):
        scrum_data(project, actor)


def test_open_milestone_blocks_item_completion(scrum_setup):
    actor, project = scrum_setup
    item = item_for(actor, project)
    day = timezone.localdate()
    task_for(
        actor, project, "Gate", structure_type="MILESTONE", parent=item.delivery, start_date=day, due_date=day
    )
    with pytest.raises(ValidationError, match="open tasks"):
        act(actor, project, "complete", item=item.pk)


def test_story_points_drive_burndown_and_velocity(scrum_setup):
    actor, project = scrum_setup
    small = save_scrum(
        actor=actor, project=project, kind="backlog", values={"title": "Small", "story_points": 3}
    )
    large = save_scrum(
        actor=actor, project=project, kind="backlog", values={"title": "Large", "story_points": 5}
    )
    sprint = sprint_for(actor, project, capacity_points=6)
    for item in (small, large):
        act(actor, project, "allocate", sprint=sprint.pk, item=item.pk)
    act(actor, project, "start", sprint=sprint.pk)
    act(actor, project, "complete", item=small.pk)
    sprint.refresh_from_db()
    report = sprint_report(sprint, actor)
    assert (report["committed"], report["completed"], report["capacity"]) == (8, 3, 6)
    today = next(day for day in report["burndown"] if day["date"] == timezone.localdate())
    assert today["remaining"] == 5 and report["burndown"][0]["ideal"] == 8
    assert report["burndown"][-1]["ideal"] == 0
    act(actor, project, "close", sprint=sprint.pk)
    sprint.refresh_from_db()
    assert sprint_report(sprint, actor)["completed"] == 3  # from the closing snapshot
    assert velocity(project, actor)["average"] == 3
    assert scrum_data(project, actor)["average_velocity"] == 3


def test_sprint_burndown_keeps_late_completion_off_the_planned_end_date(scrum_setup, monkeypatch):
    actor, project = scrum_setup
    today = timezone.localdate()
    item = save_scrum(
        actor=actor, project=project, kind="backlog", values={"title": "Late item", "story_points": 5}
    )
    sprint = sprint_for(
        actor, project, start_date=today - timedelta(days=8), end_date=today - timedelta(days=2)
    )
    act(actor, project, "allocate", sprint=sprint.pk, item=item.pk)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "localdate", lambda *args, **kwargs: sprint.start_date)
        act(actor, project, "start", sprint=sprint.pk)
    act(actor, project, "complete", item=item.pk)

    for state in ("ACTIVE", "CLOSED"):
        if state == "CLOSED":
            act(actor, project, "close", sprint=sprint.pk)
        sprint.refresh_from_db()
        report = sprint_report(sprint, actor)
        assert sprint.state == state
        assert report["completed"] == 5
        assert report["burndown"][-1] == {"date": sprint.end_date, "ideal": 0, "remaining": 5}


def test_start_is_disabled_while_another_sprint_runs_and_errors_stay_on_the_sprint(scrum_setup, client):
    actor, project = scrum_setup
    running, planned = sprint_for(actor, project), sprint_for(actor, project, "Other")
    act(actor, project, "start", sprint=running.pk)
    client.force_login(actor)
    detail = reverse("management:project-scrum-detail", args=[project.pk, "sprints", planned.pk])
    page = client.get(detail).content.decode()
    assert "sprint-start-blocked" in page and running.title in page
    response = client.post(
        reverse("management:project-scrum-action", args=[project.pk]),
        {"operation": "start", "sprint": planned.pk},
        follow=True,
    )
    assert response.redirect_chain[-1][0].split("?")[0] == detail
    assert "An active sprint already exists" in response.content.decode()


def test_product_owner_prioritises_and_accepts_backlog_but_not_sprints(
    scrum_setup, unit, user_factory, client
):
    from core.models import Role
    from tests.support.portfolio import product

    actor, project = scrum_setup
    owner = user_factory(role=Role.VIEWER)
    project.products.add(product(unit, owner))
    first, second = item_for(actor, project, "First"), item_for(actor, project, "Second")
    act(owner, project, "order_backlog", item=second.pk, direction="up")
    assert list(project.backlog_items.order_by("position").values_list("delivery__title", flat=True))[:2] == [
        "Second",
        "First",
    ]
    act(owner, project, "complete", item=first.pk)
    assert BacklogItem.objects.get(pk=first.pk).state == "DONE"
    sprint = sprint_for(actor, project)
    with pytest.raises(PermissionDenied):
        act(owner, project, "start", sprint=sprint.pk)
    with pytest.raises(PermissionDenied):
        item_for(owner, project, "Not allowed")
    client.force_login(owner)
    page = client.get(reverse("management:project-workspace", args=[project.pk, "backlog"])).content.decode()
    assert 'value="order_backlog"' in page and "New Sprint" not in page


def test_scrum_backlog_creation_succeeds_when_project_manager_lacks_task_execute(
    scrum_setup, unit, user_factory
):
    from core.models import AccessRole, Capability
    from work.services import create_project

    actor, _ = scrum_setup
    role = AccessRole.objects.create(code="SCRUM_NO_EXEC", name="Scrum PM without task execute")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                "portfolio.projects.read",
                "portfolio.projects.update",
                "management.tasks.read",
                "management.tasks.create",
                "management.tasks.update",
            ]
        )
    )
    pm = user_factory(role=role, unit=unit)
    project = create_project(
        actor=actor,
        manager=pm,
        unit=unit,
        code="SCRUM-NOEXEC",
        title="Scrum without execute",
        description="Manager cannot execute tasks",
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timezone.timedelta(days=30),
        approach="SCRUM",
        manager_role="SCRUM_MASTER",
        scrum_enabled=True,
    )
    item = save_scrum(actor=pm, project=project, kind="backlog", values={"title": "Story 1"})
    assert item.delivery.assignee_id == pm.pk

    # Even if project.manager loses task read/execute entirely, fallback keeps delivery unassigned.
    role.capabilities.set(
        Capability.objects.filter(code__in=["portfolio.projects.read", "portfolio.projects.update"])
    )
    second = save_scrum(actor=actor, project=project, kind="backlog", values={"title": "Story 2"})
    assert second.delivery.assignee_id is None
