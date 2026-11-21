"""Periodic control evidence is reused by a deliberate risk decision, without retesting."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from compliance.models import AssessmentCampaign, ControlAssessment, ControlException, ExceptionStatus
from compliance.models import TestExecution as ControlTestExecution
from compliance.services.workflow import approve_assessment, submit_assessment
from core.models import Notification, Role
from governance.services.risks import (
    record_risk_snapshot,
    risk_control_posture,
    risk_review_context,
    schedule_risk_reviews,
)
from tests.support import compliance as cases
from tests.support.compliance import evidence_file
from tests.support.compliance_campaigns import running_campaign
from tests.support.risk_governance import create_risk, risk_payload

catalog_factory = cases.catalog_factory
pytestmark = pytest.mark.django_db


@pytest.fixture
def review_case(catalog_factory, user_factory, unit):
    owner, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    risk = create_risk(unit, owner)
    risk.program_controls.add(assessment.program_control, through_defaults={"linked_by": owner})
    record_risk_snapshot(risk, owner)
    cases.complete_control_test(assessment, owner)
    assessment.result = "CONFORMS"
    assessment.actual_maturity = 3
    assessment.justification = "Periodic evidence confirms the control."
    assessment.reviewer = reviewer
    assessment.save()
    from compliance.services.evidence import create_evidence

    create_evidence(
        actor=owner,
        program=campaign.program,
        assessment=assessment,
        title="Periodic control evidence",
        upload=evidence_file("https://example.org/periodic-evidence"),
    )
    return owner, reviewer, risk, assessment


def counts():
    return tuple(
        model.objects.count() for model in (AssessmentCampaign, ControlAssessment, ControlTestExecution)
    )


@pytest.mark.locale("pt-br")
def test_approved_cycle_reused_without_retesting(client, review_case):
    owner, reviewer, risk, assessment = review_case
    assert not risk_review_context(risk, owner)["sources"]
    submit_assessment(assessment, owner)
    assert not risk_review_context(risk, owner)["sources"]
    approve_assessment(assessment, reviewer)
    before = counts()
    context = risk_review_context(risk, owner)
    assert context["pending"]
    assert context["sources"][0]["assessment_id"] == str(assessment.pk)
    schedule_risk_reviews()
    notifications = Notification.objects.filter(dedup_key__startswith=f"risk-review:{risk.pk}:")
    assert notifications.count() == 1
    schedule_risk_reviews()
    assert notifications.count() == 1
    client.force_login(owner)
    url = reverse("management:risk-edit", args=[risk.pk])
    with override("pt-br"):
        page = client.get(url)
        assert page.status_code == 200
        assert "Reavaliar o risco até" in page.text
        assert "Ver avaliação e evidências existentes" in page.text
        assert reverse("compliance:assessment-detail", args=[assessment.pk]) in page.text
        assert 'name="record_reassessment"' not in page.text
    previous = risk.assessments.count()
    data = risk_payload(risk, program_control_ids=[assessment.program_control_id])
    response = client.post(url, data)
    assert response.status_code == 302
    assert risk.assessments.count() == previous
    assert risk_review_context(risk, owner)["pending"]
    data["rationale"] = "Existing evidence and unchanged context support maintaining the risk assessment."
    response = client.post(url, data)
    assert response.status_code == 302, response.context["form"].errors
    risk.refresh_from_db()
    assert risk.assessments.count() == previous + 1
    assert risk.assessments.first().rationale == data["rationale"]
    assert risk.residual_probability == 2 and risk.residual_impact == 3
    assert risk.assessments.first().reporting_snapshot["control_review_sources"] == context["sources"]
    assert not risk_review_context(risk, owner)["pending"]
    assert not notifications.filter(read_at=None).exists()
    assert counts() == before
    schedule_risk_reviews()
    assert notifications.count() == 1


def test_api_keeps_unchanged_ratings_and_both_assessments(client, review_case):
    owner, _, risk, _ = review_case
    initial = risk.assessments.get()
    client.force_login(owner)
    rationale = "The latest review confirms the existing exposure."
    response = client.patch(
        f"/api/v1/management/risks/{risk.pk}/",
        {"rationale": rationale},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    latest, previous = risk.assessments.all()
    assert previous == initial and latest.assessed_by == owner and latest.rationale == rationale
    assert (latest.residual_probability, latest.residual_impact) == (
        previous.residual_probability,
        previous.residual_impact,
    )


def test_only_owner_can_confirm_unchanged_assessment(client, review_case, user_factory):
    owner, reviewer, risk, assessment = review_case
    other = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(other)
    before = risk.assessments.count()
    response = client.post(
        reverse("management:risk-edit", args=[risk.pk]),
        risk_payload(
            risk,
            program_control_ids=[assessment.program_control_id],
            rationale="Keep assessment",
        ),
    )
    assert response.status_code == 200
    assert "rationale" in response.context["form"].errors
    assert risk.assessments.count() == before


def test_deadline_still_applies_without_controls(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    risk = create_risk(unit, owner, next_review=timezone.localdate() - timedelta(days=1))
    assert not risk_review_context(risk, owner)["sources"]
    schedule_risk_reviews()
    assert Notification.objects.filter(dedup_key__startswith=f"risk-review:{risk.pk}:").exists()


def test_out_of_scope_sources_are_not_disclosed(review_case, user_factory, other_unit):
    owner, reviewer, risk, assessment = review_case
    submit_assessment(assessment, owner)
    approve_assessment(assessment, reviewer)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    assert not risk_review_context(risk, outsider)["sources"]


def test_active_control_exception_preserves_origin_evaluation_and_review_context(review_case):
    owner, reviewer, risk, assessment = review_case
    submit_assessment(assessment, owner)
    approve_assessment(assessment, reviewer)
    ControlException.objects.create(
        program_control=assessment.program_control,
        justification="Temporary local exception while migrating controls.",
        compensating_controls="Daily manual audit log review.",
        valid_until=timezone.localdate() + timedelta(days=30),
        status=ExceptionStatus.APPROVED,
        requested_by=owner,
        decided_by=reviewer,
        decided_at=timezone.now(),
    )

    posture = risk_control_posture(risk)
    assert posture["exception_count"] == 1
    assert posture["origin_evaluated_count"] == 1
    assert posture["suspended_count"] == 1
    assert posture["evaluated_count"] == 0
    assert posture["controls"][0]["result"] == "EXCEPTION"

    context = risk_review_context(risk, owner)
    assert context["pending"] is True
    assert len(context["rows"]) == 1
    assert context["rows"][0]["assessment"].pk == assessment.pk
    assert context["rows"][0]["suspended"] is True
    assert len(context["sources"]) == 1
    assert context["sources"][0]["assessment_id"] == str(assessment.pk)
    assert context["sources"][0]["exception"] is True
