from datetime import UTC, date, datetime, timedelta
from itertools import count

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tests.support.gantt_editor import review as review
from tests.support.planning_helpers import save_reviewed_dependency as save_dependency
from tests.support.project_workspace import make_project_setup as make_project_setup
from tests.support.project_workspace import task_for as task_for
from work.gantt_services import apply_gantt
from work.models import Task, TaskActivity, TaskDependency
from work.project_services import (
    WorkCalendar,
    calculate_schedule,
    dependency_ready,
    execution_start,
    guard_execution_reset,
    guard_transition,
    move_card,
)
from work.services import transition_task

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def working_day_clock(monkeypatch):
    """Execution-gate scenarios need a workday regardless of the CI calendar."""
    ticks = count()
    monday = datetime(2026, 9, 14, 15, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: monday + timedelta(microseconds=next(ticks)))


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)


@pytest.mark.parametrize("kind,expected", [("FS", 7), ("SS", 2), ("FF", 3), ("SF", 1)])
def test_four_types_preserve_working_duration(project_setup, kind, expected):
    actor, project = project_setup
    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
    predecessor = task_for(
        actor, project, "Source", start_date=monday + timedelta(days=2), due_date=monday + timedelta(days=4)
    )
    successor = task_for(actor, project, "Target", start_date=monday, due_date=monday + timedelta(days=1))
    dep = TaskDependency(predecessor=predecessor, successor=successor, dependency_type=kind, created_by=actor)
    changes, conflicts, warnings = calculate_schedule(
        projects=[project],
        tasks={str(t.pk): t for t in [predecessor, successor]},
        dependencies=[dep],
        changes={},
    )
    assert not conflicts
    proposed = next((c for c in changes if c["id"] == str(successor.pk)), None)
    result = date.fromisoformat(proposed["start"]) if proposed else successor.start_date
    assert result == monday + timedelta(days=expected)
    if proposed:
        assert WorkCalendar(project).duration(result, date.fromisoformat(proposed["end"])) == 2


def test_types_coexist_preview_has_no_writes_and_apply_is_atomic(project_setup):
    actor, project = project_setup
    first, second = [task_for(actor, project, name) for name in ["Source", "Target"]]
    ops = [
        {
            "type": "dependency",
            "ref": f"link:{kind}",
            "predecessor": str(first.pk),
            "successor": str(second.pk),
            "dependency_type": kind,
            "lag": 0,
        }
        for kind in ["FS", "SS", "FF", "SF"]
    ]
    with CaptureQueriesContext(connection) as queries:
        result = review(actor, project, ops)
    assert not result["conflicts"]
    assert not any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)
    apply_gantt(actor=actor, project=project, token=result["token"])
    assert set(TaskDependency.objects.values_list("dependency_type", flat=True)) == {"FS", "SS", "FF", "SF"}
    duplicate = review(actor, project, [{**ops[0], "ref": "link:duplicate"}])
    assert duplicate["conflicts"]


def test_start_and_finish_gates_and_missing_execution_history(project_setup):
    actor, project = project_setup
    first = task_for(actor, project, "Source")
    second = task_for(actor, project, "Target")
    dep = save_dependency(actor=actor, predecessor=first, successor=second, dependency_type="FF")
    guard_transition(second, "start")
    with pytest.raises(ValidationError, match="dependence of conclusion"):
        guard_transition(second, "done")
    dep.dependency_type = "SS"
    dep.save()
    with pytest.raises(ValidationError, match="dependence of start"):
        guard_transition(second, "start")
    first.status = "IN_PROGRESS"
    first.save()
    dep.predecessor = first
    assert not dependency_ready(dep)
    TaskActivity.objects.create(
        task=first,
        actor=actor,
        event_type="STATUS_CHANGED",
        description="Start",
        metadata={"from": "TODO", "to": "IN_PROGRESS"},
    )
    assert execution_start(first) == timezone.localdate()
    assert dependency_ready(dep)
    second = transition_task(actor=actor, task=second, action="start")
    with pytest.raises(ValidationError, match="Resumption would invalidate"):
        guard_execution_reset(first)


def test_finish_dependency_can_be_added_after_start_and_edit_omission_preserves_type(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    first = task_for(actor, project, "Source")
    second = task_for(actor, project, "Target")
    second = transition_task(actor=actor, task=second, action="start")
    dep = save_dependency(actor=actor, predecessor=first, successor=second, dependency_type="SF")
    dep = save_dependency(
        actor=actor, predecessor=first, successor=second, instance=dep, lag=1, justification="Wait one day"
    )
    assert dep.dependency_type == "SF"
    with pytest.raises(ValidationError, match="already executed"):
        save_dependency(actor=actor, predecessor=first, successor=second, dependency_type="SS")


def test_draft_execution_sequence_matches_apply(project_setup):
    actor, project = project_setup
    first = task_for(actor, project, "Source")
    second = task_for(actor, project, "Target")
    result = review(
        actor,
        project,
        [
            {"type": "transition", "ref": str(first.pk), "action": "start"},
            {
                "type": "dependency",
                "ref": "link:ss",
                "predecessor": str(first.pk),
                "successor": str(second.pk),
                "dependency_type": "SS",
                "lag": 0,
            },
            {"type": "transition", "ref": str(second.pk), "action": "start"},
        ],
    )
    assert not result["conflicts"]
    assert first.status == "TODO"
    apply_gantt(actor=actor, project=project, token=result["token"])
    second.refresh_from_db()
    assert second.status == "IN_PROGRESS"


def test_actual_start_survives_wait_and_reopen(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Execution")
    task = transition_task(actor=actor, task=task, action="done")
    assert execution_start(task) == timezone.localdate()
    task = transition_task(actor=actor, task=task, action="reopen", justification="New cycle")
    assert execution_start(task) == timezone.localdate()
    task = transition_task(actor=actor, task=task, action="start")
    task = transition_task(actor=actor, task=task, action="wait", justification="Waiting")
    assert execution_start(task) == timezone.localdate()


def test_unknown_execution_is_not_replaced_by_planned_start(project_setup):
    actor, project = project_setup
    task = task_for(actor, project, "Insufficient history")
    task.status = "WAITING"
    task.save()
    task = transition_task(actor=actor, task=task, action="start")
    assert execution_start(task) is None
    successor = task_for(actor, project, "Target")
    dep = TaskDependency(predecessor=task, successor=successor, dependency_type="SS", created_by=actor)
    assert not dependency_ready(dep)
    _, conflicts, warnings = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in [task, successor]}, dependencies=[dep], changes={}
    )
    assert any("insufficient execution history" in conflict for conflict in warnings)


def test_finish_constraints_use_successor_holidays_and_fixed_tasks_conflict(project_setup):
    from work.models import CalendarException

    actor, project = project_setup
    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday())
    CalendarException.objects.create(
        project=project, date=monday + timedelta(days=3), working=False, label="Holiday"
    )
    first = task_for(actor, project, "Source", start_date=monday, due_date=monday + timedelta(days=4))
    second = task_for(actor, project, "Target", start_date=monday, due_date=monday + timedelta(days=1))
    dep = TaskDependency(predecessor=first, successor=second, dependency_type="FF", lag=1, created_by=actor)
    changes, conflicts, warnings = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in [first, second]}, dependencies=[dep], changes={}
    )
    assert not conflicts
    assert changes[0]["start"] == (monday + timedelta(days=4)).isoformat()
    assert changes[0]["end"] == (monday + timedelta(days=7)).isoformat()
    second.status = "IN_PROGRESS"
    _, conflicts, warnings = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in [first, second]}, dependencies=[dep], changes={}
    )
    assert any("fixed or manual dates" in conflict for conflict in warnings)


def test_api_create_default_and_patch_preserves_type(project_setup, client):
    actor, project = project_setup
    first, second = [task_for(actor, project, name) for name in ["Source", "Target"]]
    client.force_login(actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/dependencies/"
    response = client.post(
        url,
        data={"predecessor": str(first.pk), "successor": str(second.pk), "lag": 0},
        content_type="application/json",
    )
    if response.status_code == 409:
        response = client.post(
            url,
            data={
                "predecessor": str(first.pk),
                "successor": str(second.pk),
                "lag": 0,
                "preview_token": response.json()["error"]["detail"]["token"],
            },
            content_type="application/json",
        )
    assert response.status_code == 200
    assert response.json()[0]["dependency_type"] == "FS"
    dep = TaskDependency.objects.get(pk=response.json()[0]["id"])
    dep.dependency_type = "SS"
    dep.save()
    response = client.patch(
        f"{url}{dep.pk}/", data={"lag": 1, "justification": "Wait"}, content_type="application/json"
    )
    if response.status_code == 409:
        response = client.patch(
            f"{url}{dep.pk}/",
            data={
                "lag": 1,
                "justification": "Wait",
                "preview_token": response.json()["error"]["detail"]["token"],
            },
            content_type="application/json",
        )
    assert response.status_code == 200
    assert response.json()["dependency_type"] == "SS"


def test_historical_snapshot_defaults_to_fs_without_modification(project_setup):
    from work.models import ScheduleBaseline
    from work.project_serializers import ScheduleBaselineSerializer

    actor, project = project_setup
    snapshot = {"tasks": [], "dependencies": [{"predecessor": "old-a", "successor": "old-b", "lag": 0}]}
    baseline = ScheduleBaseline.objects.create(
        project=project, title="Historical", justification="Record", snapshot=snapshot, created_by=actor
    )
    assert ScheduleBaselineSerializer(baseline).data["snapshot"]["dependencies"][0]["dependency_type"] == "FS"
    baseline.refresh_from_db()
    assert "dependency_type" not in baseline.snapshot["dependencies"][0]


def test_actual_start_later_than_plan_is_used_for_start_constraints(project_setup):
    actor, project = project_setup
    today = timezone.localdate()
    first = task_for(actor, project, "Source", start_date=today - timedelta(days=5), due_date=today)
    first = transition_task(actor=actor, task=first, action="start")
    second = task_for(
        actor, project, "Target", start_date=today - timedelta(days=5), due_date=today - timedelta(days=5)
    )
    dep = TaskDependency(predecessor=first, successor=second, dependency_type="SS", lag=1, created_by=actor)
    changes, conflicts, warnings = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in [first, second]}, dependencies=[dep], changes={}
    )
    assert not conflicts
    assert changes[0]["start"] == WorkCalendar(project).add(today, 1).isoformat()
    assert not dependency_ready(dep, today)


@pytest.mark.parametrize("kind", ["SS", "SF", "FS", "FF"])
@pytest.mark.parametrize("lag", [-1, 0, 2])
def test_early_execution_releases_dependency_from_actual_event(project_setup, kind, lag):
    actor, project = project_setup
    today = timezone.localdate()
    planned = today + timedelta(days=20)
    first = task_for(
        actor, project, "Early source", start_date=planned, due_date=planned, scheduling_mode="MANUAL"
    )
    second = task_for(actor, project, "Target", start_date=planned, due_date=planned)
    first = transition_task(actor=actor, task=first, action="done")
    dep = TaskDependency(predecessor=first, successor=second, dependency_type=kind, lag=lag, created_by=actor)
    calendar = WorkCalendar(project)
    ready_on = calendar.add(today, lag + (kind == "FS"))
    while not calendar.working(ready_on):
        ready_on += timedelta(days=1)
    assert not dependency_ready(dep, ready_on - timedelta(days=1))
    assert dependency_ready(dep, ready_on)


def test_kanban_can_start_after_predecessor_started_ahead_of_plan(project_setup):
    from work.models import CalendarException
    from work.project_queries import workspace_data

    actor, project = project_setup
    today = timezone.localdate()
    CalendarException.objects.create(project=project, date=today, working=True, label="Execution day")
    planned = today + timedelta(days=15)
    first = task_for(actor, project, "Organize training", start_date=planned, due_date=planned)
    second = task_for(actor, project, "Prepare lab", start_date=planned, due_date=planned)
    save_dependency(actor=actor, predecessor=first, successor=second, dependency_type="SS")
    first = transition_task(actor=actor, task=first, action="done")
    row = next(row for row in workspace_data(project, actor)["tasks"] if row["id"] == str(second.pk))
    assert not row["blocked_start"]
    second = move_card(actor=actor, task=second, version=second.updated_at.isoformat(), action="start")
    assert second.status == "IN_PROGRESS"


@pytest.mark.parametrize("kind", ["SS", "SF", "FS", "FF"])
def test_schedule_uses_actual_events_when_predecessor_executed_early(project_setup, kind):
    actor, project = project_setup
    today = timezone.localdate()
    planned = today + timedelta(days=20)
    first = task_for(
        actor, project, "Early source", start_date=planned, due_date=planned, scheduling_mode="MANUAL"
    )
    day = WorkCalendar(project).add(today, 1)
    second = task_for(actor, project, "Target", start_date=day, due_date=day)
    first = transition_task(actor=actor, task=first, action="done")
    dep = TaskDependency(predecessor=first, successor=second, dependency_type=kind, created_by=actor)
    changes, conflicts, warnings = calculate_schedule(
        projects=[project], tasks={str(t.pk): t for t in [first, second]}, dependencies=[dep], changes={}
    )
    assert not conflicts
    assert not changes


def test_typed_batch_rollback_preserves_relations_and_audit(project_setup, monkeypatch):
    import work.gantt_services as gantt

    actor, project = project_setup
    first, second = [task_for(actor, project, name) for name in ["Source", "Target"]]
    ops = [
        {
            "type": "dependency",
            "ref": f"link:{kind}",
            "predecessor": str(first.pk),
            "successor": str(second.pk),
            "dependency_type": kind,
            "lag": 0,
        }
        for kind in ["SS", "FF"]
    ]
    result = review(actor, project, ops)
    assert not result["conflicts"]
    original = gantt.save_dependency
    calls = 0

    def fail_second(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValidationError("Induced failure")
        return original(**kwargs)

    monkeypatch.setattr(gantt, "save_dependency", fail_second)
    before = project.activities.count()
    with pytest.raises(ValidationError, match="Induced failure"):
        apply_gantt(actor=actor, project=project, token=result["token"])
    assert not TaskDependency.objects.exists()
    assert project.activities.count() == before


def test_finish_dependency_does_not_prevent_reset_before_successor_finishes(project_setup):
    actor, project = project_setup
    project.task_workflow["require_dependencies"] = True
    project.save()
    first, second = [task_for(actor, project, name) for name in ["Source", "Target"]]
    first = transition_task(actor=actor, task=first, action="done")
    second = transition_task(actor=actor, task=second, action="start")
    save_dependency(actor=actor, predecessor=first, successor=second, dependency_type="FF")
    first = transition_task(actor=actor, task=first, action="reopen", justification="New execution")
    assert first.status == "TODO"
    with pytest.raises(ValidationError, match="Pending dependency"):
        transition_task(actor=actor, task=second, action="done")


def test_undated_automatic_task_with_duration_can_be_linked(project_setup):
    from work.project_services import validate_dependency

    actor, project = project_setup
    predecessor = task_for(actor, project, "Dated")
    successor = task_for(
        actor, project, "Undated", start_date=None, due_date=None, scheduling_mode="AUTO", working_duration=2
    )
    successor.start_date = successor.due_date = None  # not yet placed by the engine
    validate_dependency(TaskDependency(predecessor=predecessor, successor=successor))
    successor.working_duration = None
    with pytest.raises(ValidationError, match="full dates"):
        validate_dependency(TaskDependency(predecessor=predecessor, successor=successor))


def test_status_date_moves_the_remaining_work_of_started_tasks(project_setup):
    actor, project = project_setup
    monday = timezone.localdate() - timedelta(days=timezone.localdate().weekday() + 14)
    started = task_for(actor, project, "Started", scheduling_mode="AUTO", working_duration=5)
    following = task_for(actor, project, "Following", scheduling_mode="AUTO", working_duration=1)
    transition_task(actor=actor, task=started, action="start")
    Task.objects.filter(pk=started.pk).update(
        start_date=monday, due_date=monday + timedelta(days=4), percent_complete=40
    )
    Task.objects.filter(pk=following.pk).update(
        start_date=monday + timedelta(days=7), due_date=monday + timedelta(days=7)
    )
    tasks = {str(t.pk): t for t in Task.objects.filter(pk__in=[started.pk, following.pk])}
    link = TaskDependency(predecessor=tasks[str(started.pk)], successor=tasks[str(following.pk)])
    status_date = monday + timedelta(days=14)

    def schedule(**kwargs):
        proposed, conflicts, _ = calculate_schedule(
            projects=[project], tasks=tasks, dependencies=[link], changes={}, **kwargs
        )
        assert not conflicts
        return {change["id"]: (change["start"], change["end"]) for change in proposed}

    assert str(started.pk) not in schedule()
    # 60% of five working days is three, finishing Wednesday of the status week.
    wednesday, thursday = (status_date + timedelta(days=n) for n in (2, 3))
    assert schedule(status_date=status_date) == {
        str(started.pk): (monday.isoformat(), wednesday.isoformat()),
        str(following.pk): (thursday.isoformat(), thursday.isoformat()),
    }
