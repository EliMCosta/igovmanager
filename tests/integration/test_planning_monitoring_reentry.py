from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from django.urls import reverse

from governance.models import (
    ICTPlanRevision,
    PlanningAction,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningMonitoringPeriod,
)
from governance.services.planning import (
    carry_over_action_updates,
    create_monitoring_periods,
    exempt_monitoring_actions,
    missing_monitoring_actions,
)
from governance.services.planning_value import linked_project_progress
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _periods(revision):
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    approved, current, *_ = create_monitoring_periods(revision)
    return approved, current


def _update(period, action, manager, status, progress):
    return PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status=status,
        progress_percent=progress,
        narrative="Reported.",
        evidence_url="https://evidence.example.invalid/report",
        updated_by=manager,
    )


def _close(period):
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    period.refresh_from_db()


def _second_action(action, **values):
    return PlanningAction.objects.create(
        plan_revision=action.plan_revision,
        operational_objective=action.operational_objective,
        goal=action.goal,
        code=values.pop("code"),
        title="Second action",
        description="Another action.",
        owner=action.owner,
        planned_start=values.pop("planned_start", action.planned_start),
        planned_end=values.pop("planned_end", action.planned_end),
        **values,
    )


def test_closed_and_not_started_actions_need_no_update(planning_case):
    manager, *_rest, revision, action = planning_case
    closed = _second_action(action, code="ACT-CLOSED")
    later = _second_action(action, code="ACT-LATER", planned_end=revision.end_date)
    approved, current = _periods(revision)
    PlanningAction.objects.filter(pk=later.pk).update(planned_start=current.period_end + timedelta(days=1))
    _update(approved, closed, manager, PlanningActionStatus.COMPLETED, 100)
    _update(approved, action, manager, PlanningActionStatus.ACTIVE, 40)
    _close(approved)

    exempt = exempt_monitoring_actions(current)
    assert set(exempt) == {closed.pk, later.pk}
    assert list(missing_monitoring_actions(current)) == [action]


def test_carry_over_repeats_the_last_approved_update(client, planning_case):
    manager, *_rest, revision, action = planning_case
    approved, current = _periods(revision)
    _update(approved, action, manager, PlanningActionStatus.AT_RISK, 40)
    _close(approved)

    outcome = carry_over_action_updates(current, manager)
    assert [item.pk for item in outcome.succeeded] == [action.pk] and not outcome.failed
    carried = current.action_updates.get(action=action)
    assert (carried.status, carried.progress_percent) == (PlanningActionStatus.AT_RISK, 40)
    assert carried.evidence_url == "https://evidence.example.invalid/report"
    assert not missing_monitoring_actions(current).exists()

    client.force_login(manager)
    url = reverse("management:planning-monitoring-carry-over", args=[current.pk])
    assert client.post(url).status_code == 302
    assert current.action_updates.count() == 1


def test_monitoring_due_date_follows_the_cycle_setting(planning_case):
    _manager, _approver, cycle, *_rest, revision, _action = planning_case
    cycle.monitoring_due_days = 30
    cycle.save(update_fields=["monitoring_due_days"])
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    revision.monitoring_periods.all().delete()
    periods = create_monitoring_periods(revision)
    assert periods
    assert all(period.due_date == period.period_end + timedelta(days=30) for period in periods)


def test_linked_project_progress_is_weighted_by_planned_duration():
    long = SimpleNamespace(planned_start=date(2026, 1, 1), planned_end=date(2026, 12, 31))
    short = SimpleNamespace(planned_start=date(2026, 1, 1), planned_end=date(2026, 1, 31))
    evidence = [{"project": long, "progress": 10}, {"project": short, "progress": 100}]
    assert linked_project_progress(evidence) == round((10 * 365 + 100 * 31) / 396)
    assert linked_project_progress([]) is None


def test_closed_action_stays_exempt_in_later_periods(planning_case):
    manager, *_rest, revision, action = planning_case
    closed = _second_action(action, code="ACT-CLOSED")
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    first, second, third, *_ = create_monitoring_periods(revision)
    _update(first, closed, manager, PlanningActionStatus.COMPLETED, 100)
    _update(first, action, manager, PlanningActionStatus.ACTIVE, 20)
    _close(first)
    _update(second, action, manager, PlanningActionStatus.ACTIVE, 50)
    _close(second)

    assert closed.pk in exempt_monitoring_actions(third)
    assert list(missing_monitoring_actions(third)) == [action]
    outcome = carry_over_action_updates(third, manager)
    assert [item.pk for item in outcome.succeeded] == [action.pk]
    assert third.action_updates.get(action=action).progress_percent == 50


def test_carry_over_refuses_closed_periods_and_skips_hidden_actions(planning_case, user_factory):
    from django.core.exceptions import ValidationError

    manager, *_rest, revision, action = planning_case
    approved, current = _periods(revision)
    _update(approved, action, manager, PlanningActionStatus.ACTIVE, 40)
    _close(approved)
    outsider = user_factory()
    outcome = carry_over_action_updates(current, outsider)
    assert not outcome.succeeded and not outcome.failed
    PlanningMonitoringPeriod.objects.filter(pk=current.pk).update(state="REVIEW")
    current.refresh_from_db()
    with pytest.raises(ValidationError):
        carry_over_action_updates(current, manager)


def test_quarterly_commitments_are_due_in_every_quarterly_period(planning_case):
    from governance.services.planning import applicable_indicator_commitments, due_indicator_commitments

    _manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    _approved, period = _periods(revision)
    commitments = list(applicable_indicator_commitments(revision))
    same_cadence = [
        c
        for c in commitments
        if (c.definition_snapshot.get("periodicity") or {}).get("code")
        == revision.plan.cycle.monitoring_cadence
    ]
    assert same_cadence
    assert {c.pk for c in same_cadence} <= {c.pk for c in due_indicator_commitments(period)}


def test_a_plan_revision_inherits_approved_periods_and_their_updates(planning_case):
    from governance.services.planning import create_plan_revision, submit_plan_revision
    from tests.support.planning import _approve_plan, _decision

    manager, approver, *_rest, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-V1"))
    approved, current, *_ = revision.monitoring_periods.order_by("period_start")
    reported = _update(approved, action, manager, PlanningActionStatus.AT_RISK, 40)
    _close(approved)

    successor = create_plan_revision(revision.plan, manager)
    # Approval supersedes the previous revision, then creates the new one's periods.
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    ICTPlanRevision.objects.filter(pk=successor.pk).update(state="APPROVED")
    successor.refresh_from_db()
    create_monitoring_periods(successor)
    # The approved month is not reopened; monitoring resumes with the next one.
    dates = set(successor.monitoring_periods.values_list("period_start", "period_end"))
    assert (approved.period_start, approved.period_end) not in dates
    assert (current.period_start, current.period_end) in dates
    following = successor.monitoring_periods.get(period_start=current.period_start)
    next_action = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    assert list(missing_monitoring_actions(following)) == [next_action]
    outcome = carry_over_action_updates(following, manager)
    assert [item.pk for item in outcome.succeeded] == [next_action.pk]
    carried = following.action_updates.get(action=next_action)
    assert (carried.status, carried.progress_percent) == (PlanningActionStatus.AT_RISK, 40)

    carried.delete()
    PlanningActionUpdate.objects.filter(pk=reported.pk).update(status=PlanningActionStatus.COMPLETED)
    assert next_action.pk in exempt_monitoring_actions(following)
    assert not missing_monitoring_actions(following).exists()
