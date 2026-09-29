import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from tests.support.project_workspace import project_setup as project_setup
from work.gantt_services import editor_data, simulate_gantt
from work.models import Task
from work.project_queries import workspace_data
from work.services import create_task, update_task

pytestmark = pytest.mark.django_db


def test_initial_delivery_and_default_task_parent(project_setup):  # noqa: F811
    actor, project = project_setup
    delivery = project.tasks.get()
    assert delivery.title == "Main delivery"
    assert delivery.assignee_id == project.manager_id
    assert delivery.start_date is None and delivery.due_date is None
    task = create_task(actor=actor, project=project, assignee=actor, title="Execute")
    assert task.parent_id == delivery.pk
    rows = workspace_data(project, actor)["tasks"]
    assert rows[0]["structure_type"] == "PACKAGE"
    assert [(r["structure_role"], r["structure_label"]) for r in rows] == [
        ("DELIVERY", "Delivery/Phase"),
        ("TASK", "Task"),
    ]


def test_packages_are_siblings_and_task_subtrees_remain_allowed(project_setup):  # noqa: F811
    actor, project = project_setup
    delivery = project.tasks.get()
    package = create_task(
        actor=actor,
        project=project,
        assignee=actor,
        title="Package",
        structure_type="PACKAGE",
        parent=delivery,
    )
    with pytest.raises(ValidationError, match="other packages"):
        create_task(
            actor=actor,
            project=project,
            assignee=actor,
            title="Invalid",
            structure_type="PACKAGE",
            parent=package,
        )
    task = create_task(actor=actor, project=project, assignee=actor, title="Task", parent=package)
    child = create_task(actor=actor, project=project, assignee=actor, title="Subtask", parent=task)
    roles = {row["id"]: row["structure_role"] for row in editor_data(actor=actor, project=project)["tasks"]}
    assert roles[str(package.pk)] == "WORK_PACKAGE"
    assert roles[str(child.pk)] == "SUBTASK"
    other = create_task(
        actor=actor, project=project, assignee=actor, title="Other delivery", structure_type="PACKAGE"
    )
    with pytest.raises(ValidationError, match="nested"):
        update_task(actor=actor, task=delivery, parent=other)
    with pytest.raises(ValidationError, match="Select"):
        create_task(actor=actor, project=project, assignee=actor, title="No choice")
    with pytest.raises(ValidationError, match="must belong"):
        update_task(actor=actor, task=task, parent=None)


def test_last_delivery_cannot_be_demoted_or_moved(project_setup):  # noqa: F811
    actor, project = project_setup
    delivery = project.tasks.get()
    with pytest.raises(ValidationError):
        update_task(actor=actor, task=delivery, structure_type="ACTIVITY")
    with pytest.raises(ValidationError):
        update_task(actor=actor, task=delivery, project=None)
    assert project.tasks.filter(structure_type="PACKAGE", parent__isnull=True).count() == 1


def test_gantt_requires_parent_when_deliveries_are_ambiguous(project_setup):  # noqa: F811
    actor, project = project_setup
    create_task(
        actor=actor, project=project, assignee=actor, title="Other delivery", structure_type="PACKAGE"
    )
    data = editor_data(actor=actor, project=project)
    operation = {
        "type": "create",
        "ref": "new:task",
        "title": "Choose delivery",
        "structure_type": "ACTIVITY",
        "assignee": actor.pk,
        "start": "2026-09-14",
        "end": "2026-09-14",
    }
    result = simulate_gantt(actor=actor, project=project, version=data["version"], operations=[operation])
    assert result["token"] is None and "Select" in str(result["conflicts"])


def test_scrum_move_requires_a_destination_outside_current_delivery(project_setup, client):  # noqa: F811
    from work.scrum_services import save_scrum
    from work.services import update_project

    actor, project = project_setup
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    initial = project.tasks.get()
    item = save_scrum(actor=actor, project=project, kind="backlog", values={"delivery_id": initial.pk})
    task = create_task(actor=actor, project=project, assignee=actor, title="Move", parent=initial)
    other = create_task(
        actor=actor, project=project, assignee=actor, title="Other destination", structure_type="PACKAGE"
    )
    client.force_login(actor)
    url = reverse("project-detail", args=[project.pk]) + "scrum/actions/"
    payload = {"operation": "unlink_task", "item": str(item.pk), "task": str(task.pk)}
    assert client.post(url, payload, content_type="application/json").status_code == 400
    assert (
        client.post(
            url, {**payload, "destination_parent": str(initial.pk)}, content_type="application/json"
        ).status_code
        == 400
    )
    assert (
        client.post(
            url, {**payload, "destination_parent": str(other.pk)}, content_type="application/json"
        ).status_code
        == 200
    )
    assert Task.objects.get(pk=task.pk).parent_id == other.pk


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_delivery_moves_preserve_last_delivery(project_setup):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    from work.services import create_project

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL to validate concurrent locks")
    actor, project = project_setup
    first = project.tasks.get()
    second = create_task(
        actor=actor, project=project, assignee=actor, title="Other delivery", structure_type="PACKAGE"
    )
    destination = create_project(
        actor=actor,
        code="DESTINATION",
        title="Destination",
        description="Destination",
        manager=actor,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
    )
    barrier = Barrier(2)

    def move(task):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            update_task(actor=actor, task=task, project=destination)
            return "moved"
        except ValidationError:
            return "rejected"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(move, task) for task in [first, second]]
        assert sorted(f.result(timeout=30) for f in futures) == ["moved", "rejected"]
    assert project.tasks.filter(structure_type="PACKAGE", parent=None).count() == 1


def test_project_creation_rolls_back_if_delivery_creation_fails(project_setup, monkeypatch):  # noqa: F811
    from work.models import Project
    from work.services import create_project

    actor, project = project_setup

    def reject_delivery(self, *args, **kwargs):
        raise ValidationError("Failed to create delivery")

    monkeypatch.setattr(Task, "save", reject_delivery)
    with pytest.raises(ValidationError, match="Failed to create delivery"):
        create_project(
            actor=actor,
            code="ROLLBACK",
            title="Atomic",
            description="Atomic",
            manager=actor,
            planned_start=project.planned_start,
            planned_end=project.planned_end,
        )
    assert not Project.objects.filter(code="ROLLBACK").exists()


def test_forms_and_api_require_valid_project_groups(project_setup, client):  # noqa: F811
    from work.forms import TaskForm

    actor, project = project_setup
    delivery = project.tasks.get()
    form = TaskForm(actor=actor, project=project)
    assert form.fields["parent"].initial.pk == delivery.pk
    client.force_login(actor)
    payload = {"project": str(project.pk), "assignee": actor.pk, "title": "Task via API"}
    created = client.post("/api/v1/tasks/", payload, content_type="application/json")
    assert created.status_code == 201, created.content
    assert created.json()["parent"] == str(delivery.pk)
    package = create_task(
        actor=actor,
        project=project,
        assignee=actor,
        parent=delivery,
        title="Package",
        structure_type="PACKAGE",
    )
    invalid = {**payload, "structure_type": "PACKAGE", "parent": str(package.pk)}
    assert client.post("/api/v1/tasks/", invalid, content_type="application/json").status_code == 400
    create_task(
        actor=actor, project=project, assignee=actor, title="Other delivery", structure_type="PACKAGE"
    )
    assert client.post("/api/v1/tasks/", payload, content_type="application/json").status_code == 400
    form = TaskForm(actor=actor, project=project, data={**payload, "structure_type": "PACKAGE"})
    assert not form.fields["parent"].queryset.filter(pk=package.pk).exists()
