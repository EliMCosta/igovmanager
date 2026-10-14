"""Deliver projects and work (GOVTIC-3.1): executions observed from the work domain's audited writes."""

from collections import Counter
from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, Role
from core.permissions import scope_queryset
from governance.models import OperationalEvent, ProcessEvent, ProcessExecution
from governance.services import process_execution as monitoring
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from tests.support.scrum import act, sprint_for
from tests.support.scrum import scrum_setup as _fixture_scrum_setup
from work.services import transition_project, transition_task, update_task

pytestmark = pytest.mark.django_db
project_setup = _fixture_project_setup
scrum_setup = _fixture_scrum_setup


def _executions(record, process_key):
    return list(
        ProcessExecution.objects.filter(process_key=process_key, subject_id=str(record.pk)).order_by("cycle")
    )


def _visits(execution):
    return [o.activity for o in execution.occurrences.order_by("entered_at", "attempt", "pk")]


def _reconciled(process_key):
    monitoring.reconcile()  # the planning fixture forces its plan approved, which is flagged on its own
    assert not ProcessExecution.objects.filter(process_key=process_key).exclude(divergence="").exists()


@pytest.fixture
def outsider(user_factory):
    """Reads projects and tasks everywhere, but takes part in none."""
    role = AccessRole.objects.create(code="DELIVERY_READER", name="Delivery reader")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "management.tasks.read"])
    )
    return user_factory(role=role)


def _hidden_from(outsider, execution):
    """Unit scope admits the outsider; the domain's own read rule does not."""
    scoped = scope_queryset(
        ProcessExecution.objects.filter(pk=execution.pk),
        outsider,
        roles=monitoring.BY_PROCESS[execution.process_key].roles,
    )
    return scoped.exists() and not monitoring.executions(outsider, execution.process_key).exists()


def test_project_delivery_is_observed_with_a_reopened_cycle(project_setup, outsider):
    actor, project = project_setup  # created PLANNED, then activated
    for status, note in (
        ("PAUSED", "Waiting for funds"),
        ("ACTIVE", ""),
        ("COMPLETED", ""),
        ("ACTIVE", "Gap"),
    ):
        project = transition_project(actor=actor, project=project, target_status=status, justification=note)

    first, second = _executions(project, "project-delivery")
    assert (first.state, first.outcome, first.path, first.coverage) == (
        "COMPLETED",
        "COMPLETED",
        "close",
        "FULL",
    )
    assert _visits(first) == ["create", "execute", "pause", "execute"]
    assert set(first.occurrences.values_list("responsible_id", flat=True)) == {actor.pk}
    assert (second.state, second.cycle, second.predecessor_id, _visits(second)) == (
        "RUNNING",
        2,
        first.pk,
        ["execute"],
    )
    assert monitoring.executions(actor, "project-delivery").count() == 2
    assert _hidden_from(outsider, second)


def test_task_execution_follows_manual_tasks_only(project_setup, outsider):
    actor, project = project_setup
    task = task_for(actor, project, "Install the server")
    for status in ("IN_PROGRESS", "TODO", "IN_PROGRESS"):
        task = transition_task(actor=actor, task=task, target_status=status, justification="Recorded")
    events = ProcessEvent.objects.filter(execution__process_key="task-execution").count()
    task = update_task(actor=actor, task=task, description="Edited while in progress")
    assert ProcessEvent.objects.filter(execution__process_key="task-execution").count() == events
    task = transition_task(actor=actor, task=task, target_status="DONE", justification="Recorded")
    task = transition_task(actor=actor, task=task, target_status="TODO", justification="Missed a step")

    first, second = _executions(task, "task-execution")
    assert (first.state, first.outcome, first.rework_count) == ("COMPLETED", "DONE", 1)
    assert _visits(first) == ["assign", "execute", "assign", "execute"]
    assert set(first.occurrences.values_list("responsible_id", flat=True)) == {actor.pk}
    assert (second.cycle, second.predecessor_id, _visits(second)) == (2, first.pk, ["assign"])
    package = task_for(actor, project, "Work package", structure_type="PACKAGE")
    assert not _executions(package, "task-execution")
    assert _hidden_from(outsider, second)
    _reconciled("task-execution")


def test_scrum_delivery_follows_each_sprint(scrum_setup, outsider):
    actor, project = scrum_setup
    sprint = sprint_for(actor, project)
    act(actor, project, "start", sprint=sprint.pk)
    act(actor, project, "close", sprint=sprint.pk)
    dropped = sprint_for(actor, project, "Sprint 2")
    act(actor, project, "cancel", sprint=dropped.pk, justification="Priorities changed")

    (closed,) = _executions(sprint, "scrum-delivery")
    assert (closed.state, closed.outcome, closed.path, _visits(closed)) == (
        "COMPLETED",
        "CLOSED",
        "review",
        ["plan", "execute"],
    )
    (cancelled,) = _executions(dropped, "scrum-delivery")
    assert (cancelled.state, cancelled.path, _visits(cancelled)) == ("CANCELLED", "cancel", ["plan"])
    assert _hidden_from(outsider, closed)


def test_project_scheduling_counts_definitions_applications_and_baselines(project_setup):
    from tests.support.planning_helpers import save_reviewed_dependency
    from work.project_services import apply_schedule, create_baseline, simulate_schedule

    actor, project = project_setup
    counted = OperationalEvent.objects.filter(process_key="project-scheduling")
    assert Counter(counted.values_list("task_key", flat=True)) == {
        "project-scheduling-define-1": 1,  # the main delivery package
        "project-scheduling-activation-record": 1,
    }
    start = timezone.localdate()
    while start.weekday() != 0:
        start += timedelta(days=1)
    a = task_for(actor, project, "A", start_date=start, due_date=start + timedelta(days=1))
    b = task_for(
        actor, project, "B", start_date=start + timedelta(days=2), due_date=start + timedelta(days=3)
    )
    save_reviewed_dependency(actor=actor, predecessor=a, successor=b)
    proposal = simulate_schedule(
        actor=actor,
        project=project,
        changes={str(a.pk): {"start": start + timedelta(days=2), "end": start + timedelta(days=3)}},
    )
    apply_schedule(actor=actor, project=project, token=proposal["token"])
    create_baseline(actor=actor, project=project, title="Replanned", justification="New dates")

    assert Counter(counted.values_list("task_key", flat=True)) == {
        "project-scheduling-activation-record": 1,
        "project-scheduling-define-1": 4,  # the main delivery, two tasks and their dependency
        "project-scheduling-apply-1": 1,  # the applied simulation, not the automatic recalculations
        "project-scheduling-baseline-1": 1,
    }
    assert set(counted.values_list("unit_id", flat=True)) == {project.unit_id}
    assert monitoring.recover() == 0


def test_project_changes_end_approved_or_rejected(project_setup, outsider, user_factory):
    from work.models import ProjectChange
    from work.project_services import decide_change, save_resource

    actor, project = project_setup
    requester = user_factory(role=Role.VIEWER)
    save_resource(
        actor=actor,
        project=project,
        kind="charter",
        values={"justification": "Need", "scope": "Initial", "sponsor": "Board", "success_criteria": "Done"},
    )
    impacts = {
        "justification": "Demand",
        "scope_impact": "More",
        "schedule_impact": "None",
        "cost_impact": "None",
    }
    changes = []
    for title in ("Expand", "Shrink"):
        change = save_resource(
            actor=actor,
            project=project,
            kind="changes",
            values={"title": title, "proposed_scope": f"{title}ed scope", **impacts},
        )
        ProjectChange.objects.filter(pk=change.pk).update(created_by=requester)  # decided by another person
        changes.append(ProjectChange.objects.get(pk=change.pk))
    decide_change(actor=actor, change=changes[0], approve=True, justification="Worth it")
    decide_change(actor=actor, change=changes[1], approve=False, justification="Out of scope")

    (approved,) = _executions(changes[0], "project-changes")
    (rejected,) = _executions(changes[1], "project-changes")
    assert (approved.outcome, approved.path, _visits(approved)) == ("APPROVED", "apply", ["review"])
    assert (rejected.outcome, rejected.path, rejected.state) == ("REJECTED", "reject", "COMPLETED")
    assert monitoring.executions(actor, "project-changes").count() == 2
    assert _hidden_from(outsider, approved)


def test_routine_lifecycle_is_observed_and_its_occurrences_stay_out_of_task_execution(unit, user_factory):
    from work import routines

    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    today = timezone.localdate()
    routine = routines.save_routine(
        actor,
        {"title": "Daily verification", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={
            "effective_from": today - timedelta(days=1),
            "start_date": today - timedelta(days=1),
            "frequency": "DAILY",
            "interval": 1,
            "due_after_days": 2,
        },
    )
    routine = routines.change_state(actor, routine, "activate")
    assert routines.generate(routine.pk)["generated"] == 2
    for operation in ("pause", "resume", "close"):
        routine = routines.change_state(actor, routine, operation, reason="Recorded")

    (execution,) = _executions(routine, "routine-lifecycle")
    assert (execution.state, execution.path, execution.unit_id) == ("COMPLETED", "close", unit.pk)
    assert _visits(execution) == ["define", "generate", "pause", "generate"]
    assert set(execution.occurrences.values_list("responsible_id", flat=True)) == {actor.pk}
    # Generated tasks start as manual and are marked recurring in the same transaction.
    occurrences = ProcessExecution.objects.filter(
        process_key="task-execution", subject_id__in=[str(o.task_id) for o in routine.occurrences.all()]
    )
    assert routine.occurrences.count() == 2 and not occurrences.exists()  # created recurring, never manual
