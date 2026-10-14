from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import ModuleConfiguration, Role
from governance.models import (
    ContinuityExercise,
    ContinuityPlan,
    ExerciseOutcome,
    OperationalEvent,
    ProcessExecution,
    ReferenceValueKind,
    RiskStatus,
    Service,
    ServiceType,
)
from governance.services import process_execution as monitoring
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution
from tests.support.risk_governance import create_risk

pytestmark = pytest.mark.django_db
KEYS = ("risk-assessment", "continuity-plans", "continuity-exercises")


def _cycles(record, process_key):
    return list(
        ProcessExecution.objects.filter(process_key=process_key, subject_id=str(record.pk)).order_by("cycle")
    )


def _visits(execution):
    return list(execution.occurrences.order_by("entered_at", "pk").values_list("activity", "responsible_id"))


def _diverged():
    return list(
        ProcessExecution.objects.filter(process_key__in=KEYS).exclude(divergence="").values_list("divergence")
    )


def _plan(unit, owner, code="PC-MON"):
    service = Service.objects.create(
        name=f"Service {code}", service_type=ServiceType.TECHNICAL, description="Technical service", unit=unit
    )
    return ContinuityPlan.objects.create(
        code=code,
        title="Authentication recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )


def _exercise(plan, lead):
    return ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=lead,
    )


def test_risk_assessment_runs_until_the_response_is_in_force_and_a_review_starts_over(unit, user_factory):
    from governance.services.risks import assess_risk

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    # Without the Planning module in use, treatment starts without a planning action.
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["planning"]})
    assess_risk(risk, owner, status=RiskStatus.TREATING, rationale="Treatment started.")
    assess_risk(risk, owner, status=RiskStatus.MONITORING, rationale="Redundancy in place.")
    assess_risk(risk, owner, status=RiskStatus.OPEN, rationale="New threat data.")
    assess_risk(risk, owner, status=RiskStatus.CLOSED, rationale="The dependency was retired.")

    first, second = _cycles(risk, "risk-assessment")
    assert (first.state, first.outcome, first.path, first.coverage) == (
        "COMPLETED",
        "MONITORING",
        "monitor",
        "FULL",
    )
    assert _visits(first) == [("assess", owner.pk), ("treat", owner.pk)]
    assert (second.cycle, second.predecessor_id, second.unit_id) == (2, first.pk, unit.pk)
    assert (second.state, second.outcome, second.path) == ("COMPLETED", "CLOSED", "close")
    assert _visits(second) == [("assess", owner.pk)]
    monitoring.reconcile()  # the planning fixture's plan is forced to APPROVED, flagged on its own execution
    assert not _diverged()


def test_risk_treatment_counts_plans_referrals_returns_follow_up_and_inclusion(
    unit, other_unit, user_factory
):
    from governance.services import institutional_risks as risks
    from governance.services.risks import risk_managers
    from tests.support.work import grant_work_management
    from work.services import transition_task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER)  # organizational management includes risks
    recorder = user_factory(role=Role.GOVERNANCE_MANAGER)
    risk = create_risk(unit, owner)
    risks.institutionalize(risk, owner)
    grant_work_management(owner)
    due = timezone.localdate() + timedelta(days=5)
    task = risks.add_treatment_task(
        risk, owner, title="Deploy redundancy", description="Second site", assignee=owner, due_date=due
    )
    transition_task(task=task, actor=owner, action="start")
    transition_task(task=task, actor=owner, action="done", justification="Deployed and checked.")
    cancelled = risks.add_treatment_task(
        risk, owner, title="Buy spares", description="Spare disks", assignee=owner, due_date=due
    )
    risks.cancel_treatment_task(risk, owner, action=cancelled.risk_treatment_action, reason="Not needed.")
    referral = risks.send_treatment(
        risk, owner, authority="Committee", reference="P-1", expected_on=timezone.localdate()
    )
    assert recorder in risk_managers(risk, exclude=[owner.pk])
    risks.schedule_referral_followups()
    risks.return_treatment(
        referral, recorder, outcome="RETURNED", decided_on=timezone.localdate(), notes="Detail the cost."
    )

    counted = OperationalEvent.objects.filter(process_key="risk-treatment")
    assert sorted(counted.values_list("task_key", flat=True)) == [
        "risk-treatment-alert-1",
        "risk-treatment-decide-1",
        "risk-treatment-follow-1",
        "risk-treatment-include-manual",
        "risk-treatment-plan-1",
        "risk-treatment-plan-1",
        "risk-treatment-plan-1",
        "risk-treatment-refer-1",
    ]
    assert set(counted.values_list("unit_id", flat=True)) == {unit.pk}
    assert monitoring.recover() == 0  # every operation was counted live, once
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    assert not monitoring.operations(outsider, "risk-treatment").exists()


def test_continuity_plan_approval_cycles_restart_when_an_exercise_falls_short(unit, user_factory):
    from governance.services.oversight import (
        approve_continuity_plan,
        complete_continuity_exercise,
        reassign_continuity_plan,
        retire_continuity_plan,
        return_continuity_plan,
        submit_continuity_plan,
    )

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    substitute = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = _plan(unit, owner)
    submit_continuity_plan(plan, owner, reviewer)
    reassign_continuity_plan(plan, owner, substitute, reason="Reviewer on leave.")
    return_continuity_plan(plan, substitute, reason="Add the recovery contacts.")
    submit_continuity_plan(plan, owner, substitute)
    approve_continuity_plan(plan, substitute)
    plan_execution(continuity=plan)
    complete_continuity_exercise(
        _exercise(plan, owner),
        owner,
        outcome=ExerciseOutcome.FAILED,
        occurred_on=timezone.localdate(),
        findings="The restore failed.",
    )
    retire_continuity_plan(plan, owner, reason="Service decommissioned.")

    approved, revision = _cycles(plan, "continuity-plans")
    assert (approved.state, approved.outcome, approved.path, approved.rework_count) == (
        "COMPLETED",
        "APPROVED",
        "review",
        1,
    )
    assert _visits(approved) == [
        ("prepare", owner.pk),
        ("review", substitute.pk),  # the reassignment moved the open review to the new reviewer
        ("prepare", owner.pk),
        ("review", substitute.pk),
    ]
    assert (revision.cycle, revision.predecessor_id) == (2, approved.pk)
    assert (revision.state, revision.path) == ("CANCELLED", "retire")
    assert _visits(revision) == [("prepare", owner.pk)]
    monitoring.reconcile()  # the planning fixture's plan is forced to APPROVED, flagged on its own execution
    assert not _diverged()


def test_continuity_exercise_runs_from_planning_to_its_result(unit, user_factory):
    from governance.services.oversight import (
        approve_continuity_plan,
        cancel_continuity_exercise,
        complete_continuity_exercise,
        submit_continuity_plan,
    )

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    lead = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = _plan(unit, owner)
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan_execution(continuity=plan)
    held, dropped = _exercise(plan, lead), _exercise(plan, lead)
    complete_continuity_exercise(
        held, lead, outcome=ExerciseOutcome.SUCCESS, occurred_on=timezone.localdate()
    )
    cancel_continuity_exercise(dropped, owner, reason="Rescheduled with the supplier.")

    (done,) = _cycles(held, "continuity-exercises")
    (cancelled,) = _cycles(dropped, "continuity-exercises")
    assert (done.state, done.outcome, done.path, done.unit_id) == (
        "COMPLETED",
        "SUCCESS",
        "complete",
        unit.pk,
    )
    assert _visits(done) == [("prepare", lead.pk)]
    assert (cancelled.state, cancelled.path) == ("CANCELLED", "cancel")
    monitoring.reconcile()  # the planning fixture's plan is forced to APPROVED, flagged on its own execution
    assert not _diverged()
