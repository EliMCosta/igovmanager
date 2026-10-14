"""Execution monitoring of the monitor-and-improve workflows (GOVTIC-6), observed from real services."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.models import ExecutionState, OperationalEvent, ProcessExecution
from governance.services import bpm, pdca
from governance.services import process_execution as monitoring
from governance.services import service_management as services
from tests.support.bpm import actors as _actors
from tests.support.bpm import approve, start
from tests.support.bpm import process as _process
from tests.support.it_processes import make_process
from tests.support.planning_workspace import planning_case as _planning_case

pytestmark = pytest.mark.django_db
actors, process, planning_case = _actors, _process, _planning_case


def _tasks(process_key):
    return Counter(
        OperationalEvent.objects.filter(process_key=process_key).values_list("task_key", "unit_id")
    )


def test_urgent_authorization_is_observed_until_its_decision(planning_case):
    manager, approver, *_rest, action = planning_case

    def request():
        return pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Demonstrated urgency",
            scope=action.execution_scope,
            regularize_by=timezone.localdate() + timedelta(days=5),
        )

    expired = request()
    m.PlanningExecutionAuthorization.objects.filter(pk=expired.pk).update(
        regularize_by=timezone.localdate() - timedelta(days=1)
    )
    pdca.schedule_authorization_alerts()
    approved = request()
    pdca.decide_authorization(
        actor=approver,
        authorization=approved,
        approve=True,
        reference="URG-OBSERVED",
        evidence_url="https://minutes.example.invalid/urgent",
    )
    rows = ProcessExecution.objects.filter(process_key="execution-authorization")
    lapsed, decided = (rows.get(subject_id=str(item.pk)) for item in (expired, approved))
    assert (lapsed.state, lapsed.path) == (ExecutionState.CANCELLED, "alerts")
    assert (decided.state, decided.outcome, decided.path, decided.coverage) == (
        ExecutionState.COMPLETED,
        "APPROVED",
        "decide",
        "FULL",
    )
    assert decided.unit_id == action.plan_revision.plan.unit_id
    assert list(decided.occurrences.values_list("activity", flat=True)) == ["decide"]


def test_improvement_cycle_is_observed_by_stage_within_cycle_visibility(actors, process, other_unit):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    for operation in ("defer", "resume", "cancel"):
        cycle.refresh_from_db()
        bpm.transition(author, cycle, operation, evidence="Budget review", version=cycle.version)
    execution = ProcessExecution.objects.get(process_key="process-improvement", subject_id=str(cycle.pk))
    assert (execution.state, execution.path, execution.unit_id) == (
        ExecutionState.CANCELLED,
        "cancel",
        process.unit_id,
    )
    assert list(execution.occurrences.values_list("activity", "responsible_id")) == [
        ("analyze", author.pk),
        ("design", author.pk),
        ("resume", author.pk),
        ("design", author.pk),
    ]
    monitoring.reconcile()
    execution.refresh_from_db()
    assert execution.divergence == ""

    # A participant outside the reader's processes hides the cycle, and so its execution.
    assert list(monitoring.executions(reviewer, "process-improvement")) == [execution]
    cycle.participants.add(make_process(other_unit, author, code="OUTSIDE"))
    assert not monitoring.executions(reviewer, "process-improvement").exists()


def test_monitoring_maintenance_counts_corrections_measurements_targets_and_improvements(
    actors, process, unit, user_factory
):
    author, _reviewer = actors
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)  # targets need global scope
    process.workflow_keys = ["process-improvement"]
    process.save()
    first = start(author, process)
    execution = ProcessExecution.objects.get(process_key="process-improvement", subject_id=str(first.pk))
    monitoring.correct_event(
        execution.events.first(), author, occurred_at=timezone.now() - timedelta(hours=1), reason="Minutes."
    )
    for days in (5, 7, None):
        monitoring.set_targets(manager, "process-improvement", {"analyze": days})
    indicator = m.PerformanceIndicator.objects.create(
        code="PI-STARTED",
        name="Improvements started",
        description="Started cycles",
        unit=unit,
        process=process,
        owner=author,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=m.ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="COUNT", defaults={"label": "Count"}
        )[0],
        direction="AT_LEAST",
        target_value=Decimal("1"),
        periodicity="MONTHLY",
        calculation_method="Observed executions",
    )
    m.IndicatorOperationalSource.objects.create(
        indicator=indicator, measure="STARTED", workflow_key="process-improvement", created_by=author
    )
    today = timezone.localdate()
    monitoring.prepare_measurement(indicator, author, today - timedelta(days=10), today - timedelta(days=1))
    first.refresh_from_db()
    bpm.transition(author, first, "cancel", evidence="Superseded", version=first.version)
    bpm.start(
        author,
        process,
        title="Shorten analysis",
        problem="Analysis takes too long",
        expected_outcome="Faster cycles",
        due_date=today + timedelta(days=30),
        origin_operation=("process-improvement", "STARTED", today - timedelta(days=10), today),
    )

    key = "execution-monitoring-maintenance"
    assert _tasks(key) == {
        (f"{key}-correct-correct", unit.pk): 1,
        (f"{key}-measure-measure", unit.pk): 1,
        (f"{key}-target-target", None): 3,  # created, changed, removed
        (f"{key}-improve-improve", unit.pk): 1,  # only the cycle opened from a deviation
    }
    assert monitoring.recover() == 0
    assert monitoring.operations(author, key).count() == 3  # targets have no unit: global readers only


def test_service_improvements_are_counted_per_task(actors, unit):
    author, reviewer = actors
    defaults = {
        "title": "Restore response time",
        "owner": author,
        "unit": unit,
        "expected_result": "Stable service",
        "due_date": timezone.localdate() + timedelta(days=10),
    }
    item, _created = services.open_improvement(source_key="manual:observed", defaults=defaults)
    services.open_improvement(source_key="observation:observed", defaults=defaults)
    services.create_improvement_task(actor=author, record=item)
    services.start_treatment(actor=author, record=item)
    services.record_improvement_action(actor=author, record=item, notes="Added capacity")
    services.verify_record(actor=reviewer, record=item, notes="Response time restored", effective=True)

    assert _tasks("service-improvement") == {
        ("service-improvement-assess-1", unit.pk): 1,
        ("service-improvement-open-1", unit.pk): 1,
        ("service-improvement-assign-1", unit.pk): 1,
        ("service-improvement-deliver-1", unit.pk): 2,
        ("service-improvement-verify-1", unit.pk): 1,
    }
    assert not ProcessExecution.objects.filter(process_key="service-improvement").exists()
