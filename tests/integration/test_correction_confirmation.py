"""Direct independent confirmation replaces mandatory reassessment of corrections."""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceFinding, FindingConfirmation, FindingDisposition
from compliance.services.confirmation import confirm_correction
from compliance.services.findings import (
    create_finding_action,
    finding_verifications,
    transition_finding_action,
)
from compliance.services.followup import finding_followup
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import evidence_file
from tests.support.compliance_campaigns import running_campaign
from tests.support.risk_governance import create_risk

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


@pytest.fixture
def correction(catalog_factory, user_factory, unit):
    executor, campaign, first = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=first, title="Excess privileges", owner=executor, severity="HIGH"
    )
    finding.risks.add(create_risk(unit, executor))
    FindingDisposition.objects.create(
        finding=finding, decision="KEEP", rationale="Correct the existing implementation"
    )
    action = create_finding_action(
        finding=finding,
        actor=executor,
        title="Remove privileges",
        description="Remove excess access",
        owner=executor,
        due_date=timezone.localdate(),
    )
    transition_finding_action(
        action,
        executor,
        "COMPLETED",
        completion_notes="Removed the two privileges",
        evidence={
            "title": "Access export after correction",
            "upload": evidence_file("https://example.org/evidence"),
        },
    )
    return finding, executor, reviewer, action


def test_direct_confirmation_updates_all_read_models_without_campaign(client, correction):
    from compliance.models import AssessmentCampaign, ComplianceReport, ControlAssessment
    from compliance.services.dashboard import with_finding_status
    from compliance.services.reports import build_report_snapshot
    from work.models import Task

    finding, executor, reviewer, action = correction
    before = (AssessmentCampaign.objects.count(), ControlAssessment.objects.count())
    url = reverse("compliance:finding-confirm", args=[finding.pk])
    client.force_login(executor)
    assert client.get(url).status_code == 403
    assert client.post(url, {"result": "PASS", "notes": "My own work"}).status_code == 403
    client.force_login(reviewer)
    page = client.get(url)
    assert page.status_code == 200
    assert "Removed the two privileges" in page.text
    assert "Access export after correction" in page.text
    assert client.post(url, {"result": "PASS", "notes": ""}).status_code == 200
    assert not FindingConfirmation.objects.exists()
    response = client.post(
        url, {"result": "PASS", "notes": "The access export confirms both permissions were removed."}
    )
    assert response.status_code == 302
    assert (AssessmentCampaign.objects.count(), ControlAssessment.objects.count()) == before
    confirmation = finding.confirmations.get()
    assert confirmation.reviewer == reviewer
    assert confirmation.evidence.get() == action.evidence.get()
    assert finding_followup(finding)["verification"] == "verified"
    assert finding_verifications([finding])[finding.pk]["state"] == "verified"
    assert (
        with_finding_status(ComplianceFinding.objects.filter(pk=finding.pk)).get().finding_status == "CLOSED"
    )
    report = ComplianceReport(program=finding.program, format="CSV", requested_by=reviewer)
    assert build_report_snapshot(report)["findings"][0]["followup"]["verification"] == "verified"
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.status_code == 200 and confirmation.notes in page.text
    assert url not in page.text
    assert (
        Task.objects.get(source_object_id=str(finding.pk), source_key__endswith=":verify-correction").status
        == "DONE"
    )
    with pytest.raises(ValidationError, match="already confirmed"):
        confirm_correction(finding, reviewer, result="PASS", notes="Repeated")
    confirmation.notes = "Changed"
    with pytest.raises(ValidationError, match="immutable"):
        confirmation.save()


def test_return_and_later_correction_preserve_decisions(correction):
    finding, executor, reviewer, _action = correction
    rejected = confirm_correction(finding, reviewer, result="FAIL", notes="One excess permission remains.")
    assert finding_followup(finding)["verification"] == "not_verified"
    assert finding_verifications([finding])[finding.pk]["state"] == "not_verified"
    with pytest.raises(ValidationError, match="was returned"):
        confirm_correction(finding, reviewer, result="PASS", notes="Changed my mind")
    action = create_finding_action(
        finding=finding,
        actor=executor,
        title="Remove remaining permission",
        description="Finish correction",
        owner=executor,
        due_date=timezone.localdate(),
    )
    assert finding_followup(finding)["verification"] == "awaiting"
    with pytest.raises(ValidationError, match="Complete the corrective"):
        confirm_correction(finding, reviewer, result="PASS", notes="Too early")
    transition_finding_action(
        action,
        executor,
        "COMPLETED",
        completion_notes="Removed remaining access",
        evidence={"title": "New export", "upload": evidence_file("https://example.org/new-export")},
    )
    confirm_correction(
        finding, reviewer, result="PASS", notes="Both exports checked and all privileges removed."
    )
    assert finding_followup(finding)["verification"] == "verified"
    rejected.refresh_from_db()
    assert rejected.result == "FAIL" and finding.confirmations.count() == 2


def test_confirmation_requires_independent_scoped_reviewer_and_evidence(correction, user_factory):
    from datetime import timedelta

    from compliance.models import EvidenceArtifact

    finding, executor, reviewer, action = correction
    for user in (executor, user_factory(role=Role.AUDITOR), user_factory(role=None)):
        with pytest.raises(ValidationError, match="independent reviewer"):
            confirm_correction(finding, user, result="PASS", notes="Not allowed")
    EvidenceArtifact.objects.filter(finding_action=action).update(
        valid_until=timezone.localdate() - timedelta(days=1)
    )
    with pytest.raises(ValidationError, match="current evidence"):
        confirm_correction(finding, reviewer, result="PASS", notes="Expired")
    assert not FindingConfirmation.objects.exists()


def test_new_control_and_new_work_require_new_confirmation(correction):
    from compliance.models import SCFControl

    finding, executor, reviewer, _action = correction
    confirm_correction(finding, reviewer, result="PASS", notes="Checked access")
    original = finding.assessment.program_control.control
    extra = SCFControl.objects.create(
        release=original.release, domain=original.domain, code="EXTRA", title="Another control", weight=1
    )
    finding.related_controls.add(extra)
    assert finding_followup(finding)["verification"] == "awaiting"
    assert finding_verifications([finding])[finding.pk]["state"] == "awaiting"
    confirm_correction(finding, reviewer, result="PASS", notes="Evidence also covers the extra control")
    create_finding_action(
        finding=finding,
        actor=executor,
        title="New batch",
        description="Another correction",
        owner=executor,
        due_date=timezone.localdate(),
    )
    assert finding_followup(finding)["verification"] == "awaiting"
    assert finding_verifications([finding])[finding.pk]["state"] is None


@pytest.mark.parametrize("participation", ["owner", "completed_by", "uploaded_by", "finding_owner"])
def test_reviewer_cannot_confirm_their_own_correction_even_with_approval_permission(
    correction, participation
):
    from compliance.models import EvidenceArtifact, FindingAction
    from compliance.permissions import can_review_program

    finding, _executor, reviewer, action = correction
    assert can_review_program(reviewer, finding.program, action="approve")
    if participation == "uploaded_by":
        EvidenceArtifact.objects.filter(finding_action=action).update(uploaded_by=reviewer)
    elif participation == "finding_owner":
        ComplianceFinding.objects.filter(pk=finding.pk).update(owner=reviewer)
    else:
        FindingAction.objects.filter(pk=action.pk).update(**{participation: reviewer})
    with pytest.raises(ValidationError, match="independent reviewer"):
        confirm_correction(finding, reviewer, result="PASS", notes="Cannot approve own work")


def test_archived_program_cannot_receive_confirmation(correction):
    from compliance.models import ComplianceProgram

    finding, _executor, reviewer, _action = correction
    ComplianceProgram.objects.filter(pk=finding.program_id).update(status="ARCHIVED")
    with pytest.raises(ValidationError, match="archived"):
        confirm_correction(finding, reviewer, result="PASS", notes="Too late")
