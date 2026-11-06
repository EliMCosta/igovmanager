from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, Notification, Role, RoleAssignment
from governance.models import (
    AcceptanceRecommendation,
    Contract,
    ContractPerformanceReview,
    ICTStrategicObjective,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    MeasurementResult,
    MeasurementState,
    PerformanceIndicator,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.services.oversight import (
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    reassign_measurement,
    return_measurement,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from tests.support.client import without_analysis, without_analysis_html
from tests.support.contract_integrity import month_period
from tests.support.governance_oversight import reference as reference
from tests.support.planning_helpers import plan_execution as plan_execution


@pytest.mark.django_db
def test_manual_indicator_measurement_has_result_and_segregated_approval(client, unit, user_factory):
    measurer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Institutional portal",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="DISP",
        name="Monthly availability",
        description="Availability reported by the manager.",
        unit=unit,
        owner=measurer,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.50"),
        warning_value=Decimal("99.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available hours divided by planned hours.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.20"),
        measured_by=measurer,
    )
    client.force_login(approver)
    rejected_delete = client.delete(f"/api/v1/management/measurements/{measurement.pk}/")
    assert rejected_delete.status_code == 403
    assert IndicatorMeasurement.objects.filter(pk=measurement.pk).exists()
    assert measurement.result == MeasurementResult.WARNING
    plan_execution(indicator=measurement.indicator)
    type(measurer).objects.filter(pk=measurer.pk).update(first_name="Mara", last_name="Souza")
    measurer.refresh_from_db()
    submit_measurement(measurement, measurer, approver)
    # The reviewer is told who submitted by name, not by login.
    assert Notification.objects.get(recipient=approver).message.startswith("Mara Souza submitted")
    with pytest.raises(ValidationError):
        approve_measurement(measurement, measurer)
    approve_measurement(measurement, approver)
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.APPROVED
    assert measurement.approved_by == approver
    measurement.notes = "Change attempt"
    with pytest.raises(ValidationError):
        measurement.save()
    indicator.target_value = Decimal("99.60")
    with pytest.raises(ValidationError):
        indicator.save()
    indicator.refresh_from_db()
    indicator.direction = IndicatorDirection.AT_MOST
    with pytest.raises(ValidationError):
        indicator.save()
    indicator.refresh_from_db()
    alternate_service = Service.objects.create(
        name="Alternative institutional portal",
        service_type=ServiceType.BUSINESS,
        description="Another service in the same scope.",
        unit=unit,
    )
    indicator.service = alternate_service
    with pytest.raises(ValidationError):
        indicator.save()
    client.force_login(measurer)
    detail = client.get(reverse("management:indicator-detail", args=[indicator.pk]))
    assert detail.status_code == 200
    # Values show their significant places, not the stored decimal scale.
    content = detail.content.decode()
    assert "99.5" in content and "99.5000" not in content and "99.2000" not in content


@pytest.mark.django_db
def test_custom_indicator_roles_can_submit_and_approve_in_their_own_scopes(client, unit, user_factory):
    author_role = AccessRole.objects.create(
        code="INDICATOR_AUTHOR_ONLY",
        name="Indicator author",
        description="Records and submits measurements.",
    )
    author_role.capabilities.add(
        *Capability.objects.filter(code__in={"governance.indicators.read", "governance.indicators.update"})
    )
    reviewer_role = AccessRole.objects.create(
        code="INDICATOR_REVIEWER_ONLY",
        name="Indicator reviewer",
        description="Reviews submitted measurements.",
    )
    reviewer_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "governance.indicators.read",
                "governance.indicators.review",
                "governance.indicators.approve",
            }
        )
    )
    author = user_factory(role=None)
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=author, role=author_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer, role=reviewer_role, unit=unit)
    service = Service.objects.create(
        name="Service with segregated roles",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="SEGREGATED-KPI",
        name="Indicator with segregated roles",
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
        actual_value=Decimal("96"),
        measured_by=author,
    )

    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, author, reviewer)
    client.force_login(reviewer)
    approved = client.post(f"/api/v1/management/measurements/{measurement.pk}/approve/")

    assert approved.status_code == 200
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.APPROVED
    assert measurement.approved_by == reviewer


@pytest.mark.django_db
def test_measurement_can_be_reassigned_returned_resubmitted_and_is_fully_audited(unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    first_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    administrator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    unauthorized = user_factory(role=Role.VIEWER, unit=unit)
    service = Service.objects.create(
        name="Service with editorial cycle",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="CICLO-KPI",
        name="Indicator with full cycle",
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

    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, author, first_reviewer)
    with pytest.raises(ValidationError, match="designated reviewer"):
        approve_measurement(measurement, second_reviewer)
    with pytest.raises(ValidationError, match="permission to reassign"):
        reassign_measurement(
            measurement,
            unauthorized,
            second_reviewer,
            reason="Queue redistribution.",
        )
    with pytest.raises(ValidationError, match="reason"):
        reassign_measurement(measurement, administrator, second_reviewer, reason="")

    reassign_measurement(
        measurement,
        administrator,
        second_reviewer,
        reason="Vacation cover for the initial reviewer.",
    )
    with pytest.raises(ValidationError, match="designated reviewer"):
        return_measurement(measurement, first_reviewer, reason="Fix the period.")
    return_measurement(measurement, second_reviewer, reason="Detail the source of the value.")
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.RETURNED
    assert measurement.return_reason == "Detail the source of the value."

    measurement.source_reference = "Operational report 08/2026"
    measurement.save(update_fields=["source_reference", "updated_at"])
    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, author, first_reviewer)
    approve_measurement(measurement, first_reviewer)
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.APPROVED
    assert measurement.approved_by == first_reviewer

    actions = list(
        AuditEvent.objects.filter(
            object_type="governance.indicatormeasurement",
            object_id=str(measurement.pk),
            action__startswith="WORKFLOW_",
        )
        .order_by("id")
        .values_list("action", flat=True)
    )
    assert actions == [
        "WORKFLOW_SUBMIT",
        "WORKFLOW_REASSIGN",
        "WORKFLOW_RETURN",
        "WORKFLOW_SUBMIT",
        "WORKFLOW_APPROVE",
    ]
    assert Notification.objects.filter(
        recipient=second_reviewer,
        dedup_key__startswith=f"measurement-reassigned:{measurement.pk}:",
    ).exists()


@pytest.mark.django_db
def test_contract_review_consolidates_approved_measurements(client, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Cloud provider")
    contract = Contract.objects.create(number="20", year=2026, object="Cloud", supplier=supplier, unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="SLA-CLOUD",
        name="Availability",
        description="Consolidated SLA",
        unit=unit,
        owner=inspector,
        contract=contract,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.90"),
        warning_value=Decimal("99.50"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="GLPI consolidated measurement by the contract inspector.",
        deduction_rule="Deduction reported by the contract inspector.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.00"),
        deduction_amount=Decimal("125.50"),
        measured_by=inspector,
    )
    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, inspector, approver)
    approve_measurement(measurement, approver)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Measurement below the SLA.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
    )
    review.measurements.add(measurement)
    client.force_login(approver)
    rejected_delete = client.delete(f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/")
    assert rejected_delete.status_code == 403
    assert ContractPerformanceReview.objects.filter(pk=review.pk).exists()
    submit_contract_review(review, inspector, approver)
    rejected_edit = client.get(reverse("management:contract-review-edit", args=[contract.pk, review.pk]))
    assert rejected_edit.status_code == 403
    with pytest.raises(ValidationError):
        approve_contract_review(review, inspector)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("125.50")
    assert review.accepted_amount == Decimal("874.50")
    assert review.evidence_snapshot["measurements"][0]["indicator_code"] == "SLA-CLOUD"
    review.summary = "Improper change"
    with pytest.raises(ValidationError):
        review.save()
    with transaction.atomic(), pytest.raises(ValidationError):
        review.measurements.clear()
    client.force_login(inspector)
    assert client.get(reverse("management:contract-detail", args=[contract.pk])).status_code == 200


@pytest.mark.django_db
def test_contract_monitoring_comparison_uses_the_return_snapshot_for_the_assigned_reviewer(
    client, unit, user_factory
):
    from governance.services.oversight import return_contract_review

    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    other_reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Comparison supplier")
    contract = Contract.objects.create(number="20", year=2026, object="Cloud", supplier=supplier, unit=unit)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Original report",
        gross_amount=Decimal("100"),
        recommendation=AcceptanceRecommendation.ACCEPT,
        evidence_url="https://example.invalid/old",
    )
    submit_contract_review(review, inspector, reviewer)
    review = return_contract_review(review, reviewer, reason="Check the source")
    review.summary = "Revised report"
    review.evidence_url = "https://example.invalid/new"
    review.save(update_fields=["summary", "evidence_url"])
    submit_contract_review(review, inspector, reviewer)
    url = reverse("management:contract-detail", args=[contract.pk])
    client.force_login(other_reviewer)
    assert b"Original report" not in client.get(url, {"monitoring": review.pk}).content
    client.force_login(reviewer)
    page = client.get(url, {"monitoring": review.pk})
    assert b"Original report" in page.content and b"Revised report" in page.content
    assert b"https://example.invalid/old" not in page.content
    assert (
        "return_snapshot"
        not in client.get(f"/api/v1/portfolio/contracts/performance-reviews/{review.pk}/").json()
    )
    ContractPerformanceReview.objects.filter(pk=review.pk).update(return_snapshot={})
    legacy = client.get(url, {"monitoring": review.pk})
    assert b"This return predates the comparison." in legacy.content


@pytest.mark.django_db
def test_contract_review_authoring_requires_inspection_capability(client, unit, user_factory):
    inspector_role = AccessRole.objects.create(
        code="CONTRACT_INSPECTOR_ONLY",
        name="Contract inspector",
        description="Prepares monthly inspections.",
    )
    inspector_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "contracts.inspection.read",
                "contracts.inspection.create",
                "contracts.inspection.update",
            }
        )
    )
    reviewer_role = AccessRole.objects.create(
        code="CONTRACT_REVIEWER_ONLY",
        name="Contract reviewer",
        description="Reviews monthly inspections.",
    )
    reviewer_role.capabilities.add(
        *Capability.objects.filter(code__in={"contracts.inspection.read", "contracts.inspection.review"})
    )
    inspector = user_factory(role=None)
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=inspector, role=inspector_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer, role=reviewer_role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Segregated supplier")
    contract = Contract.objects.create(
        number="41",
        year=2026,
        object="Segregated service",
        supplier=supplier,
        unit=unit,
    )

    client.force_login(reviewer)
    denied = client.get(reverse("management:contract-review-create", args=[contract.pk]))
    client.force_login(inspector)
    allowed = client.get(reverse("management:contract-review-create", args=[contract.pk]))
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(timezone.localdate().replace(day=1)),
        prepared_by=inspector,
        summary="Inspection prepared by the segregated inspector.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    submit_contract_review(review, inspector, reviewer)

    assert denied.status_code == 403
    assert allowed.status_code == 200
    review.refresh_from_db()
    assert review.state == MeasurementState.REVIEW
    assert review.reviewer == reviewer


@pytest.mark.django_db
def test_consolidated_contract_review_list_scopes_filters_and_preserves_workflow_actions(
    client, unit, other_unit, user_factory
):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    other_inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Consolidated list supplier")
    contract = Contract.objects.create(
        number="LIST-1",
        year=2026,
        object="Visible contract",
        supplier=supplier,
        unit=unit,
    )
    second_contract = Contract.objects.create(
        number="LIST-2",
        year=2026,
        object="Second visible contract",
        supplier=supplier,
        unit=unit,
    )
    hidden_contract = Contract.objects.create(
        number="HIDDEN",
        year=2026,
        object="Contract outside the scope",
        supplier=supplier,
        unit=other_unit,
    )
    current_month = timezone.localdate().replace(day=1)
    previous_month = (current_month - timedelta(days=1)).replace(day=1)
    own = ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(current_month),
        prepared_by=inspector,
        summary="User inspection.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    assigned = ContractPerformanceReview.objects.create(
        contract=second_contract,
        **month_period(current_month),
        prepared_by=other_inspector,
        reviewer=inspector,
        state=MeasurementState.REVIEW,
        summary="Inspection assigned for review.",
        gross_amount=Decimal("900.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(previous_month),
        prepared_by=other_inspector,
        summary="Unit inspection without personal involvement.",
        gross_amount=Decimal("800.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    ContractPerformanceReview.objects.create(
        contract=hidden_contract,
        **month_period(current_month),
        prepared_by=reviewer,
        summary="Invisible inspection.",
        gross_amount=Decimal("700.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    client.force_login(inspector)
    url = reverse("management:contract-review-list")

    default = client.get(url)

    assert default.status_code == 200
    assert default.context["mine"] is True
    assert {item.pk for item in default.context["page"]} == {own.pk, assigned.pk}
    body = without_analysis_html(default.content.decode())
    assert reverse("management:contract-review-edit", args=[contract.pk, own.pk]) in body
    assert reverse("management:contract-review-approve", args=[assigned.pk]) in body
    assert reverse("management:contract-review-create", args=[contract.pk]) in body
    assert reverse("management:contract-review-create", args=[second_contract.pk]) in body
    assert reverse("management:contract-review-create", args=[hidden_contract.pk]) not in body
    assert 'name="return_to" value="list"' in body

    submitted = client.post(
        reverse("management:contract-review-submit", args=[own.pk]),
        {"reviewer": reviewer.pk, "return_to": "list"},
    )
    assert submitted.status_code == 302
    assert without_analysis(submitted["Location"]) == url
    own.refresh_from_db()
    assert own.state == MeasurementState.REVIEW

    whole_unit = client.get(url, {"mine": "0"})
    assert whole_unit.context["page"].paginator.count == 3
    filtered = client.get(
        url,
        {
            "mine": "0",
            "state": MeasurementState.DRAFT,
            "contract": str(contract.pk),
            "month": previous_month.strftime("%Y-%m"),
        },
    )
    assert filtered.context["page"].paginator.count == 1
    assert filtered.context["page"][0].period_start == previous_month


@pytest.mark.django_db
def test_consolidated_contract_review_list_denies_configuration_only_admin(client, user_factory):
    administrator = user_factory(role=Role.ADMIN)
    client.force_login(administrator)

    response = client.get(reverse("management:contract-review-list"))

    assert response.status_code == 403


@pytest.mark.django_db
def test_supplier_reviewer_needs_execute_permission_to_complete_action_through_api(
    client, unit, user_factory
):
    author_role = AccessRole.objects.create(
        code="SUPPLIER_EVALUATION_AUTHOR",
        name="Supplier evaluator",
    )
    author_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "governance.supplier-evaluations.read",
                "governance.supplier-evaluations.update",
            }
        )
    )
    reviewer_role = AccessRole.objects.create(
        code="SUPPLIER_EVALUATION_REVIEWER",
        name="Supplier reviewer",
    )
    reviewer_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "governance.supplier-evaluations.read",
                "governance.supplier-evaluations.review",
                "governance.supplier-evaluations.approve",
            }
        )
    )
    author = user_factory(role=None)
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=author, role=author_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer, role=reviewer_role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier with segregated review")
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=author,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Follow-up required.",
        action_plan="Review the monthly follow-up.",
        action_due=timezone.localdate() + timedelta(days=10),
    )
    submit_supplier_evaluation(evaluation, author, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(evaluation)
    client.force_login(reviewer)

    url = f"/api/v1/management/suppliers/assessments/{evaluation.pk}/complete/"
    payload = {
        "responsible": reviewer.pk,
        "notes": "Follow-up reviewed by the segregated reviewer.",
        "evidence_url": "https://evidencias.example.gov.br/acao-segregada",
    }
    denied = client.post(url, payload, content_type="application/json")
    assert denied.status_code == 403
    evaluation.refresh_from_db()
    assert evaluation.action_completed_by_id is None

    reviewer_role.capabilities.add("governance.supplier-evaluations.execute")
    completed = client.post(url, payload, content_type="application/json")

    assert completed.status_code == 200
    evaluation.refresh_from_db()
    assert evaluation.action_responsible == reviewer
    assert evaluation.action_completed_by == reviewer


@pytest.mark.django_db
def test_measurement_api_assigns_author_and_returns_approved_state(client, unit, user_factory):
    measurer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Service measured through the API",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="API-KPI",
        name="API indicator",
        description="Manual measurement",
        unit=unit,
        owner=measurer,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Manual consolidation.",
    )
    client.force_login(measurer)
    response = client.post(
        "/api/v1/management/measurements/",
        {
            "indicator": str(indicator.pk),
            # The last closed month: a monthly indicator measures whole months up to today.
            "period_start": (timezone.localdate().replace(day=1) - timedelta(days=1))
            .replace(day=1)
            .isoformat(),
            "period_end": (timezone.localdate().replace(day=1) - timedelta(days=1)).isoformat(),
            "actual_value": "97.0000",
            "deduction_amount": "0.00",
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    measurement_id = response.json()["id"]
    assert IndicatorMeasurement.objects.get(pk=measurement_id).measured_by == measurer

    plan_execution(indicator=indicator)
    submitted = client.post(
        f"/api/v1/management/measurements/{measurement_id}/submit/",
        {"reviewer": str(approver.pk)},
        content_type="application/json",
    )
    assert submitted.status_code == 200

    client.force_login(approver)
    response = client.post(f"/api/v1/management/measurements/{measurement_id}/approve/")
    assert response.status_code == 200
    assert response.json()["state"] == MeasurementState.APPROVED

    indicator.active = False
    indicator.save(update_fields=["active"])
    client.force_login(measurer)
    inactive_response = client.post(
        "/api/v1/management/measurements/",
        {
            "indicator": str(indicator.pk),
            # The month before the one measured above, so only the inactive indicator is refused.
            "period_start": (timezone.localdate().replace(day=1) - timedelta(days=45))
            .replace(day=1)
            .isoformat(),
            "period_end": (
                (timezone.localdate().replace(day=1) - timedelta(days=1)).replace(day=1) - timedelta(days=1)
            ).isoformat(),
            "actual_value": "96.0000",
            "deduction_amount": "0.00",
        },
        content_type="application/json",
    )
    assert inactive_response.status_code == 400
    assert "active" in str(inactive_response.json())
    inactive_detail = client.get(reverse("management:indicator-detail", args=[indicator.pk]))
    assert inactive_detail.status_code == 200
    assert reverse("management:measurement-create", args=[indicator.pk]) not in without_analysis_html(
        inactive_detail.content.decode()
    )


@pytest.mark.django_db
def test_indicator_classification_exact_bimonthly_and_institutional_scope(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="indicator.portfolio.manager")
    unit_of_measure = reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT")
    global_objective = ICTStrategicObjective.objects.create(code="OETIC-GLOBAL", unit=None)
    indicator = PerformanceIndicator.objects.create(
        code="KPI-EXACT",
        name="Exact compliance",
        description="Institutional indicator with an exact value.",
        unit=None,
        owner=manager,
        objective=global_objective,
        unit_of_measure=unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.IMPACT,
        direction=IndicatorDirection.EXACT,
        target_value=Decimal("100"),
        periodicity=IndicatorPeriodicity.BIMONTHLY,
        calculation_method="Consolidated percentage in the two-month period.",
    )
    assert len(indicator.definition_hash) == 64
    initial_hash = indicator.definition_hash
    indicator.name = "Exact institutional compliance"
    indicator.save()
    assert indicator.definition_hash != initial_hash

    plan_execution(indicator=indicator)
    missed = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.9999"),
        measured_by=manager,
    )
    assert missed.result == MeasurementResult.MISSED
    plan_execution(indicator=indicator)
    met = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1) - timedelta(days=60),
        period_end=timezone.localdate().replace(day=1) - timedelta(days=1),
        actual_value=Decimal("100"),
        measured_by=manager,
    )
    assert met.result == MeasurementResult.MET
    indicator.warning_value = Decimal("99")
    with pytest.raises(ValidationError, match="do not use a range"):
        indicator.full_clean()

    unit_objective = ICTStrategicObjective.objects.create(code="OETIC-UNIT", unit=unit)
    same_code_in_unit = PerformanceIndicator.objects.create(
        code="KPI-EXACT",
        name="Unit compliance",
        description="Same code in a different organizational scope.",
        unit=unit,
        owner=manager,
        objective=unit_objective,
        unit_of_measure=unit_of_measure,
        management_level=IndicatorManagementLevel.TACTICAL,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.BIMONTHLY,
        calculation_method="Unit percentage in the two-month period.",
    )
    assert same_code_in_unit.pk != indicator.pk
    duplicate = PerformanceIndicator(
        code="KPI-EXACT",
        name="Global duplicate",
        description="Must not save.",
        unit=None,
        owner=manager,
        objective=global_objective,
        unit_of_measure=unit_of_measure,
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.BIMONTHLY,
        calculation_method="Calculation.",
    )
    with pytest.raises(ValidationError):
        duplicate.save()

    client.force_login(manager)
    filtered = client.get(
        reverse("management:indicator-list"),
        {
            **{"level": "STRATEGIC", "nature": "IMPACT", "focus": "active"},
            "scope_content": "institutional",
            "scope_unit": "all",
        },
    )
    assert filtered.status_code == 200
    assert list(filtered.context["page"]) == [indicator]
    assert filtered.context["matrix"][0]["cells"][4]["count"] == 1


@pytest.mark.django_db
def test_indicator_api_requires_level_and_nature(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Mandatory classification service",
        service_type=ServiceType.BUSINESS,
        description="Service",
        unit=unit,
    )
    client.force_login(manager)
    response = client.post(
        "/api/v1/management/indicators/",
        {
            "code": "REQUIRED-CLASS",
            "name": "Mandatory classification",
            "description": "API contract test.",
            "unit": str(unit.pk),
            "owner": manager.pk,
            "service": str(service.pk),
            "unit_of_measure": str(reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT").pk),
            "direction": IndicatorDirection.AT_LEAST,
            "target_value": "95.0000",
            "periodicity": IndicatorPeriodicity.MONTHLY,
            "calculation_method": "Calculation.",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    assert {"management_level", "nature"} <= response.json()["error"]["detail"].keys()
