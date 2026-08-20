from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import OrganizationUnit, Role
from governance.forms import ServiceForm
from governance.models import (
    AcceptanceRecommendation,
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractPerformanceReview,
    Criticality,
    EvaluationState,
    ExerciseOutcome,
    GovernanceObjective,
    GovernanceRisk,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    MeasurementResult,
    MeasurementState,
    ObjectiveStatus,
    PerformanceIndicator,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    decide_change,
)


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


@pytest.mark.django_db
def test_admin_manages_units_responsibles_and_selection_values(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = client.post(
        reverse("management:unit-create"),
        {"code": "sec", "name": "Secretaria Executiva", "active": True},
    )
    assert response.status_code == 302
    unit = OrganizationUnit.objects.get(code="SEC")

    response = client.post(
        reverse("management:responsible-create"),
        {
            "username": "maria.owner",
            "first_name": "Maria",
            "last_name": "Gestora",
            "email": "maria@example.gov.br",
            "is_active": True,
        },
    )
    assert response.status_code == 302
    responsible = admin.__class__.objects.get(username="maria.owner")
    assert not responsible.has_usable_password()

    response = client.post(
        reverse("management:reference-value-create"),
        {
            "kind": ReferenceValueKind.BUSINESS_CAPABILITY,
            "code": "ATENDIMENTO",
            "label": "Atendimento ao cidadão",
            "description": "",
            "sort_order": 10,
            "active": True,
        },
    )
    assert response.status_code == 302
    assert ReferenceValue.objects.filter(code="ATENDIMENTO").exists()
    form = ServiceForm()
    assert responsible in form.fields["owner"].queryset
    assert unit in form.fields["unit"].queryset
    assert client.get(reverse("management:reference-data")).status_code == 200


@pytest.mark.django_db
def test_risk_scores_and_objective_rules(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    objective = GovernanceObjective(
        code="OBJ-1",
        title="Elevar a resiliência",
        description="Objetivo institucional",
        unit=unit,
        owner=owner,
        start_date=timezone.localdate(),
        target_date=timezone.localdate() + timedelta(days=365),
        status=ObjectiveStatus.ACHIEVED,
        target_description="Todos os serviços críticos testados",
        progress_percent=90,
    )
    with pytest.raises(ValidationError):
        objective.full_clean()
    objective.status = ObjectiveStatus.ACTIVE
    objective.full_clean()
    objective.save()

    risk = GovernanceRisk.objects.create(
        code="R-1",
        title="Indisponibilidade prolongada",
        description="Falha simultânea",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        unit=unit,
        owner=owner,
        probability=5,
        impact=5,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Implantar redundância.",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert risk.inherent_score == 25
    assert risk.inherent_level == "Crítico"
    assert risk.residual_score == 6
    assert risk.residual_level == "Médio"
    client.force_login(owner)
    assert client.get(reverse("management:governance-dashboard")).status_code == 200
    assert client.get(reverse("management:objective-detail", args=[objective.pk])).status_code == 200
    assert client.get(reverse("management:risk-detail", args=[risk.pk])).status_code == 200


@pytest.mark.django_db
def test_manual_indicator_measurement_has_result_and_segregated_approval(client, unit, user_factory):
    measurer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Portal institucional",
        service_type=ServiceType.BUSINESS,
        description="Serviço",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="DISP",
        name="Disponibilidade mensal",
        description="Disponibilidade declarada pelo gestor.",
        unit=unit,
        owner=measurer,
        service=service,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.50"),
        warning_value=Decimal("99.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Horas disponíveis divididas pelas horas previstas.",
    )
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.20"),
        measured_by=measurer,
    )
    assert measurement.result == MeasurementResult.WARNING
    with pytest.raises(ValidationError):
        approve_measurement(measurement, measurer)
    approve_measurement(measurement, approver)
    measurement.refresh_from_db()
    assert measurement.state == MeasurementState.APPROVED
    assert measurement.approved_by == approver
    measurement.notes = "Tentativa de alteração"
    with pytest.raises(ValidationError):
        measurement.save()
    indicator.target_value = Decimal("99.60")
    with pytest.raises(ValidationError):
        indicator.save()
    client.force_login(measurer)
    assert client.get(reverse("management:indicator-detail", args=[indicator.pk])).status_code == 200


@pytest.mark.django_db
def test_contract_review_consolidates_approved_measurements(client, unit, user_factory):
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    approver = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Fornecedor de nuvem")
    contract = Contract.objects.create(number="20", year=2026, object="Nuvem", supplier=supplier, unit=unit)
    indicator = PerformanceIndicator.objects.create(
        code="SLA-CLOUD",
        name="Disponibilidade",
        description="SLA consolidado",
        unit=unit,
        owner=inspector,
        contract=contract,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.90"),
        warning_value=Decimal("99.50"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Apuração consolidada do GLPI pelo fiscal.",
        deduction_rule="Glosa informada pelo fiscal.",
    )
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("99.00"),
        deduction_amount=Decimal("125.50"),
        measured_by=inspector,
    )
    approve_measurement(measurement, approver)
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        reference_month=timezone.localdate().replace(day=1),
        prepared_by=inspector,
        summary="Medição abaixo do SLA.",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
    )
    review.measurements.add(measurement)
    with pytest.raises(ValidationError):
        approve_contract_review(review, inspector)
    approve_contract_review(review, approver)
    review.refresh_from_db()
    assert review.deduction_amount == Decimal("125.50")
    assert review.accepted_amount == Decimal("874.50")
    assert review.evidence_snapshot["measurements"][0]["indicator_code"] == "SLA-CLOUD"
    review.summary = "Alteração indevida"
    with pytest.raises(ValidationError):
        review.save()
    with transaction.atomic(), pytest.raises(ValidationError):
        review.measurements.clear()
    client.force_login(inspector)
    assert client.get(reverse("management:contract-detail", args=[contract.pk])).status_code == 200


@pytest.mark.django_db
def test_change_assessment_snapshots_blast_radius_and_requires_independent_decision(
    client, unit, user_factory
):
    assessor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    business = Service.objects.create(
        name="Atendimento digital",
        service_type=ServiceType.BUSINESS,
        description="Serviço crítico",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    component = Service.objects.create(
        name="Balanceador",
        service_type=ServiceType.COMPONENT,
        description="Componente",
        unit=unit,
    )
    TopologyEdge.objects.create(
        source=business.topology_node,
        target=component.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-100",
        title="Atualizar balanceador",
        description="Mudança registrada no GLPI.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=assessor,
        requester=assessor,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=3,
    )
    change.target_nodes.add(component.topology_node)
    assess_change(change, assessor)
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED
    assert change.impact_score == 5
    assert change.risk_score == 15
    assert change.impact_snapshot["services"][0]["label"] == "Atendimento digital"
    with pytest.raises(ValidationError):
        decide_change(change, assessor, approve=True, notes="Aprovar")
    decide_change(change, approver, approve=True, notes="Risco aceito pelo comitê.")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED
    assert change.decision_by == approver
    with transaction.atomic(), pytest.raises(ValidationError):
        change.target_nodes.clear()
    client.force_login(assessor)
    assert client.get(reverse("management:change-detail", args=[change.pk])).status_code == 200


@pytest.mark.django_db
def test_continuity_exercise_and_supplier_evaluation(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Autenticação",
        service_type=ServiceType.TECHNICAL,
        description="Serviço técnico",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-1",
        title="Recuperação da autenticação",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Indisponibilidade superior a 30 minutos.",
        recovery_procedure="Restaurar e validar.",
        communication_plan="Acionar gestores.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    approve_continuity_plan(plan, approver)
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        occurred_on=timezone.localdate(),
        led_by=owner,
        outcome=ExerciseOutcome.SUCCESS,
        achieved_rto_hours=Decimal("3.50"),
        achieved_rpo_hours=Decimal("2.50"),
    )
    assert exercise.met_rto is True
    assert exercise.met_rpo is False
    plan.recovery_procedure = "Procedimento revisado."
    plan.save()
    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    assert plan.approved_by is None

    supplier = Supplier.objects.create(legal_name="Fornecedor Avaliado")
    Contract.objects.create(number="9", year=2026, object="Serviço", supplier=supplier, unit=unit)
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=owner,
        quality_score=5,
        timeliness_score=4,
        support_score=3,
        compliance_score=4,
        findings="Atendimento adequado.",
    )
    assert evaluation.overall_score == Decimal("4.00")
    approve_supplier_evaluation(evaluation, approver)
    evaluation.refresh_from_db()
    assert evaluation.state == EvaluationState.APPROVED
    client.force_login(owner)
    assert client.get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 200
    assert client.get(reverse("management:supplier-evaluation-list")).status_code == 200


@pytest.mark.django_db
def test_governance_api_is_scoped_by_unit(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    hidden_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    GovernanceRisk.objects.create(
        code="VISIBLE",
        title="Visível",
        description="No escopo",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=unit,
        owner=owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Tratar",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    GovernanceRisk.objects.create(
        code="HIDDEN",
        title="Oculto",
        description="Fora do escopo",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=other_unit,
        owner=hidden_owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Tratar",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    client.force_login(owner)
    response = client.get("/api/v1/governanca/riscos/")
    assert response.status_code == 200
    assert {item["code"] for item in response.json()["results"]} == {"VISIBLE"}


@pytest.mark.django_db
def test_measurement_api_assigns_author_and_returns_approved_state(client, unit, user_factory):
    measurer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Serviço medido pela API",
        service_type=ServiceType.BUSINESS,
        description="Serviço",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="API-KPI",
        name="Indicador API",
        description="Medição manual",
        unit=unit,
        owner=measurer,
        service=service,
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Consolidação manual.",
    )
    client.force_login(measurer)
    response = client.post(
        "/api/v1/governanca/medicoes/",
        {
            "indicator": str(indicator.pk),
            "period_start": timezone.localdate().replace(day=1).isoformat(),
            "period_end": timezone.localdate().isoformat(),
            "actual_value": "97.0000",
            "deduction_amount": "0.00",
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    measurement_id = response.json()["id"]
    assert IndicatorMeasurement.objects.get(pk=measurement_id).measured_by == measurer

    client.force_login(approver)
    response = client.post(f"/api/v1/governanca/medicoes/{measurement_id}/approve/")
    assert response.status_code == 200
    assert response.json()["state"] == MeasurementState.APPROVED
