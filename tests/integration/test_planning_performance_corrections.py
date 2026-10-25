from collections import Counter
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection

from core.models import AuditEvent, Role, RoleAssignment
from governance.models import PlanningCycle
from governance.services import planning
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_workspace import add_team_member
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.project_workspace import task_for
from work import project_services, reconciliation, services
from work.models import TERMINAL_TASK_STATUSES, ProjectActivity, Task, TaskActivity

planning_case = _fixture_planning_case
project_setup = _fixture_project_setup

pytestmark = pytest.mark.django_db


def approve(case):
    manager, approver, _cycle, _foundation, _need, revision, _action = case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("PERFORMANCE-CORRECTIONS"))
    revision.refresh_from_db()
    return revision


def test_project_cancel_rolls_up_once_and_retains_all_task_status_history(project_setup):
    actor, project = project_setup
    tasks = [task_for(actor, project, f"Work {pk}") for pk in range(8)]
    empty = task_for(actor, project, "Empty", structure_type="PACKAGE")
    with patch.object(project_services, "rollup", wraps=project_services.rollup) as rollup:
        services.transition_project(
            actor=actor,
            project=project,
            target_status="CANCELLED",
            justification="Scope cancelled",
            cancel_open_tasks=True,
        )
    assert rollup.call_count == 1
    assert not project.tasks.exclude(status="CANCELLED").exists()
    assert (
        TaskActivity.objects.filter(
            task_id__in=[t.pk for t in tasks] + [empty.pk], event_type="STATUS_CHANGED"
        ).count()
        == 9
    )


def test_a_refused_task_rolls_back_cancellation_history_and_rollup(project_setup):
    actor, project = project_setup
    tasks = [task_for(actor, project, f"Work {pk}") for pk in range(3)]
    snapshot = list(Task.objects.filter(project=project).order_by("pk").values())
    before = (AuditEvent.objects.count(), TaskActivity.objects.count(), ProjectActivity.objects.count())
    original = services.transition_task

    def refuse(**kwargs):
        if kwargs["task"].pk == tasks[1].pk:
            raise ValidationError("Refused in acceptance")
        return original(**kwargs)

    with patch.object(services, "transition_task", refuse), pytest.raises(ValidationError, match="Refused"):
        services.transition_project(
            actor=actor,
            project=project,
            target_status="CANCELLED",
            justification="Scope cancelled",
            cancel_open_tasks=True,
        )
    assert snapshot == list(Task.objects.filter(project=project).order_by("pk").values())
    assert before == (
        AuditEvent.objects.count(),
        TaskActivity.objects.count(),
        ProjectActivity.objects.count(),
    )


def test_annual_clone_materializes_once_inside_transaction_and_is_atomic(planning_case):
    approve(planning_case)
    manager, _approver, cycle, *_ = planning_case
    original = reconciliation.reconcile_responsibilities
    phases = []

    def sync(users):
        phases.append(connection.in_atomic_block)
        return original(users)

    with patch.object(reconciliation, "reconcile_responsibilities", sync):
        foundation, revisions = planning.clone_annual_cycle(cycle, manager)
    assert phases == [True]
    assert foundation.predecessor_id == planning_case[3].pk
    assert len(revisions) == 1
    before = (AuditEvent.objects.count(), Task.objects.count())
    with pytest.raises(ValidationError, match="already has an annual review"):
        planning.clone_annual_cycle(cycle, manager)
    assert before == (AuditEvent.objects.count(), Task.objects.count())


def test_failed_final_materialization_discards_annual_sources_and_audit(planning_case):
    approve(planning_case)
    manager, _approver, cycle, *_ = planning_case
    before = (AuditEvent.objects.count(), Task.objects.count(), cycle.foundation_revisions.count())
    with patch.object(reconciliation, "reconcile_responsibilities", return_value={"failures": 1}):
        with pytest.raises(ValidationError, match="synchronization failed"):
            planning.clone_annual_cycle(cycle, manager)
    assert before == (AuditEvent.objects.count(), Task.objects.count(), cycle.foundation_revisions.count())
    assert not planning.annual_review_in_progress(PlanningCycle.objects.get(pk=cycle.pk))


def test_period_owner_sharing_preserves_personal_results_and_does_not_cache_grants(
    planning_case, unit, user_factory, monkeypatch
):
    readers = [
        user_factory(role=Role.GOVERNANCE_MANAGER),
        *[user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(2)],
    ]
    add_team_member(planning_case[2], readers[0])
    action = planning_case[-1]
    action.owner = readers[0]
    action.save()
    revision = approve(planning_case)
    due = revision.monitoring_periods.order_by("period_end").first().period_end
    monkeypatch.setattr(
        "governance.services.responsibilities.timezone.localdate", lambda *args, **kwargs: due
    )
    expected = {
        reader.pk: {
            item["_key"] for item in collect_open_responsibilities(reader, include_internal=True)["tasks"]
        }
        for reader in readers
    }
    calls = []
    original = planning.owners_with_missing_updates

    def owners(period):
        calls.append(period.pk)
        return original(period)

    with patch.object(planning, "owners_with_missing_updates", owners):
        _grouped, actual = reconciliation._candidate_records(readers)
    assert {reader.pk: actual[reader.pk] for reader in readers} == expected
    assert any("planning-period-owner:" in key for key in actual[readers[0].pk])
    assert calls and max(Counter(calls).values()) == 1
    assert set(calls) <= set(revision.monitoring_periods.values_list("pk", flat=True))
    # A later pass must re-read grants and period content, not reuse this pass's map.
    RoleAssignment.objects.filter(user=readers[0]).delete()
    calls.clear()
    with patch.object(planning, "owners_with_missing_updates", owners):
        _grouped, actual = reconciliation._candidate_records(readers)
    assert actual[readers[0].pk] == {
        item["_key"] for item in collect_open_responsibilities(readers[0], include_internal=True)["tasks"]
    }
    assert calls and max(Counter(calls).values()) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("concurrent", [False, pytest.param(True, marks=pytest.mark.postgres)])
@pytest.mark.parametrize("transfer_point", ["before_collection", "after_collection"])
def test_transfer_during_collection_keeps_the_new_owners_monitoring_tasks_open(
    planning_case, user_factory, monkeypatch, concurrent, transfer_point
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    from django.db import connections

    from governance.models import PerformanceIndicator, PlanningIndicatorCommitment

    old, new = [user_factory(role=Role.GOVERNANCE_MANAGER) for _ in range(2)]
    for reader in (old, new):
        add_team_member(planning_case[2], reader)
    commitment = PlanningIndicatorCommitment.objects.filter(plan_revision=planning_case[-2]).first()
    indicator = commitment.indicator
    indicator.owner = old
    indicator.save()
    planning.sync_indicator_commitment(commitment, planning_case[0])
    revision = approve(planning_case)
    due = revision.monitoring_periods.order_by("period_end").last().period_end
    monkeypatch.setattr(
        "governance.services.responsibilities.timezone.localdate", lambda *args, **kwargs: due
    )
    period_ids = {
        str(pk) for pk in revision.monitoring_periods.filter(state="OPEN").values_list("pk", flat=True)
    }
    assert period_ids
    original_collect = reconciliation.collect_open_responsibilities
    transferred = False
    main = get_ident()
    ready = Event()
    worker_pid, transfers = [], []

    def transfer():
        try:
            changed = PerformanceIndicator.objects.get(pk=indicator.pk)
            changed.owner = new
            if concurrent:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    worker_pid.append(cursor.fetchone()[0])
                ready.set()
            changed.save()
        finally:
            if concurrent:
                connections["default"].close()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def collect(user, **kwargs):
            nonlocal transferred
            move = get_ident() == main and user.pk == new.pk and not transferred
            if move:
                transferred = True

            def commit_transfer():
                if concurrent:
                    from tests.support.lock_order import wait_for_database_lock

                    future = pool.submit(transfer)
                    transfers.append(future)
                    assert ready.wait(10)
                    # Reconciliation owns the graph until it commits. Verify
                    # a real wait instead of waiting for an impossible commit
                    # from inside the transaction that blocks the transfer.
                    wait_for_database_lock(worker_pid[0], future)
                else:
                    transfer()

            if move and transfer_point == "before_collection":
                commit_transfer()
            result = original_collect(user, **kwargs)
            if move and transfer_point == "after_collection":
                commit_transfer()
            return result

        with patch.object(reconciliation, "collect_open_responsibilities", collect):
            result = reconciliation.reconcile_responsibilities({old.pk, new.pk})
        for future in transfers:
            future.result(timeout=30)

    assert transferred and result["failures"] == 0
    reminders = [
        task
        for task in Task.objects.filter(assignee=new, source_type="governance")
        if "planning-period-owner:" in task.source_snapshot.get("responsibility_key", "")
        and task.status not in TERMINAL_TASK_STATUSES
    ]
    assert {task.source_object_id for task in reminders} == period_ids


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_committed_transfer_between_readers_invalidates_period_owner_cache(
    planning_case, user_factory, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import get_ident

    from django.db import connections

    from governance.models import PerformanceIndicator, PlanningIndicatorCommitment
    from tests.support.planning_workspace import add_team_member

    old, new = [user_factory(role=Role.GOVERNANCE_MANAGER) for _ in range(2)]
    for reader in (old, new):
        add_team_member(planning_case[2], reader)
    commitment = PlanningIndicatorCommitment.objects.filter(plan_revision=planning_case[-2]).first()
    indicator = commitment.indicator
    indicator.owner = old
    indicator.save()
    planning.sync_indicator_commitment(commitment, planning_case[0])
    revision = approve(planning_case)
    due = revision.monitoring_periods.order_by("period_end").last().period_end
    monkeypatch.setattr(
        "governance.services.responsibilities.timezone.localdate", lambda *args, **kwargs: due
    )
    original_collect = reconciliation.collect_open_responsibilities
    original_owners = planning.owners_with_missing_updates
    transferred, calculations = [], []
    main = get_ident()

    def transfer():
        try:
            changed = PerformanceIndicator.objects.get(pk=indicator.pk)
            changed.owner = new
            changed.save()  # real source guards, audit and reconciliation, separate connection
        finally:
            connections["default"].close()

    def owners(period):
        if get_ident() == main:
            calculations.append(period.pk)
        return original_owners(period)

    with ThreadPoolExecutor(max_workers=1) as pool:

        def collect(user, **kwargs):
            result = original_collect(user, **kwargs)
            if get_ident() == main and user.pk == old.pk and not transferred:
                transferred.append(True)
                pool.submit(transfer).result(timeout=30)
            return result

        with (
            patch.object(reconciliation, "collect_open_responsibilities", collect),
            patch.object(planning, "owners_with_missing_updates", owners),
        ):
            _grouped, candidates = reconciliation._candidate_records([old, new])
    assert transferred
    assert any("planning-period-owner:" in key for key in candidates[new.pk])
    assert max(Counter(calculations).values()) == 2  # re-read after the committed transfer
