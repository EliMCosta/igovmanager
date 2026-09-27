from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from core.models import AuditEvent, Role
from governance.models import (
    GovernanceRisk,
    GovernanceRiskAssessment,
    RiskAssessmentDecision,
    RiskPolicy,
    RiskPolicyState,
    RiskResponse,
    RiskStatus,
)
from governance.services.risks import (
    approve_risk_policy,
    ensure_risk_treatment_owner,
    record_risk_snapshot,
)
from tests.support.client import without_analysis
from tests.support.risk_governance import create_risk as create_risk
from tests.support.risk_governance import reference as reference
from tests.support.risk_governance import risk_payload as risk_payload


@pytest.mark.django_db
def test_risk_policy_approve_supersedes_previous(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    assert RiskPolicy.current().version == 1  # Seeded during database initialization.
    draft = RiskPolicy.objects.create(version=2, notes="Ajuste de tolerância.")

    approved = approve_risk_policy(draft, actor)

    assert approved.state == RiskPolicyState.APPROVED
    assert approved.approved_by == actor
    draft.refresh_from_db()
    assert RiskPolicy.current().pk == approved.pk
    assert RiskPolicy.objects.get(version=1).state == RiskPolicyState.SUPERSEDED
    with pytest.raises(ValidationError):
        approve_risk_policy(approved, actor)


def test_risk_schema_describes_computed_response_types():
    schema = SchemaGenerator().get_schema(public=True)
    fields = schema["components"]["schemas"]["GovernanceRisk"]["properties"]
    assert fields["policy_version"]["type"] == "integer"
    assert fields["policy_version"]["nullable"] is True
    assert fields["posture"]["type"] == "object"
    assert fields["latest_assessment"]["nullable"] is True
    assert fields["latest_assessment"]["allOf"] == [{"$ref": "#/components/schemas/GovernanceRiskAssessment"}]


@pytest.mark.django_db
def test_risk_policy_validation_and_immutability(user_factory):
    user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    bad = RiskPolicy(version=2, medium_threshold=12, high_threshold=10)
    with pytest.raises(ValidationError):
        bad.full_clean()

    draft = RiskPolicy.objects.create(version=3)
    draft.notes = "Ainda editável."
    draft.save()

    current = RiskPolicy.current()
    current.high_threshold = 15
    with pytest.raises(ValidationError):
        current.save()


@pytest.mark.django_db
def test_record_risk_snapshot_creates_assessment_and_audit_event(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    history = record_risk_snapshot(risk, owner)

    assert history.policy == RiskPolicy.current()
    assert history.residual_probability == risk.residual_probability
    assert AuditEvent.objects.filter(action="RISK_ASSESSED", object_id=str(risk.pk)).exists()


@pytest.mark.django_db
def test_record_risk_snapshot_derives_initial_then_reassessment(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    initial = record_risk_snapshot(risk, owner)
    assert initial.decision == RiskAssessmentDecision.INITIAL

    reassessed = record_risk_snapshot(risk, owner)
    assert reassessed.decision == RiskAssessmentDecision.REASSESSMENT


@pytest.mark.django_db
def test_record_risk_snapshot_derives_treatment_when_treatment_fields_change(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)

    risk.treatment_plan = "Plano de mitigação revisado."
    risk.full_clean()
    risk.save()
    treated = record_risk_snapshot(risk, owner)

    assert treated.decision == RiskAssessmentDecision.TREATMENT


@pytest.mark.django_db
def test_record_risk_snapshot_derives_closure_on_status_transition(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)

    risk.status = RiskStatus.CLOSED
    risk.full_clean()
    risk.save()
    closed = record_risk_snapshot(risk, owner, rationale="Risco mitigado e encerrado.")

    assert closed.decision == RiskAssessmentDecision.CLOSURE


@pytest.mark.django_db
def test_record_risk_snapshot_enforces_acceptance_rules(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)

    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner)

    accepted = record_risk_snapshot(
        risk,
        owner,
        rationale="Dentro do apetite institucional.",
        accepted_until=timezone.localdate() + timedelta(days=180),
    )
    assert accepted.decision == RiskAssessmentDecision.ACCEPTANCE

    fallback = record_risk_snapshot(risk, owner)
    assert fallback.decision == RiskAssessmentDecision.REASSESSMENT
    assert fallback.accepted_until is not None
    assert fallback.rationale == "Dentro do apetite institucional."


@pytest.mark.django_db
def test_record_risk_snapshot_acceptance_terms_change_requires_fresh_rationale(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)
    record_risk_snapshot(
        risk,
        owner,
        rationale="Dentro do apetite institucional.",
        accepted_until=timezone.localdate() + timedelta(days=180),
    )

    # Extending the acceptance without a fresh rationale is refused, not silently inherited.
    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner, accepted_until=timezone.localdate() + timedelta(days=365))

    renewed = record_risk_snapshot(
        risk,
        owner,
        rationale="Renovado após nova análise de apetite.",
        accepted_until=timezone.localdate() + timedelta(days=365),
    )
    assert renewed.decision == RiskAssessmentDecision.ACCEPTANCE


@pytest.mark.django_db
def test_risk_assessment_history_is_immutable(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    history = record_risk_snapshot(risk, owner)

    with pytest.raises(ValidationError):
        history.save()
    with pytest.raises(ValidationError):
        history.delete()


def test_governance_risk_assessment_input_serializer_ignores_decision():
    from governance.serializers import GovernanceRiskAssessmentInputSerializer

    serializer = GovernanceRiskAssessmentInputSerializer(
        data={"decision": "MIGRATION", "rationale": "Justificativa"}
    )
    assert serializer.is_valid(), serializer.errors
    assert "decision" not in serializer.validated_data


@pytest.mark.django_db
def test_ensure_risk_treatment_owner_guard(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    ensure_risk_treatment_owner(owner, risk, {"residual_impact": 4})
    ensure_risk_treatment_owner(manager, risk, {})
    ensure_risk_treatment_owner(manager, risk, {"residual_impact": risk.residual_impact})
    with pytest.raises(PermissionDenied):
        ensure_risk_treatment_owner(manager, risk, {"residual_impact": 4})


@pytest.mark.django_db
def test_risk_edit_by_non_owner_cannot_change_treatment(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    client.force_login(manager)
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(risk, residual_impact=5),
    )
    assert response.status_code == 403
    risk.refresh_from_db()
    assert risk.residual_impact == 3

    unchanged = client.post(reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk))
    assert unchanged.status_code == 302


@pytest.mark.django_db
def test_risk_create_records_initial_snapshot(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    client.force_login(owner)
    response = client.post(
        reverse("management:risk-create"),
        risk_payload(unit=unit.pk, owner=owner.pk),
    )
    assert response.status_code == 302
    risk = GovernanceRisk.objects.get(code="R-WEB")
    assert without_analysis(response.url) == reverse("management:risk-detail", args=[risk.pk])
    assert (
        GovernanceRiskAssessment.objects.filter(risk=risk, decision=RiskAssessmentDecision.INITIAL).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_risk_detail_hides_refer_button_without_planning_access(client, unit, user_factory):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)

    # A role that can see the risk (GOVERNANCE_MANAGE) but has no planning
    # capability must not see the "Propose planning need" referral button.
    viewer_role = AccessRole.objects.create(code="RISK_VIEW_ONLY", name="Risk viewer")
    viewer_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.GOVERNANCE_MANAGE))
    )
    viewer = user_factory(role=viewer_role, unit=unit)
    client.force_login(viewer)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    assert b"Propose planning need" not in response.content

    # A manager who also holds planning capability sees the button.
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    assert b"Propose planning need" in response.content
