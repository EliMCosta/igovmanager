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
    ReferenceValue,
    ReferenceValueKind,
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


def reference(kind: str, code: str) -> ReferenceValue:
    return ReferenceValue.objects.get(kind=kind, code=code)


def create_risk(unit, owner, **overrides):
    today = timezone.localdate()
    values = {
        "code": "R-01",
        "title": "Indisponibilidade prolongada",
        "description": "Falha simultânea de dependências críticas.",
        "category": reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY"),
        "unit": unit,
        "owner": owner,
        "probability": 5,
        "impact": 5,
        "residual_probability": 2,
        "residual_impact": 3,
        "response": RiskResponse.MITIGATE,
        "treatment_plan": "Implantar redundância.",
        "next_review": today + timedelta(days=30),
        "status": RiskStatus.OPEN,
    }
    values.update(overrides)
    return GovernanceRisk.objects.create(**values)


def risk_payload(risk=None, **overrides):
    values = {
        "code": risk.code if risk else "R-WEB",
        "title": risk.title if risk else "Risco de teste",
        "description": "Descrição do risco.",
        "category": (risk.category if risk else reference(ReferenceValueKind.RISK_CATEGORY, "CONTINUITY")).pk,
        "unit": risk.unit_id if risk else None,
        "owner": risk.owner_id if risk else None,
        "probability": risk.probability if risk else 4,
        "impact": risk.impact if risk else 4,
        "residual_probability": risk.residual_probability if risk else 2,
        "residual_impact": risk.residual_impact if risk else 2,
        "response": (risk.response if risk else RiskResponse.MITIGATE),
        "treatment_plan": risk.treatment_plan if risk else "Tratar o risco.",
        "next_review": (timezone.localdate() + timedelta(days=30)).isoformat(),
        "status": (risk.status if risk else RiskStatus.OPEN),
    }
    values.update(overrides)
    return {key: value for key, value in values.items() if value is not None}


@pytest.mark.django_db
def test_risk_policy_approve_supersedes_previous(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=None)
    assert RiskPolicy.current().version == 1  # seeded by migration 0024
    draft = RiskPolicy.objects.create(version=2, notes="Ajuste de tolerância.")

    approved = approve_risk_policy(draft, actor)

    assert approved.state == RiskPolicyState.APPROVED
    assert approved.approved_by == actor
    draft.refresh_from_db()
    assert RiskPolicy.current().pk == approved.pk
    assert (
        RiskPolicy.objects.get(version=1).state == RiskPolicyState.SUPERSEDED
    )
    with pytest.raises(ValidationError):
        approve_risk_policy(approved, actor)


def test_risk_schema_describes_computed_response_types():
    schema = SchemaGenerator().get_schema(public=True)
    fields = schema["components"]["schemas"]["GovernanceRisk"]["properties"]
    assert fields["policy_version"]["type"] == "integer"
    assert fields["policy_version"]["nullable"] is True
    assert fields["posture"]["type"] == "object"
    assert fields["latest_assessment"]["nullable"] is True
    assert fields["latest_assessment"]["allOf"] == [
        {"$ref": "#/components/schemas/GovernanceRiskAssessment"}
    ]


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

    history = record_risk_snapshot(risk, owner, decision=RiskAssessmentDecision.REASSESSMENT)

    assert history.policy == RiskPolicy.current()
    assert history.residual_probability == risk.residual_probability
    assert AuditEvent.objects.filter(
        action="RISK_ASSESSED", object_id=str(risk.pk)
    ).exists()


@pytest.mark.django_db
def test_record_risk_snapshot_enforces_acceptance_rules(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response=RiskResponse.ACCEPT)

    with pytest.raises(ValidationError):
        record_risk_snapshot(risk, owner, decision=RiskAssessmentDecision.ACCEPTANCE)

    record_risk_snapshot(
        risk,
        owner,
        decision=RiskAssessmentDecision.ACCEPTANCE,
        rationale="Dentro do apetite institucional.",
        accepted_until=timezone.localdate() + timedelta(days=180),
    )
    fallback = record_risk_snapshot(
        risk, owner, decision=RiskAssessmentDecision.REASSESSMENT
    )
    assert fallback.accepted_until is not None
    assert fallback.rationale == "Dentro do apetite institucional."


@pytest.mark.django_db
def test_risk_assessment_history_is_immutable(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    history = record_risk_snapshot(risk, owner, decision=RiskAssessmentDecision.INITIAL)

    with pytest.raises(ValidationError):
        history.save()
    with pytest.raises(ValidationError):
        history.delete()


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

    unchanged = client.post(
        reverse("management:risk-edit", args=[risk.pk]), risk_payload(risk)
    )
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
    assert response.url == reverse("management:risk-detail", args=[risk.pk])
    assert (
        GovernanceRiskAssessment.objects.filter(
            risk=risk, decision=RiskAssessmentDecision.INITIAL
        ).count()
        == 1
    )
