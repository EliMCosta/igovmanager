from datetime import timedelta
from decimal import Decimal

import pytest

from governance.models import (
    ICTPlan,
    ICTPlanRevision,
    PlanningActionStatus,
    PlanningActionUpdate,
    PlanningMonitoringPeriod,
)
from governance.services.planning import create_monitoring_periods
from governance.services.planning_workspace import execution_panel
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def test_execution_panel_reads_the_latest_approved_period(planning_case):
    manager, _approver, cycle, _foundation, _need, revision, action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    assert execution_panel(manager, [cycle]) is None

    period = create_monitoring_periods(revision)[0]
    PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status=PlanningActionStatus.AT_RISK,
        progress_percent=30,
        narrative="Delayed supplier.",
        updated_by=manager,
    )
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")

    panel = execution_panel(manager, [cycle], today=action.planned_end + timedelta(days=1))
    counts = {row["key"]: row["count"] for row in panel["statuses"]}
    assert counts[PlanningActionStatus.AT_RISK] >= 1
    assert panel["overdue"] >= 1
    assert panel["plans"] == 1
    assert isinstance(panel["budget_planned"], Decimal)


def test_execution_panel_counts_budget_once_per_cycle(planning_case):
    from datetime import date

    manager, _approver, cycle, _foundation, _need, revision, _action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    period = create_monitoring_periods(revision)[0]
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    item = revision.planningbudgetitems.get()
    in_year = date(item.fiscal_year, 6, 30)
    assert execution_panel(manager, [cycle], today=in_year)["budget_planned"] == item.planned_amount
    # Tactical plans detail the strategy's envelopes, so strategic items stay out of the total.
    ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    assert execution_panel(manager, [cycle], today=in_year)["budget_planned"] == 0


def _revise(revision, manager):
    """A new approved revision of the plan, as approval leaves it: the old one superseded."""
    from governance.services.planning import _supersede_approved_plan_revisions, create_plan_revision

    successor = create_plan_revision(revision.plan, manager)
    _supersede_approved_plan_revisions(revision.plan)
    ICTPlanRevision.objects.filter(pk=successor.pk).update(state="APPROVED")
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=successor)
    successor.refresh_from_db()
    create_monitoring_periods(successor)
    return successor


def test_execution_panel_keeps_the_approved_history_after_a_plan_revision(planning_case):
    from datetime import date

    from governance.models import (
        PlanningBudgetExecution,
        PlanningImprovement,
        PlanningManagementReview,
        PlanningObjectiveUpdate,
    )
    from governance.services.pdca import governance_attention

    manager, _approver, cycle, _foundation, _need, revision, action = planning_case
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    period = create_monitoring_periods(revision)[0]
    PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status=PlanningActionStatus.AT_RISK,
        progress_percent=30,
        narrative="Delayed supplier.",
        updated_by=manager,
    )
    item = revision.planningbudgetitems.get()
    PlanningBudgetExecution.objects.create(
        period=period,
        budget_item=item,
        committed_amount=Decimal("400"),
        executed_amount=Decimal("400"),
        updated_by=manager,
    )
    PlanningObjectiveUpdate.objects.create(
        period=period,
        objective_version=revision.ict_objective_versions.get(),
        status="ACTIVE",
        progress_percent=45,
        narrative="On course.",
        updated_by=manager,
    )
    review = PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Supplier late",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Escalate the supplier",
        updated_by=manager,
    )
    PlanningImprovement.objects.create(
        review=review, description="Escalate", owner=manager, due_date=action.planned_end
    )
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    in_year = date(item.fiscal_year, 6, 30)
    before = execution_panel(manager, [cycle], today=in_year)

    successor = _revise(revision, manager)
    # The open improvement of the superseded revision stays counted, on the plan's current revision.
    [row] = governance_attention(manager, cycles=[cycle])
    assert (row["revision"], row["improvements"]) == (successor, 1)
    after = execution_panel(manager, [cycle], today=in_year)
    assert after is not None
    counts = {row["key"]: row["count"] for row in after["statuses"]}
    assert counts[PlanningActionStatus.AT_RISK] == 1
    assert after["objective_progress"] == 45
    assert after["budget_executed"] == before["budget_executed"] == Decimal("400")


@pytest.mark.postgres
def test_execution_panel_history_after_a_plan_revision_on_postgres(planning_case):
    # The chain lookups and grouped counts above, on the production database.
    test_execution_panel_keeps_the_approved_history_after_a_plan_revision(planning_case)
