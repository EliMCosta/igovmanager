# ruff: noqa: F811
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work import adapters
from work.adapters import SourceTaskSpec
from work.models import Task
from work.project_services import move_card
from work.services import close_source_task, return_task_to_pool, transition_task, upsert_source_task
from work.task_workflow import transition_options

pytestmark = pytest.mark.django_db

PROCESS = "governance.processtoken"
BLOCKED = "Wait for the source to allow it."


class BlockingAdapter:
    source_type = "tests.blocking"

    def can_view(self, *, user, task):
        return True

    def apply_assignment(self, *, task, assignee, actor, reason=""):
        return None

    def transition_blocker(self, *, task, target, actor, authorized=False):
        return BLOCKED if target in {"IN_PROGRESS", "TODO"} else None


@pytest.fixture
def blocking(monkeypatch):
    monkeypatch.setattr(adapters, "_REGISTRY", dict(adapters._REGISTRY))
    adapters.register_adapter(BlockingAdapter())


def source_task(actor, project, key, *, source_type=PROCESS, parent=None, **values):
    if project and parent is None:
        parent = project.tasks.get(title="Main delivery")
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=source_type,
            source_object_id=key,
            responsibility_key="task",
            title=values.pop("title", f"Source {key}"),
            unit_id=str(project.unit_id) if project and project.unit_id else None,
            assignee_id=actor.pk,
            start_date=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=2),
            project_id=str(project.pk) if project else None,
            parent_id=str(parent.pk) if parent else None,
            **values,
        ),
        actor=actor,
    )
    return task


def test_project_parent_and_deadline_are_set_on_creation_only(project_setup):
    actor, project = project_setup
    deadline = timezone.localdate() + timedelta(days=5)
    task = source_task(actor, project, "1", deadline=deadline)
    delivery = project.tasks.get(title="Main delivery")
    assert (task.project_id, task.parent_id, task.deadline) == (project.pk, delivery.pk, deadline)

    again, outcome = upsert_source_task(
        SourceTaskSpec(
            source_type=PROCESS,
            source_object_id="1",
            responsibility_key="task",
            title="Renamed",
            unit_id=None,
            assignee_id=actor.pk,
            due_date=task.due_date,
        ),
        actor=actor,
    )
    assert outcome == "updated"
    again.refresh_from_db()
    assert (again.title, again.project_id, again.parent_id, again.deadline) == (
        "Renamed",
        project.pk,
        delivery.pk,
        deadline,
    )


def test_a_source_task_in_a_project_passes_the_task_rules(project_setup, user_factory):
    actor, project = project_setup
    outsider = user_factory()
    with pytest.raises(ValidationError, match="part of the project team"):
        upsert_source_task(
            SourceTaskSpec(
                source_type=PROCESS,
                source_object_id="2",
                responsibility_key="task",
                title="Outsider",
                unit_id=None,
                assignee_id=outsider.pk,
                project_id=str(project.pk),
            ),
            actor=actor,
        )


def test_the_source_blocks_a_move_in_a_project(project_setup, blocking):
    actor, project = project_setup
    task = source_task(actor, project, "3", source_type=BlockingAdapter.source_type)
    with pytest.raises(ValidationError, match=BLOCKED):
        transition_task(actor=actor, task=task, target_status="IN_PROGRESS")
    with pytest.raises(ValidationError, match=BLOCKED):
        move_card(actor=actor, task=task, version=task.updated_at.isoformat(), target_status="IN_PROGRESS")
    options = {option["target_status"]: option for option in transition_options(actor, task)}
    assert not options["IN_PROGRESS"]["allowed"]
    assert options["IN_PROGRESS"]["reason"] == BLOCKED
    assert options["WAITING"]["allowed"]


def test_the_source_blocks_a_move_outside_projects(project_setup, blocking):
    actor, _project = project_setup
    task = source_task(actor, None, "4", source_type=BlockingAdapter.source_type)
    with pytest.raises(ValidationError, match=BLOCKED):
        transition_task(actor=actor, task=task, action="start")
    assert transition_task(actor=actor, task=task, action="block", justification="Stuck").status == "BLOCKED"


def test_other_source_tasks_in_a_project_are_still_settled_by_their_source(project_setup, blocking):
    actor, project = project_setup
    task = source_task(actor, project, "6", source_type=BlockingAdapter.source_type)
    Task.objects.filter(pk=task.pk).update(status="WAITING")
    task.refresh_from_db()
    for target in ("DONE", "CANCELLED", "TODO"):
        with pytest.raises(ValidationError, match="source module"):
            transition_task(actor=actor, task=task, target_status=target, justification="Try")


def test_a_process_task_returns_to_its_pool_in_a_project(project_setup):
    actor, project = project_setup
    from core.models import AccessRole, Capability

    role = AccessRole.objects.get(code="TEST_PROJECT_MANAGER")
    capability = Capability.objects.get(pk="management.tasks.execute")
    parent_id = str(project.tasks.get(title="Main delivery").pk)
    role_task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=PROCESS,
            source_object_id="7",
            responsibility_key="task",
            title="Pool role task",
            unit_id=None,
            required_role_id=str(role.pk),
            project_id=str(project.pk),
            parent_id=parent_id,
        ),
        actor=actor,
    )
    for status in ("IN_PROGRESS", "WAITING", "BLOCKED"):
        Task.objects.filter(pk=role_task.pk).update(assignee=actor, status=status)
        role_task.refresh_from_db()
        role_task = return_task_to_pool(actor=actor, task=role_task, justification="Someone else")
        assert (role_task.status, role_task.assignee_id) == ("TODO", None)

    cap_task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=PROCESS,
            source_object_id="7b",
            responsibility_key="task",
            title="Pool capability task",
            unit_id=None,
            required_capability_id=capability.pk,
            project_id=str(project.pk),
            parent_id=parent_id,
        ),
        actor=actor,
    )
    for status in ("IN_PROGRESS", "WAITING", "BLOCKED"):
        Task.objects.filter(pk=cap_task.pk).update(assignee=actor, status=status)
        cap_task.refresh_from_db()
        cap_task = return_task_to_pool(actor=actor, task=cap_task, justification="Pool return")
        assert (cap_task.status, cap_task.assignee_id) == ("TODO", None)
        Task.objects.filter(pk=cap_task.pk).update(assignee=actor, status=status)
        cap_task.refresh_from_db()
        cap_task = transition_task(
            actor=actor, task=cap_task, target_status="TODO", justification="Direct return"
        )
        assert (cap_task.status, cap_task.assignee_id) == ("TODO", None)

    non_pool_task = source_task(actor, project, "7c")
    Task.objects.filter(pk=non_pool_task.pk).update(status="IN_PROGRESS")
    non_pool_task.refresh_from_db()
    with pytest.raises(ValidationError, match="assigned by its process"):
        transition_task(actor=actor, task=non_pool_task, target_status="TODO", justification="No pool")
    for status in ("WAITING", "BLOCKED"):
        Task.objects.filter(pk=non_pool_task.pk).update(status=status)
        non_pool_task.refresh_from_db()
        with pytest.raises(ValidationError, match="source module"):
            transition_task(actor=actor, task=non_pool_task, target_status="TODO", justification="No pool")


def test_a_new_process_task_reopens_a_completed_delivery(project_setup):
    actor, project = project_setup
    delivery = task_for(actor, project, "Delivery", structure_type="PACKAGE")
    first = source_task(actor, project, "8", parent=delivery)
    close_source_task(source_key=first.source_key, actor=actor)  # as the engine closes a step
    delivery.refresh_from_db()
    assert delivery.status == "DONE"

    with pytest.raises(ValidationError, match="closed parent task"):
        task_for(actor, project, "Manual", parent=delivery)

    second = source_task(actor, project, "9", parent=delivery)
    assert second.parent_id == delivery.pk
    delivery.refresh_from_db()
    assert delivery.status == "IN_PROGRESS"

    # Any completed delivery takes a process task (a project event's process starts under it); a cancelled
    # one doesn't.
    empty = task_for(actor, project, "Empty delivery", structure_type="PACKAGE")
    Task.objects.filter(pk=empty.pk).update(status="DONE", closed_at=timezone.now())
    assert source_task(actor, project, "10", parent=empty).parent_id == empty.pk
    dropped = task_for(actor, project, "Dropped delivery", structure_type="PACKAGE")
    Task.objects.filter(pk=dropped.pk).update(status="CANCELLED", closed_at=timezone.now())
    with pytest.raises(ValidationError, match="closed parent task"):
        source_task(actor, project, "11", parent=dropped)


def test_the_source_blocks_a_return_to_the_pool_outside_projects(project_setup, blocking):
    actor, _project = project_setup
    from core.models import AccessRole

    role = AccessRole.objects.get(code="TEST_PROJECT_MANAGER")
    task = source_task(
        actor, None, "11", source_type=BlockingAdapter.source_type, required_role_id=str(role.pk)
    )
    Task.objects.filter(pk=task.pk).update(status="WAITING")
    task.refresh_from_db()
    with pytest.raises(ValidationError, match=BLOCKED):
        return_task_to_pool(actor=actor, task=task, justification="Someone else")
