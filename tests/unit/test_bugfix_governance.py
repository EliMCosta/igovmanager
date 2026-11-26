"""Unit regression tests for confirmed governance model and form bugs."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import Role
from governance.architecture_models import (
    ArchitectureScenario,
    ArchitectureSnapshot,
    PlanningProcurementAllocation,
)
from governance.grc_forms import GRCReportForm
from governance.models import (
    ContinuityExercise,
    ContinuityPlan,
    Criticality,
    ExerciseOutcome,
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTObjectiveAlignment,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    PerformanceIndicator,
    PlanningBudgetItem,
    PlanningGuidingDocument,
    ReferenceValue,
    ReferenceValueKind,
    RiskCategoryTolerance,
    RiskPolicy,
    RiskPolicyState,
    Service,
)
from governance.release_models import ItemVersion
from governance.service_management_models import ConfigurationObservation


@pytest.mark.django_db
def test_planning_models_clean_handle_blank_required_fields(planning_case):
    """Blank required FK/year fields must not crash Model.clean() with RelatedObjectDoesNotExist/TypeError."""
    _manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    ict_ver = revision.ict_objective_versions.first()

    # 1. PlanningGuidingDocument.clean() with missing document_revision
    PlanningGuidingDocument().clean()

    # 2. ICTObjectiveAlignment.clean() with missing institutional_objective_version
    ICTObjectiveAlignment(
        ict_objective_version=ict_ver,
        institutional_objective_version=None,
        contribution="Supports objective",
    ).clean()

    # 3. PlanningBudgetItem.clean() with fiscal_year=None
    PlanningBudgetItem(
        plan_revision=revision,
        fiscal_year=None,
        category="Hardware",
        planned_amount=Decimal("100.00"),
    ).clean()


@pytest.mark.django_db
def test_grc_and_architecture_models_clean_handle_blank_fields(unit, user_factory, planning_case):
    """Missing dates/levels/years must not raise unhandled TypeError or ValueError in clean()."""
    _manager, _approver, _cycle, _foundation, _need, _revision, action = planning_case
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    today = timezone.localdate()

    # 1. InstitutionalIndicatorTarget.clean() with fiscal_year=None
    body = GovernanceBody.objects.create(code="BD-ALLOC", name="Board", chair=owner)
    doc = GuidingDocument.objects.create(
        code="DOC-CLEAN", kind=GuidingDocumentKind.INSTITUTIONAL_PLAN, owner=owner
    )
    doc_rev = GuidingDocumentRevision.objects.create(
        document=doc,
        revision=1,
        title="Plan",
        state=GuidingDocumentRevisionState.DRAFT,
        approval_body=body,
        effective_from=today,
        effective_to=today + timedelta(days=365),
        created_by=owner,
    )
    inst_obj = InstitutionalObjective.objects.create(document=doc, code="INST-CLEAN")
    inst_ver = InstitutionalObjectiveVersion.objects.create(
        document_revision=doc_rev,
        objective=inst_obj,
        title="Inst Obj",
        description="Desc",
        expected_outcome="Outcome",
    )
    indicator = PerformanceIndicator(
        code="IND-CLEAN",
        name="Indicator",
        unit=unit,
        owner=owner,
        institutional_objective=inst_obj,
        target_value=Decimal("100"),
    )
    indicator.pk = indicator.pk or indicator._meta.pk.get_default()
    InstitutionalIndicatorTarget(
        institutional_objective_version=inst_ver,
        indicator=indicator,
        fiscal_year=None,
    ).clean()

    # 2. ContinuityPlan.clean() with next_review=None and last_review set
    service = Service.objects.create(
        name="Service Clean", service_type="BUSINESS", description="Desc", unit=unit, owner=owner
    )
    ContinuityPlan(
        code="BCP-CLEAN",
        title="Plan",
        unit=unit,
        service=service,
        owner=owner,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        last_review=today - timedelta(days=10),
        next_review=None,
    ).clean()

    # 3. ContinuityExercise.clean() with scheduled_for=None and occurred_on set
    plan_obj = ContinuityPlan(
        code="BCP-CLEAN-2",
        title="Plan 2",
        unit=unit,
        service=service,
        owner=owner,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        next_review=today + timedelta(days=90),
    )
    ContinuityExercise(
        plan=plan_obj,
        scheduled_for=None,
        occurred_on=today,
        outcome=ExerciseOutcome.SUCCESS,
    ).clean()

    # 4. RiskPolicy.clean() with blank levels/dates
    RiskPolicy(
        version=99,
        appetite_level="",
        capacity_level="",
        escalation_level="",
        effective_from=None,
        next_review=None,
    ).clean()

    # 5. PlanningProcurementAllocation.clean() with fiscal_year=None
    PlanningProcurementAllocation(action=action, fiscal_year=None).clean()


@pytest.mark.django_db
def test_grc_report_form_enforces_save_profile_max_length(unit, user_factory):
    """GRCReportForm.save_profile must reject names longer than GRCReportProfile.name (220 chars)."""
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    form = GRCReportForm(data={"save_profile": "X" * 221}, actor=actor)
    assert form.fields["save_profile"].max_length == 220
    assert not form.is_valid()
    assert "save_profile" in form.errors


@pytest.mark.django_db
def test_architecture_scenario_clean_rejects_non_baseline_snapshot(unit, user_factory, planning_case):
    """ArchitectureScenario.clean() must reject single-record verification snapshots lacking 'elements'."""
    manager, _approver, _cycle, _foundation, _need, revision, _action = planning_case
    verification_snap = ArchitectureSnapshot.objects.create(
        unit=unit,
        owner=manager,
        title="Single record verification",
        captured_by=manager,
        content={"record": {"id": "123", "code": "EL-1"}},
        digest="a" * 64,
    )
    scenario = ArchitectureScenario(
        unit=unit,
        owner=manager,
        title="Scenario",
        plan_revision=revision,
        baseline=verification_snap,
    )
    with pytest.raises(ValidationError):
        scenario.clean()


@pytest.mark.django_db
def test_risk_policy_clean_rejects_capacity_below_existing_category_tolerance(unit, user_factory):
    """Draft RiskPolicy must reject lowering capacity_level below an existing RiskCategoryTolerance."""
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    today = timezone.localdate()
    category = ReferenceValue.objects.filter(kind=ReferenceValueKind.RISK_CATEGORY, active=True).first()
    if category is None:
        category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="OPR", label="Operational"
        )
    policy = RiskPolicy.objects.create(
        version=50,
        state=RiskPolicyState.DRAFT,
        appetite_level=Criticality.LOW,
        capacity_level=Criticality.CRITICAL,
        escalation_level=Criticality.CRITICAL,
        effective_from=today,
        next_review=today + timedelta(days=180),
        created_by=author,
    )
    RiskCategoryTolerance.objects.create(
        policy=policy,
        category=category,
        max_level=Criticality.CRITICAL,
    )
    policy.capacity_level = Criticality.MEDIUM
    policy.escalation_level = Criticality.MEDIUM
    with pytest.raises(ValidationError) as exc:
        policy.full_clean()
    assert "capacity_level" in exc.value.message_dict


@pytest.mark.django_db
def test_configuration_observation_clean_handles_blank_deployment(unit, user_factory):
    """ConfigurationObservation.clean() must not crash with RelatedObjectDoesNotExist when deployment is blank."""
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Service Cobs", service_type="BUSINESS", description="Desc", unit=unit, owner=owner
    )
    version = ItemVersion(
        unit=unit,
        owner=owner,
        service=service,
        label="1.0.0",
        created_by=owner,
    )
    version.pk = version.pk or version._meta.pk.get_default()
    obs = ConfigurationObservation(
        unit=unit,
        owner=owner,
        title="Observed drift",
        source="agent",
        external_id="evt-1",
        deployment=None,
        observed_version=version,
        observed_at=timezone.now(),
    )
    obs.clean()
