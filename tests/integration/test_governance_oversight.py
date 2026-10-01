from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from governance.forms import ServiceForm
from governance.models import (
    AcceptanceRecommendation,
    Application,
    ChangeAssessment,
    ChangeStatus,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractPerformanceReview,
    Criticality,
    EvaluationState,
    ExerciseOutcome,
    GovernanceRisk,
    ICTStrategicObjective,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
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
    cancel_continuity_exercise,
    complete_continuity_exercise,
    complete_supplier_action,
    decide_change,
    reassign_measurement,
    retire_continuity_plan,
    return_change,
    return_continuity_plan,
    return_measurement,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.responsibilities import collect_open_responsibilities
from governance.services.review_support import notify
from tests.support.client import without_analysis, without_analysis_html
from tests.support.contract_integrity import month_period
from tests.support.governance_oversight import reference as reference
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective
from tests.support.planning_workspace import planning_case as planning_case
from tests.support.portfolio import product as product


@pytest.mark.django_db
def test_change_workflow_appears_once_in_personal_tasks(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-INBOX",
        title="Change in the inbox",
        description="Change in preparation.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )

    tasks = collect_open_responsibilities(owner, raw_domain="mudancas")["tasks"]

    assert [item["url"] for item in tasks] == [reverse("management:change-detail", args=[change.pk])]
    assert tasks[0]["state"] == "Evaluate impact and send"


@pytest.mark.django_db
def test_returned_continuity_plan_remains_in_submitter_tasks(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    submitter = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Service with returned plan",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-RETURN",
        title="Plan returned to the submitter",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, submitter, reviewer)
    return_continuity_plan(plan, reviewer, reason="Detail the recovery procedure.")

    tasks = collect_open_responsibilities(submitter, raw_domain="continuidade")["tasks"]

    assert [(item["url"], item["state"]) for item in tasks] == [
        (reverse("management:continuity-detail", args=[plan.pk]), "Fix and resend")
    ]


@pytest.mark.django_db
def test_admin_manages_units_responsibles_and_selection_values(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = client.post(
        reverse("management:unit-create"),
        {"code": "sec", "name": "Executive Secretariat", "active": True},
    )
    assert response.status_code == 302
    unit = OrganizationUnit.objects.get(code="SEC")

    response = client.post(
        reverse("management:responsible-create"),
        {
            "username": "maria.owner",
            "first_name": "Maria",
            "last_name": "Manager",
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
            "label": "Citizen services",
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
    objective = ICTStrategicObjective(
        code="OBJ-1",
        unit=unit,
        status=ObjectiveStatus.ACHIEVED,
        progress_percent=90,
    )
    with pytest.raises(ValidationError):
        objective.full_clean()
    objective.status = ObjectiveStatus.ACTIVE
    objective.full_clean()
    objective = planned_objective(
        code="OBJ-1",
        unit=unit,
        owner=owner,
        title="Increase resilience",
        description="Institutional objective",
        target_description="All critical services tested",
    )

    risk = GovernanceRisk.objects.create(
        code="R-1",
        title="Prolonged unavailability",
        description="Simultaneous failure",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        unit=unit,
        owner=owner,
        probability=5,
        impact=5,
        residual_probability=2,
        residual_impact=3,
        response=RiskResponse.MITIGATE,
        treatment_plan="Deploy redundancy.",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert risk.inherent_score == 25
    assert risk.inherent_level == "Critical"
    assert risk.residual_score == 6
    assert risk.residual_level == "Medium"
    client.force_login(owner)
    assert client.get(reverse("management:governance-overview")).status_code == 200
    assert client.get(reverse("management:objective-detail", args=[objective.pk])).status_code == 200
    assert client.get(reverse("management:risk-detail", args=[risk.pk])).status_code == 200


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
    submit_measurement(measurement, measurer, approver)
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
    assert client.get(reverse("management:indicator-detail", args=[indicator.pk])).status_code == 200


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
def test_plan_revision_recorder_is_reassigned_within_the_appraisal_body(planning_case, user_factory):  # noqa: F811
    from governance.models import GovernanceBody, PlanningCycle
    from governance.services.planning import reassign_decision_recorder, submit_plan_revision

    manager, approver, cycle, _foundation, _need, revision, _action = planning_case
    appraisal_body = GovernanceBody.objects.create(
        code="CGTIC-APRECIACAO",
        name="Appraisal committee",
        mandate="Appraise the draft plan.",
        chair=approver,
    )
    PlanningCycle.objects.filter(pk=cycle.pk).update(appraisal_body=appraisal_body)
    submit_plan_revision(revision, manager, approver)
    approval_member = user_factory(role=Role.GOVERNANCE_MANAGER)
    revision.plan.approval_body.members.add(approval_member)
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER)
    appraisal_body.members.add(replacement)

    # In APPRAISAL the recorder must come from the appraisal body, not the approval body.
    with pytest.raises(ValidationError, match="belong to the selected governance body"):
        reassign_decision_recorder(revision, manager, approval_member, reason="Recorder on vacation")
    reassign_decision_recorder(revision, manager, replacement, reason="Recorder on vacation")

    revision.refresh_from_db()
    assert revision.state == "APPRAISAL"
    assert revision.decision_recorder == replacement
    assert Notification.objects.filter(
        recipient=replacement,
        dedup_key__startswith=f"planning-recorder-reassigned:{revision.pk}:",
        message="Recorder on vacation",
    ).exists()
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PLANNING_RECORDER_REASSIGN",
        object_id=str(revision.pk),
        metadata__reason="Recorder on vacation",
    ).exists()


@pytest.mark.django_db
def test_workflow_notifications_are_idempotent(user_factory):
    recipient = user_factory(role=Role.VIEWER)
    kwargs = {
        "recipient": recipient,
        "key": "workflow:test:stable-key",
        "title": "Assigned item",
        "message": "Review the item.",
        "link": "/manage/tasks/",
    }

    first = notify(**kwargs)
    second = notify(**kwargs)

    assert first.pk == second.pk
    assert Notification.objects.filter(dedup_key=kwargs["key"]).count() == 1
    assert BackgroundJob.objects.filter(unique_key=f"email:{kwargs['key']}").count() == 1


@pytest.mark.django_db
def test_notify_skips_inactive_recipient(user_factory):
    recipient = user_factory(role=Role.VIEWER)
    recipient.is_active = False
    recipient.save(update_fields=["is_active"])

    result = notify(
        recipient=recipient,
        key="workflow:test:inactive-recipient",
        title="Assigned item",
        message="Review the item.",
        link="/manage/tasks/",
    )

    assert result is None
    assert not Notification.objects.filter(dedup_key="workflow:test:inactive-recipient").exists()


@pytest.mark.django_db
def test_notify_skips_self_notification_when_actor_matches_recipient(user_factory):
    user = user_factory(role=Role.VIEWER)

    result = notify(
        recipient=user,
        key="workflow:test:self-notify",
        title="Assigned item",
        message="Review the item.",
        link="/manage/tasks/",
        actor=user,
    )

    assert result is None
    assert not Notification.objects.filter(dedup_key="workflow:test:self-notify").exists()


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
    rejected_delete = client.delete(f"/api/v1/portfolio/contract-performance-reviews/{review.pk}/")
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

    url = f"/api/v1/management/supplier-evaluations/{evaluation.pk}/complete/"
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
def test_change_assessment_snapshots_blast_radius_and_requires_independent_decision(
    client, unit, user_factory
):
    assessor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    business = Service.objects.create(
        name="Digital service desk",
        service_type=ServiceType.BUSINESS,
        description="Critical service",
        unit=unit,
        criticality=Criticality.CRITICAL,
    )
    component = ConfigurationItem.objects.create(
        name="Load balancer",
        description="Component",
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
        title="Update load balancer",
        description="Change recorded in GLPI.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=assessor,
        requester=assessor,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=3,
    )
    change.target_nodes.add(component.topology_node)
    assess_change(change, assessor, approver)
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED
    assert change.impact_score == 5
    assert change.risk_score == 15
    assert change.impact_snapshot["services"][0]["label"] == "Digital service desk"
    return_change(change, approver, reason="Reassess the technical scope of the change.")
    change.refresh_from_db()
    change.target_nodes.clear()
    change.target_nodes.add(component.topology_node)
    assess_change(change, assessor, approver)
    with pytest.raises(ValidationError):
        decide_change(change, assessor, approve=True, notes="Approve")
    decide_change(change, approver, approve=True, notes="Risk accepted by the committee.")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED
    assert change.decision_by == approver
    with transaction.atomic(), pytest.raises(ValidationError):
        change.target_nodes.clear()
    client.force_login(assessor)
    assert client.get(reverse("management:change-detail", args=[change.pk])).status_code == 200


@pytest.mark.django_db
def test_change_cancel_allowed_before_approval_and_destroy_blocked_past_draft(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    target = Application.objects.create(name="Target application", description="Application", unit=unit)
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-CANCEL",
        title="Change to cancel",
        description="Change never approved.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(target.topology_node)
    assess_change(change, owner, reviewer)
    change.refresh_from_db()
    assert change.status == ChangeStatus.ASSESSED

    client.force_login(owner)
    blocked = client.delete(f"/api/v1/management/changes/{change.pk}/")
    assert blocked.status_code == 403
    assert ChangeAssessment.objects.filter(pk=change.pk).exists()

    cancelled = client.post(
        f"/api/v1/management/changes/{change.pk}/cancel/",
        {"reason": "Scope cancelled before approval."},
        content_type="application/json",
    )
    assert cancelled.status_code == 200
    change.refresh_from_db()
    assert change.status == ChangeStatus.CANCELLED

    still_blocked = client.delete(f"/api/v1/management/changes/{change.pk}/")
    assert still_blocked.status_code == 403


@pytest.mark.django_db
def test_governance_decision_final_states_lock_and_destroy_blocked_past_open(client, unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-O1",
        name="Governance Committee",
        unit=unit,
        mandate="Direct and oversee the GRC system.",
        chair=manager,
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-O1",
        title="Test decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve policy change.",
        rationale="Need identified in an audit.",
        owner=manager,
        status=DecisionStatus.OPEN,
    )

    client.force_login(manager)
    # Status is the source of truth and is read-only on the plain endpoint; a PATCH is a no-op.
    ignored_patch = client.patch(
        f"/api/v1/governance/decisions/{decision.pk}/",
        {"status": DecisionStatus.IMPLEMENTED},
        content_type="application/json",
    )
    assert ignored_patch.status_code == 200
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.OPEN

    implement = client.post(
        f"/api/v1/governance/decisions/{decision.pk}/implement/",
        {"evidence_url": "https://example.gov.br/ata.pdf"},
        content_type="application/json",
    )
    assert implement.status_code == 200, implement.content
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.IMPLEMENTED

    reopen = client.post(
        f"/api/v1/governance/decisions/{decision.pk}/cancel/",
        {"reason": "Improper reopening attempt."},
        content_type="application/json",
    )
    assert reopen.status_code == 400
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.IMPLEMENTED

    blocked = client.delete(f"/api/v1/governance/decisions/{decision.pk}/")
    assert blocked.status_code == 403
    assert GovernanceDecision.objects.filter(pk=decision.pk).exists()


@pytest.mark.django_db
def test_cancel_decision_requires_reason_and_edit_locks_both_terminal_states(client, unit, user_factory):
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision
    from governance.services.oversight import cancel_decision

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-O2",
        name="Governance Committee",
        unit=unit,
        mandate="Direct and oversee the GRC system.",
        chair=manager,
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-O2",
        title="Test decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve policy change.",
        rationale="Need identified in an audit.",
        owner=manager,
        status=DecisionStatus.OPEN,
    )

    with pytest.raises(ValidationError, match="reason"):
        cancel_decision(decision, manager, reason="")

    cancelled = cancel_decision(decision, manager, reason="Priority revised.")
    assert cancelled.status == DecisionStatus.CANCELLED
    assert cancelled.status_note == "Priority revised."
    assert AuditEvent.objects.filter(action="WORKFLOW_CANCEL", object_id=str(decision.pk)).exists()

    with pytest.raises(ValidationError, match="open decisions"):
        cancel_decision(cancelled, manager, reason="New attempt.")

    client.force_login(manager)
    response = client.get(reverse("management:decision-edit", args=[cancelled.pk]))
    assert response.status_code == 403
    response = client.patch(
        f"/api/v1/governance/decisions/{cancelled.pk}/",
        {"decision": "Rewritten after closure."},
        content_type="application/json",
    )
    assert response.status_code == 403
    cancelled.refresh_from_db()
    assert cancelled.decision == "Approve policy change."


@pytest.mark.django_db
def test_continuity_exercise_and_supplier_evaluation(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-1",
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
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    plan_execution(continuity=plan)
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
    plan.recovery_procedure = "Revised procedure."
    plan.save()
    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    assert plan.approved_by is None

    supplier = Supplier.objects.create(legal_name="Evaluated Supplier")
    Contract.objects.create(number="9", year=2026, object="Service", supplier=supplier, unit=unit)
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
        findings="Adequate service.",
    )
    client.force_login(approver)
    rejected_delete = client.delete(f"/api/v1/management/supplier-evaluations/{evaluation.pk}/")
    assert rejected_delete.status_code == 403
    assert SupplierEvaluation.objects.filter(pk=evaluation.pk).exists()
    assert evaluation.overall_score == Decimal("4.00")
    submit_supplier_evaluation(evaluation, owner, approver)
    approve_supplier_evaluation(evaluation, approver)
    evaluation.refresh_from_db()
    assert evaluation.state == EvaluationState.APPROVED
    client.force_login(owner)
    assert client.get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 200
    assert client.get(reverse("management:supplier-evaluation-list")).status_code == 200


@pytest.mark.django_db
def test_continuity_exercise_completion_hides_rto_rpo_for_product_plan(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    prod = product(unit, owner)
    plan = ContinuityPlan.objects.create(
        code="PC-PROD",
        title="Product recovery",
        product=prod,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    client.force_login(owner)
    complete_url = reverse("management:continuity-exercise-complete", args=[exercise.pk])
    response = client.get(complete_url)
    assert response.status_code == 200
    assert "achieved_rto_hours" not in response.context["form"].fields
    assert "achieved_rpo_hours" not in response.context["form"].fields

    response = client.post(
        complete_url,
        {
            "outcome": "SUCCESS",
            "occurred_on": timezone.localdate().isoformat(),
            "findings": "",
            "corrective_actions": "",
        },
    )
    assert response.status_code == 302
    exercise.refresh_from_db()
    assert exercise.outcome == "SUCCESS"
    assert exercise.achieved_rto_hours is None
    assert exercise.achieved_rpo_hours is None

    detail = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    thead = detail.split("<thead>")[1].split("</thead>")[0]
    assert thead.count("<th>") == 4


@pytest.mark.django_db
def test_continuity_exercise_rejects_negative_achieved_values(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-NEG",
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
    exercise = ContinuityExercise(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        occurred_on=timezone.localdate(),
        led_by=owner,
        outcome=ExerciseOutcome.SUCCESS,
        achieved_rto_hours=Decimal("-1"),
        achieved_rpo_hours=Decimal("0"),
    )
    with pytest.raises(ValidationError):
        exercise.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize("can_manage_tasks", [True, False])
def test_partial_exercise_sends_approved_plan_to_review_and_creates_improvement_task(
    unit, user_factory, can_manage_tasks
):
    from core.models import AccessRole, RoleAssignment
    from governance.service_management_models import ServiceImprovement
    from tests.support.work import grant_work_management

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    if can_manage_tasks:
        owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
        grant_work_management(owner, unit=unit)
    else:
        # Built-in governance managers take part in tasks; strip that to cover the no-task path.
        owner = user_factory(role=None)
        role = AccessRole.objects.create(code="GOV_NO_TASKS", name="Governance without tasks")
        role.capabilities.set(
            AccessRole.objects.get(code=Role.GOVERNANCE_MANAGER).capabilities.exclude(
                code__startswith="management.tasks."
            )
        )
        RoleAssignment.objects.create(user=owner, role=role, unit=unit)
    service = Service.objects.create(
        name="Service with partial exercise",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-PARTIAL",
        title="Plan with partial exercise",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )

    complete_continuity_exercise(
        exercise,
        owner,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=timezone.localdate(),
        achieved_rto_hours=Decimal("6.00"),
        achieved_rpo_hours=Decimal("3.00"),
        findings="The restoration exceeded the objective.",
        corrective_actions="Review the failover procedure.",
        action_due=timezone.localdate() + timedelta(days=10),
    )

    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    assert Notification.objects.filter(
        recipient=owner, link=reverse("management:continuity-detail", args=[plan.pk])
    ).exists()
    improvement = ServiceImprovement.objects.get(continuity_exercise=exercise)
    # Without task-management capability the review still happens; the audit shows no task.
    assert (improvement.task_id is not None) is can_manage_tasks
    transition = AuditEvent.objects.get(
        object_type="governance.continuityplan", object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED"
    )
    assert transition.metadata["improvement_task"] == (str(improvement.task_id) if can_manage_tasks else None)


@pytest.mark.django_db
def test_supplier_evaluation_rejects_ineligible_evaluator_and_manager_can_repair_legacy_draft(
    client,
    unit,
    user_factory,
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.CONTRACT_MANAGER, unit=None)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier with legacy evaluation")
    Contract.objects.create(number="10", year=2026, object="Service", supplier=supplier, unit=unit)
    payload = {
        "supplier": str(supplier.pk),
        "unit": str(unit.pk),
        "period_start": str(timezone.localdate() - timedelta(days=30)),
        "period_end": str(timezone.localdate()),
        "evaluator": viewer.pk,
        "quality_score": 4,
        "timeliness_score": 4,
        "support_score": 4,
        "compliance_score": 4,
        "findings": "Evaluation in preparation.",
    }

    client.force_login(manager)
    rejected = client.post(
        "/api/v1/management/supplier-evaluations/",
        payload,
        content_type="application/json",
    )

    assert rejected.status_code == 400
    assert "evaluator" in rejected.json()["error"]["detail"]

    legacy_draft = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=viewer,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Draft prior to evaluator validation.",
    )
    client.force_login(manager)
    repaired = client.patch(
        f"/api/v1/management/supplier-evaluations/{legacy_draft.pk}/",
        {"evaluator": manager.pk},
        content_type="application/json",
    )

    assert repaired.status_code == 200, repaired.json()
    legacy_draft.refresh_from_db()
    assert legacy_draft.evaluator == manager


@pytest.mark.django_db
def test_continuity_closure_retirement_and_supplier_action_remove_pending_item(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Recovery service",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-CICLO",
        title="Plan with closure",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan_execution(continuity=plan)
    completed_exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    plan_execution(continuity=plan)
    cancelled_exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate() + timedelta(days=1),
        led_by=owner,
    )

    client.force_login(owner)
    delete_response = client.delete(f"/api/v1/management/continuity/exercises/{completed_exercise.pk}/")
    assert delete_response.status_code == 403
    assert ContinuityExercise.objects.filter(pk=completed_exercise.pk).exists()

    with pytest.raises(ValidationError, match="future date"):
        plan_execution(continuity=completed_exercise.plan)
        complete_continuity_exercise(
            completed_exercise,
            owner,
            outcome=ExerciseOutcome.SUCCESS,
            occurred_on=timezone.localdate() + timedelta(days=1),
        )
    with pytest.raises(ValidationError, match="shall not precede implementation"):
        plan_execution(continuity=completed_exercise.plan)
        complete_continuity_exercise(
            completed_exercise,
            owner,
            outcome=ExerciseOutcome.PARTIAL,
            occurred_on=timezone.localdate(),
            corrective_actions="Perform a complementary adjustment.",
            action_due=timezone.localdate() - timedelta(days=1),
        )
    completed_exercise.refresh_from_db()
    assert completed_exercise.outcome == ExerciseOutcome.PLANNED

    plan_execution(continuity=completed_exercise.plan)
    complete_continuity_exercise(
        completed_exercise,
        owner,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=timezone.localdate(),
        achieved_rto_hours=Decimal("4.50"),
        achieved_rpo_hours=Decimal("2.25"),
        findings="The restoration exceeded the objectives.",
        corrective_actions="Adjust the procedure.",
        action_due=timezone.localdate() + timedelta(days=15),
    )
    completed_exercise.refresh_from_db()
    assert completed_exercise.closed_at == timezone.localdate()
    assert completed_exercise.outcome == ExerciseOutcome.PARTIAL
    with pytest.raises(ValidationError, match="planned exercises"):
        retire_continuity_plan(plan, owner, reason="Plan superseded.")
    with pytest.raises(ValidationError, match="reason"):
        cancel_continuity_exercise(cancelled_exercise, owner, reason="")
    cancel_continuity_exercise(
        cancelled_exercise,
        owner,
        reason="Exercise replaced by a joint simulation.",
    )
    cancelled_exercise.refresh_from_db()
    assert cancelled_exercise.closed_at == timezone.localdate()
    assert cancelled_exercise.cancellation_reason
    with pytest.raises(ValidationError, match="reason"):
        retire_continuity_plan(plan, owner, reason="")
    retire_continuity_plan(plan, owner, reason="Plan superseded by a new strategy.")
    plan.refresh_from_db()
    assert plan.status == "RETIRED"
    assert plan.retired_by == owner
    delete_plan_response = client.delete(f"/api/v1/management/continuity/plans/{plan.pk}/")
    assert delete_plan_response.status_code == 403
    assert ContinuityPlan.objects.filter(pk=plan.pk).exists()
    assert plan.exercises.count() == 2

    supplier = Supplier.objects.create(legal_name="Supplier with corrective action")
    Contract.objects.create(
        number="31",
        year=2026,
        object="Managed service",
        supplier=supplier,
        unit=unit,
    )
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=owner,
        quality_score=3,
        timeliness_score=2,
        support_score=3,
        compliance_score=4,
        findings="Inconsistent response time.",
        action_plan="Review support escalation.",
        action_due=timezone.localdate(),
    )
    submit_supplier_evaluation(evaluation, owner, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(evaluation)
    before = collect_open_responsibilities(owner, raw_domain="fornecedores")["tasks"]
    assert any(item["title"].startswith("Action plan") for item in before)

    with pytest.raises(ValidationError, match="observation and evidence"):
        complete_supplier_action(
            evaluation,
            owner,
            responsible=owner,
            notes="",
            evidence_url="",
        )
    completed = client.post(
        reverse("management:supplier-evaluation-complete-action", args=[evaluation.pk]),
        {
            "action_responsible": str(owner.pk),
            "action_completion_notes": "Escalation flow updated and validated.",
            "action_evidence_url": "https://evidencias.example.gov.br/acao-31",
        },
    )
    assert completed.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.action_responsible == owner
    assert evaluation.action_completed_by == owner
    assert evaluation.action_completed_at is not None
    after = collect_open_responsibilities(owner, raw_domain="fornecedores")["tasks"]
    assert not any(item["title"].startswith("Action plan") for item in after)


@pytest.mark.django_db
def test_supplier_action_can_close_after_historical_evaluator_is_deactivated(
    unit,
    user_factory,
):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier with historical evaluator")
    Contract.objects.create(
        number="32",
        year=2026,
        object="Continued service",
        supplier=supplier,
        unit=unit,
    )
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
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(evaluation)
    evaluator.is_active = False
    with pytest.raises(ValidationError, match="Reassign open tasks"):
        evaluator.save(update_fields=["is_active"])
    evaluator.is_active = True

    completed = complete_supplier_action(
        evaluation,
        reviewer,
        responsible=reviewer,
        notes="Follow-up reviewed.",
        evidence_url="https://evidencias.example.gov.br/acao-32",
    )

    assert completed.action_completed_by == reviewer
    assert completed.action_completed_at is not None
    evaluator.is_active = False
    evaluator.save(update_fields=["is_active"])


@pytest.mark.django_db
def test_governance_api_is_scoped_by_unit(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    hidden_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    GovernanceRisk.objects.create(
        code="VISIBLE",
        title="Visible",
        description="In scope",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=unit,
        owner=owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    GovernanceRisk.objects.create(
        code="HIDDEN",
        title="Hidden",
        description="Out of scope",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=other_unit,
        owner=hidden_owner,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    client.force_login(owner)
    response = client.get("/api/v1/management/risks/")
    assert response.status_code == 200
    assert {item["code"] for item in response.json()["results"]} == {"VISIBLE"}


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
            "period_start": (timezone.localdate().replace(day=1) - timedelta(days=60)).isoformat(),
            "period_end": (timezone.localdate().replace(day=1) - timedelta(days=1)).isoformat(),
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
def test_change_api_uses_submit_and_terminal_decision_actions(client, unit, user_factory):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    target = Application.objects.create(
        name="Application affected by the change",
        description="Application",
        unit=unit,
    )
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        external_reference="CHG-API-1",
        title="Update through the API",
        description="Change with an explicit decision.",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=author,
        requester=author,
        planned_start=start,
        planned_end=start + timedelta(hours=1),
        likelihood=2,
    )
    change.target_nodes.add(target.topology_node)
    client.force_login(author)

    direct_state = client.patch(
        f"/api/v1/management/changes/{change.pk}/",
        {"status": ChangeStatus.APPROVED},
        content_type="application/json",
    )
    assert direct_state.status_code == 200
    change.refresh_from_db()
    assert change.status == ChangeStatus.DRAFT

    submitted = client.post(
        f"/api/v1/management/changes/{change.pk}/submit/",
        {"reviewer": str(reviewer.pk)},
        content_type="application/json",
    )
    assert submitted.status_code == 200
    assert submitted.json()["status"] == ChangeStatus.ASSESSED

    client.force_login(reviewer)
    missing_reason = client.post(
        f"/api/v1/management/changes/{change.pk}/reject/",
        {"notes": ""},
        content_type="application/json",
    )
    assert missing_reason.status_code == 400
    rejected = client.post(
        f"/api/v1/management/changes/{change.pk}/reject/",
        {"notes": "Window incompatible with the critical period."},
        content_type="application/json",
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == ChangeStatus.REJECTED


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
