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


def test_a_plan_revision_resumes_monitoring_after_the_last_approved_period(planning_case):
    from governance.services.planning import (
        _supersede_approved_plan_revisions,
        create_plan_revision,
        submit_plan_revision,
    )
    from tests.support.planning import _approve_plan, _decision

    manager, approver, *_rest, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-V1"))
    # The first month was never approved; the second was.
    skipped, approved, current, *_ = revision.monitoring_periods.order_by("period_start")
    reported = _update(approved, action, manager, PlanningActionStatus.AT_RISK, 40)
    _close(approved)

    successor = create_plan_revision(revision.plan, manager)
    _supersede_approved_plan_revisions(revision.plan)
    ICTPlanRevision.objects.filter(pk=successor.pk).update(state="APPROVED")
    successor.refresh_from_db()
    create_monitoring_periods(successor)
    # Neither the approved month nor the older open one comes back; monitoring resumes after them.
    skipped.refresh_from_db()
    assert skipped.state == "CANCELLED"
    first = successor.monitoring_periods.order_by("period_start").first()
    assert (first.period_start, first.period_end) == (current.period_start, current.period_end)
    next_action = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    assert list(missing_monitoring_actions(first)) == [next_action]
    outcome = carry_over_action_updates(first, manager)
    assert [item.pk for item in outcome.succeeded] == [next_action.pk]
    carried = first.action_updates.get(action=next_action)
    assert (carried.status, carried.progress_percent) == (PlanningActionStatus.AT_RISK, 40)

    carried.delete()
    PlanningActionUpdate.objects.filter(pk=reported.pk).update(status=PlanningActionStatus.COMPLETED)
    assert next_action.pk in exempt_monitoring_actions(first)
    assert not missing_monitoring_actions(first).exists()


def test_an_annual_indicator_in_a_quarterly_plan_is_measured_and_its_period_closes(planning_case):
    from governance.models import (
        ICTStrategicObjectiveVersion,
        PlanningCycle,
        PlanningIndicatorCommitment,
        PlanningObjectiveUpdate,
    )
    from governance.services.planning import (
        applicable_indicator_commitments,
        due_indicator_commitments,
        measurement_window,
        set_planning_indicator_measurement,
        submit_plan_revision,
    )
    from tests.support.planning import _approve_plan, _decision, submit_ended_period

    manager, approver, cycle, *_rest, revision, action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(monitoring_cadence="QUARTERLY")
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-ANNUAL"))
    for commitment in applicable_indicator_commitments(revision):
        snapshot = {**commitment.definition_snapshot, "periodicity": {"code": "ANNUAL", "label": "Annual"}}
        PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(definition_snapshot=snapshot)
    first, *_middle, period = revision.monitoring_periods.order_by("period_start")[:4]
    commitments = due_indicator_commitments(period)
    assert commitments
    for objective in ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision):
        PlanningObjectiveUpdate.objects.create(
            period=period,
            objective_version=objective,
            status="ACTIVE",
            progress_percent=0,
            narrative="In progress",
            updated_by=manager,
        )
    _update(period, action, manager, PlanningActionStatus.ACTIVE, 25)
    for commitment in commitments:
        # The measurement covers the indicator's year, not just the quarter.
        assert measurement_window(commitment, period) == (first.period_start, period.period_end)
        set_planning_indicator_measurement(
            period, manager, commitment=commitment, actual_value=99, narrative="Annual result"
        )
    submitted = submit_ended_period(period, manager, approver, lessons_learned="Measure yearly.")
    assert submitted.state == "REVIEW"


def test_overdue_alerts_follow_updates_approved_under_the_revised_plan(planning_case):
    from django.utils import timezone

    from core.models import Notification
    from governance.models import ICTPlan, PlanningMilestone
    from governance.services.planning import schedule_planning_alerts
    from tests.support.planning_workspace import revise

    manager, *_rest, revision, action = planning_case
    PlanningMilestone.objects.create(
        plan_revision=revision,
        action=action,
        title="Delivered",
        due_date=action.planned_end,
        acceptance_criteria="Done.",
    )
    approved, _current = _periods(revision)
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    _update(approved, action, manager, PlanningActionStatus.COMPLETED, 100)
    _close(approved)
    successor = revise(revision, manager)
    cloned = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    milestone = PlanningMilestone.objects.get(action=cloned)
    yesterday = timezone.localdate() - timedelta(days=1)
    PlanningAction.objects.filter(pk=cloned.pk).update(planned_end=yesterday)
    PlanningMilestone.objects.filter(pk=milestone.pk).update(due_date=yesterday)
    schedule_planning_alerts()
    assert not Notification.objects.filter(
        dedup_key__startswith=f"planning-action-overdue:{cloned.pk}:"
    ).exists()
    assert not Notification.objects.filter(
        dedup_key__startswith=f"planning-milestone-overdue:{milestone.pk}:"
    ).exists()


def test_monthly_periods_keep_the_plan_start_day(planning_case):
    from governance.models import PlanningCycle

    _manager, _approver, cycle, *_rest, revision, _action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(monitoring_cadence="MONTHLY")
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state="APPROVED", start_date=date(2026, 1, 31), end_date=date(2027, 1, 30)
    )
    revision.refresh_from_db()
    revision.monitoring_periods.all().delete()
    periods = create_monitoring_periods(revision)
    spans = [(period.period_start, period.period_end) for period in periods]
    assert len(spans) == 12
    assert spans[:3] == [
        (date(2026, 1, 31), date(2026, 2, 27)),
        (date(2026, 2, 28), date(2026, 3, 30)),
        (date(2026, 3, 31), date(2026, 4, 29)),
    ]
    assert spans[-1] == (date(2026, 12, 31), date(2027, 1, 30))


def test_revised_plan_period_preserves_the_measurement_the_supersede_cancelled(planning_case):
    from django.core.exceptions import ValidationError

    from governance.models import IndicatorMeasurement
    from governance.services.planning import (
        create_plan_revision,
        due_indicator_commitments,
        set_planning_indicator_measurement,
        submit_plan_revision,
    )
    from tests.support.planning import _approve_plan, _decision

    manager, approver, *_rest, revision, _action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-R1"))
    first = revision.monitoring_periods.order_by("period_start").first()
    commitment = due_indicator_commitments(first)[0]
    draft = set_planning_indicator_measurement(first, manager, commitment=commitment, actual_value=50)
    successor = submit_plan_revision(create_plan_revision(revision.plan, manager), manager, approver)
    if successor.state != "APPROVED":
        _approve_plan(successor, approver, **_decision("ATA-R2"))
    assert IndicatorMeasurement.objects.get(pk=draft.measurement_id).state == "CANCELLED"
    # The recreated period holds the same window, but keeps its own measurement (G06).
    again = PlanningMonitoringPeriod.objects.get(plan_revision=successor, period_start=first.period_start)
    link = set_planning_indicator_measurement(
        again, manager, commitment=due_indicator_commitments(again)[0], actual_value=55
    )
    measurement = IndicatorMeasurement.objects.get(pk=link.measurement_id)
    assert measurement.pk != draft.measurement_id
    assert (measurement.state, measurement.actual_value, measurement.source_monitoring_period) == (
        "DRAFT",
        55,
        again,
    )
    historical = IndicatorMeasurement.objects.get(pk=draft.measurement_id)
    assert (historical.state, historical.actual_value, historical.source_monitoring_period) == (
        "CANCELLED",
        50,
        first,
    )
    draft.refresh_from_db()
    assert draft.measurement_id == historical.pk
    with pytest.raises(ValidationError, match="immutable"):
        historical.save()
    # A later edit must select the live measurement, not its cancelled predecessor.
    updated = set_planning_indicator_measurement(
        again, manager, commitment=due_indicator_commitments(again)[0], actual_value=60
    )
    assert updated.measurement_id == measurement.pk
    historical.refresh_from_db()
    assert historical.actual_value == 50
    # The database still enforces uniqueness for live measurements, including concurrent inserts.
    from django.db import IntegrityError, transaction

    duplicate = IndicatorMeasurement(
        **{
            field.attname: getattr(measurement, field.attname)
            for field in measurement._meta.concrete_fields
            if not field.primary_key
        }
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        IndicatorMeasurement.objects.bulk_create([duplicate])


def test_final_period_of_an_uneven_plan_measures_a_multi_period_indicator(planning_case):
    from governance.models import PlanningCycle, PlanningIndicatorCommitment
    from governance.services.planning import (
        _add_months,
        applicable_indicator_commitments,
        due_indicator_commitments,
        measurement_window,
        set_planning_indicator_measurement,
        submit_plan_revision,
    )
    from tests.support.planning import _approve_plan, _decision

    manager, approver, cycle, *_rest, revision, _action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(monitoring_cadence="QUARTERLY")
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-18M"))
    revision.refresh_from_db()
    # 18 months, quarterly: an annual indicator falls due in quarter 4 and in the final quarter 6.
    PlanningMonitoringPeriod.objects.filter(plan_revision=revision).delete()
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        end_date=_add_months(revision.start_date, 18) - timedelta(days=1)
    )
    revision.refresh_from_db()
    periods = create_monitoring_periods(revision)
    for commitment in applicable_indicator_commitments(revision):
        snapshot = {**commitment.definition_snapshot, "periodicity": {"code": "ANNUAL", "label": "Annual"}}
        PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(definition_snapshot=snapshot)
    fourth, final = periods[3], periods[5]
    for commitment in due_indicator_commitments(fourth):
        set_planning_indicator_measurement(fourth, manager, commitment=commitment, actual_value=90)
    for commitment in due_indicator_commitments(final):
        # The short last span starts where the fourth quarter's ended (G16).
        assert measurement_window(commitment, final) == (periods[4].period_start, final.period_end)
        set_planning_indicator_measurement(final, manager, commitment=commitment, actual_value=95)
