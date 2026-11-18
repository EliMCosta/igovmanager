"""The operator assesses and remediates; one independent reviewer approves both records."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from compliance.models import ComplianceFinding, ComplianceReport
from compliance.services.confirmation import confirm_correction
from compliance.services.dispositions import decide_disposition
from compliance.services.findings import finding_verifications, transition_finding_action
from compliance.services.followup import finding_followup, pending_followup_q, with_followup
from compliance.services.reports import _csv_content, _pdf_content, build_report_snapshot
from compliance.services.workflow import approve_assessment
from tests.support import compliance_streamlined as cases
from tests.support.compliance import evidence_file

catalog_factory = cases.catalog_factory
assessment_setup = cases.assessment_setup
execution = cases.execution
pytestmark = pytest.mark.django_db


def test_operator_assesses_and_corrects_with_one_independent_reviewer(client, execution, unit):
    from work.models import Task

    assessment, run, operator, reviewer = execution
    risk = cases.submit_deficiency(client, execution, unit)
    assert assessment.executor == operator and assessment.reviewer == reviewer
    with pytest.raises((PermissionDenied, ValidationError)):
        approve_assessment(assessment, operator, "Self approval")
    approve_assessment(assessment, reviewer, "Checked authorization matrix and source evidence")
    finding = assessment.findings.get()
    assert finding.owner == operator and list(finding.risks.all()) == [risk]
    assert not Task.objects.filter(
        source_object_id=str(finding.pk), source_key__icontains="risk-triage"
    ).exists()
    url = reverse("compliance:finding-disposition", args=[finding.pk])
    decision = dict(
        inline="1",
        decision="CORRECT",
        title="Revoke and prevent recurrence",
        owner=operator.pk,
        due_date=assessment.due_date.isoformat(),
        rationale="High privilege exposure; apply the policy",
        description="Revoke two privileges and schedule monthly reconciliation",
    )
    missing = client.post(url, decision)
    assert missing.status_code == 200 and "severity" in missing.context["disposition_form"].errors
    assert not finding.actions.exists()
    assert client.post(url, {**decision, "severity": "HIGH"}).status_code == 302
    finding.refresh_from_db()
    action = finding.actions.get()
    assert finding.severity == "HIGH" and finding.remediation_due_date == action.due_date
    assert action.risk_treatment_links.filter(risk=risk).exists()
    before = risk.residual_score
    transition_finding_action(
        action,
        operator,
        "COMPLETED",
        completion_notes="CHG-01: revoked and scheduled review",
        evidence={
            "title": "Before/after authorization matrix",
            "upload": evidence_file("https://example.org/proof"),
        },
    )
    with pytest.raises(ValidationError, match="independent"):
        confirm_correction(finding, operator, result="PASS", notes="My work")
    confirm_correction(
        finding,
        reviewer,
        result="PASS",
        notes="Compared all ten accounts to approvals; checked recurring review",
    )
    assert not finding_followup(finding)["pending"]
    assessment.refresh_from_db()
    risk.refresh_from_db()
    assert assessment.result == "PARTIAL" and assessment.approved_by == reviewer
    assert risk.residual_score == before
    assert finding.confirmations.get().reviewer == reviewer


def test_unclassified_legacy_finding_stays_pending_and_export_freezes_decision(client, execution, unit):
    assessment, run, operator, reviewer = execution
    cases.submit_deficiency(client, execution, unit)
    approve_assessment(assessment, reviewer, "Reviewed")
    finding = assessment.findings.get()
    decide_disposition(
        finding,
        operator,
        decision="CORRECT",
        rationale="Existing client",
        title="Revoke",
        owner=operator,
        due_date=assessment.due_date,
    )
    action = finding.actions.get()
    transition_finding_action(
        action,
        operator,
        "COMPLETED",
        completion_notes="Changed permissions",
        evidence={"title": "Exact evidence", "upload": evidence_file("https://example.org/exact-proof")},
    )
    confirmation = confirm_correction(
        finding, reviewer, result="PASS", notes="Checked actual grants against authorization"
    )
    assert finding_verifications([finding])[finding.pk]["state"] == "verified"
    assert finding_followup(finding)["classification"] == "pending"
    assert (
        with_followup(ComplianceFinding.objects.filter(pk=finding.pk)).filter(pending_followup_q()).exists()
    )
    snapshot = build_report_snapshot(
        ComplianceReport(program=finding.program, requested_by=reviewer, format="CSV")
    )
    record = snapshot["findings"][0]["confirmations"][0]
    assert record["reviewer_id"] == str(reviewer.pk) and record["notes"] == confirmation.notes
    assert record["controls"] == [assessment.program_control.control.code]
    assert record["evidence"][0]["id"] == str(action.evidence.get().pk)
    assert record["created_at"] == confirmation.created_at.isoformat() and record["current"]
    csv = _csv_content(snapshot).decode("utf-8-sig")
    assert confirmation.notes in csv and action.evidence.get().sha256 in csv
    assert "Changed permissions" in csv
    from io import BytesIO

    from pypdf import PdfReader

    pdf = PdfReader(BytesIO(_pdf_content(snapshot)))
    text = "\n".join(page.extract_text() for page in pdf.pages)
    assert confirmation.notes in text and "Exact evidence" in text
    assert snapshot["results"][0]["result"] == "PARTIAL"
