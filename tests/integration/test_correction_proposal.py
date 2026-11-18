"""One assessed proposal becomes one owned action, preserving independent confirmation."""

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from compliance.models import FindingConfirmation
from compliance.services.confirmation import confirm_correction
from compliance.services.findings import transition_finding_action
from compliance.services.workflow import approve_assessment
from core.models import AuditEvent, JobPosition, JobPositionKind, Notification, Position, Role, RoleAssignment
from core.positions import save_position
from tests.support import compliance_streamlined as cases
from tests.support.compliance import evidence_file
from tests.support.risk_governance import create_risk

catalog_factory = cases.catalog_factory
assessment_setup = cases.assessment_setup
execution = cases.execution
execution_data = cases.execution_data
pytestmark = pytest.mark.django_db


def proposal_data(run, owner, **changes):
    return execution_data(
        run,
        intent="save",
        **{
            "proposal-present": "1",
            "proposal-title": "Revoke unauthorized access",
            "proposal-description": "Revoke PAM-03 and PAM-08 and retain the access export.",
            "proposal-owner": str(owner),
            "proposal-due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
            **changes,
        },
    )


def test_proposal_survives_old_clients_and_requires_complete_assignment(client, execution):
    assessment, run, assessor, _ = execution
    client.force_login(assessor)
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    bad = client.post(url, proposal_data(run, assessor.pk, **{"proposal-due_date": ""}))
    assert bad.status_code == 200 and bad.context["proposal_form"].errors
    assessment.refresh_from_db()
    assert assessment.correction_proposal == {} and assessment.state == "DRAFT"
    assert client.post(url, proposal_data(run, assessor.pk)).status_code == 302
    assessment.refresh_from_db()
    original = assessment.correction_proposal.copy()
    assert original["author_id"] == assessor.pk
    assert client.post(url, execution_data(run, intent="save")).status_code == 302
    assessment.refresh_from_db()
    assert assessment.correction_proposal == original
    assert (
        AuditEvent.objects.filter(object_id=str(assessment.pk), action="WORKFLOW_CORRECTION_PROPOSAL").count()
        == 1
    )
    empty = {f"proposal-{name}": "" for name in ("title", "description", "owner", "due_date")}
    assert client.post(url, proposal_data(run, assessor.pk, **empty)).status_code == 302
    assessment.refresh_from_db()
    assert assessment.correction_proposal == {}


def test_direct_flow_reuses_proposal_with_position_and_separates_operational_execution(
    client,
    execution,
    unit,
    user_factory,
):
    assessment, run, assessor, approver = execution
    RoleAssignment.objects.create(user=assessor, role_id=Role.COMPLIANCE_MANAGER)
    operator = user_factory(role=Role.GOVERNANCE_MANAGER)
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="OPS", name="Operations")
    seat = save_position(Position(unit=unit, career_position=career, occupant=operator))
    risk = create_risk(unit, operator)
    client.force_login(assessor)
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    data = proposal_data(
        run,
        f"position:{seat.pk}",
        **{
            "result": "PARTIAL",
            "tests-0-result": "FAIL",
            "risks": [risk.pk],
            "evidence-title": "Original access export",
            "evidence-file": SimpleUploadedFile("sample.txt", b"Sample", content_type="text/plain"),
        },
    )
    data["intent"] = "submit"
    assert client.post(url, data).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == "SUBMITTED"
    approve_assessment(assessment, approver, "Reviewed source evidence and proposal")
    from governance.templatetags.igovmanager import localized_date

    panel = client.get(reverse("compliance:assessment-detail", args=[assessment.pk])).text
    assert localized_date(data["proposal-due_date"]) in panel
    assert data["proposal-due_date"] not in panel
    finding = assessment.findings.get()
    # Assignment is a separate operational responsibility, not the assessment executor.
    from compliance.services.findings import reassign_finding

    reassign_finding(finding, approver, owner=operator, reason="Operation owns remediation")
    finding.refresh_from_db()
    assert list(finding.risks.all()) == [risk]
    assert not finding.actions.exists()
    client.force_login(operator)
    detail = reverse("compliance:finding-detail", args=[finding.pk])
    page = client.get(detail)
    form = page.context["disposition_form"]
    assert form.initial["owner"] == f"position:{seat.pk}"
    assert form.initial["title"] == data["proposal-title"]
    decide = reverse("compliance:finding-disposition", args=[finding.pk])
    decision = {name: form.initial.get(name, "") for name in ("title", "description", "owner", "due_date")}
    decision.update(
        inline="1", decision="CORRECT", severity="HIGH", rationale="Apply the existing access policy"
    )
    bad = client.post(decide, {**decision, "due_date": ""})
    assert bad.status_code == 200 and bad.context["disposition_form"].errors
    assert bad.context["disposition_form"]["description"].value() == data["proposal-description"]
    assert not finding.actions.exists()
    invalid_owner = user_factory(role=Role.VIEWER)
    invalid = client.post(decide, {**decision, "owner": invalid_owner.pk})
    assert invalid.status_code == 200 and "owner" in invalid.context["disposition_form"].errors
    assert not finding.actions.exists()
    assert client.post(decide, decision).status_code == 302
    assert client.post(decide, decision).status_code == 200
    action = finding.actions.get()
    assert action.owner == operator and action.owner_holder.position == seat
    assert action.description == data["proposal-description"]
    assert action.risk_treatment_links.exists()
    transition_finding_action(
        action,
        operator,
        "COMPLETED",
        completion_notes="Privileges revoked",
        evidence={
            "title": "Access export after correction",
            "upload": evidence_file("https://example.org/after"),
        },
    )
    with pytest.raises(ValidationError, match="independent"):
        confirm_correction(finding, operator, result="PASS", notes="My own work")
    # The original assessor may review the operation's evidence as second line.
    client.force_login(assessor)
    page = client.get(detail)
    assert page.context["can_confirm"]
    assert 'id="finding-confirmation"' in page.text
    confirm_url = reverse("compliance:finding-confirm", args=[finding.pk])
    bad = client.post(confirm_url, {"inline": "1", "result": "PASS", "notes": ""})
    assert bad.status_code == 200 and bad.context["confirmation_form"].errors
    assert not FindingConfirmation.objects.exists()
    before = (risk.residual_probability, risk.residual_impact)
    assert (
        client.post(
            confirm_url, {"inline": "1", "result": "PASS", "notes": "Verified the export"}
        ).status_code
        == 302
    )
    confirmation = finding.confirmations.get()
    assert confirmation.reviewer == assessor
    risk.refresh_from_db()
    assert (risk.residual_probability, risk.residual_impact) == before
    assert (
        Notification.objects.filter(
            recipient=operator, dedup_key__startswith=f"risk-review:{risk.pk}:correction:"
        ).count()
        == 1
    )
    assessment.refresh_from_db()
    assert assessment.result == "PARTIAL"
    with pytest.raises(ValidationError, match="immutable"):
        assessment.save()
