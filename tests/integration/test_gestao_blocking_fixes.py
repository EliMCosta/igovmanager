from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import Role
from governance.models import (
    ContinuityPlan,
    Contract,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    MeasurementState,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.services.oversight import (
    approve_supplier_evaluation,
    complete_supplier_action,
    return_continuity_plan,
    return_measurement,
    submit_continuity_plan,
    submit_measurement,
    submit_supplier_evaluation,
)
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import plan_execution
from work.execution import planning_link_required
from work.models import Task
from work.reconciliation import reconcile_responsibilities


@pytest.mark.django_db
def test_supplier_action_plan_completes_without_a_plan_action_link(unit, user_factory):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier without plan link")
    Contract.objects.create(number="91", year=2026, object="Managed service", supplier=supplier, unit=unit)
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=evaluator,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Follow-up required.",
        action_plan="Review the monthly follow-up.",
        action_due=timezone.localdate() + timedelta(days=10),
    )
    submit_supplier_evaluation(evaluation, evaluator, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)

    completed = complete_supplier_action(
        evaluation, evaluator, responsible=evaluator, notes="Done.", evidence_url="https://evidence.example/1"
    )

    assert completed.action_completed_at is not None


@pytest.mark.django_db
def test_returned_measurement_and_continuity_plan_tasks_show_no_plan_link_banner(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Synced task service", service_type=ServiceType.TECHNICAL, description="Service", unit=unit
    )
    indicator = PerformanceIndicator.objects.create(
        code="SYNC-KPI",
        name="Indicator with synced task",
        description="Test indicator",
        unit=unit,
        owner=author,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Manual measurement.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("94"),
        measured_by=author,
    )
    submit_measurement(measurement, author, reviewer)
    return_measurement(measurement, reviewer, reason="Detail the source.")
    plan = ContinuityPlan.objects.create(
        code="PC-SYNC",
        title="Plan with synced task",
        service=service,
        unit=unit,
        owner=author,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, author, reviewer)
    return_continuity_plan(plan, reviewer, reason="Detail the procedure.")
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.RETURNED

    reconcile_responsibilities({author.pk})

    tasks = list(Task.objects.filter(source_managed=True, assignee=author))
    labels = {task.source_snapshot.get("model_label") for task in tasks}
    assert {"governance.indicatormeasurement", "governance.continuityplan"} <= labels
    assert not [task for task in tasks if planning_link_required(task)]


@pytest.mark.django_db
def test_personnel_action_is_named_by_code_and_title(unit):
    from governance.models import PlanningPersonnelAction

    assert str(PlanningPersonnelAction(code="PA-1", title="Train the team")) == "PA-1 \u2014 Train the team"


@pytest.mark.django_db
def test_continuity_plan_form_reports_the_target_without_the_raw_constraint(unit, user_factory):
    from governance.forms import ContinuityPlanForm

    form = ContinuityPlanForm(
        data={
            "code": "PC-X",
            "title": "No target",
            "owner": user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit).pk,
        }
    )
    assert not form.is_valid()
    assert "service" in form.errors
    assert "continuity_exactly_one_target" not in str(form.errors)


def test_api_validation_errors_are_flattened_to_text():
    from django.core.exceptions import ValidationError as DjangoValidationError
    from rest_framework.exceptions import ValidationError as APIValidationError

    from governance.management_views.common import _api_error_message

    assert (
        _api_error_message(APIValidationError("Needs an approved agreement."))
        == "Needs an approved agreement."
    )
    assert (
        _api_error_message(APIValidationError({"agreement": ["Not approved."], "title": ["Required."]}))
        == "Not approved.; Required."
    )
    assert _api_error_message(DjangoValidationError("Plain.")) == "Plain."
