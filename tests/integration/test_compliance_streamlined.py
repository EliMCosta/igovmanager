from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    FindingActionStatus,
    ReportStatus,
)
from compliance.services.diligences import (
    create_external_audit_diligence,
    create_external_audit_engagement,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.findings import create_finding_action
from compliance.services.workflow import approve_assessment
from core.models import AccessRole, BackgroundJob, Capability, ModuleConfiguration, Role
from tests.support import compliance_assessment_tests as assessment_cases
from tests.support.client import without_analysis, without_analysis_html
from tests.support.compliance_streamlined import execution as _fixture_execution
from tests.support.compliance_streamlined import execution_data as execution_data
from tests.support.compliance_streamlined import submit_deficiency as submit_deficiency
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.risk_governance import create_risk as create_risk

execution = _fixture_execution

catalog_factory = assessment_cases.catalog_factory
assessment_setup = assessment_cases.assessment_setup
pytestmark = pytest.mark.django_db


def test_evaluate_upload_and_submit_in_one_request(client, execution, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    assessment, run, owner, _ = execution
    client.force_login(owner)
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    page = client.get(url)
    assert_references_resolve(without_analysis_html(page.content.decode()))
    response = client.post(
        url,
        execution_data(
            run,
            **{
                "evidence-title": "Sample",
                "evidence-file": SimpleUploadedFile("sample.txt", b"10/10 verified"),
            },
        ),
    )
    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.submitted_by == owner
    assert assessment.evidence.get().file.read() == b"10/10 verified"
    assert assessment.evidence.get().sha256
    assert client.post(url, execution_data(run)).status_code == 403
    assert assessment.evidence.count() == 1


def test_failed_submission_keeps_draft_and_evidence_for_correction(client, execution, unit):
    assessment, run, owner, _ = execution
    client.force_login(owner)
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    data = execution_data(
        run,
        result=ConformityResult.PARTIAL,
        **{
            "tests-0-result": "FAIL",
            "evidence-title": "Sample",
            "evidence-url": "https://example.org/sample",
        },
    )
    response = client.post(url, data, follow=True)
    assert "Draft saved." in without_analysis_html(response.content.decode())
    assert "Link at least one risk or request risk triage" in without_analysis_html(response.content.decode())
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.IN_PROGRESS
    assert assessment.evidence.count() == 1
    assert assessment.test_runs.get().result == "FAIL"
    risk = create_risk(unit, owner)
    response = client.post(
        url,
        execution_data(
            run,
            result=ConformityResult.PARTIAL,
            risks=[risk.pk],
            **{
                "tests-0-result": "FAIL",
            },
        ),
    )
    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.evidence.count() == 1


@pytest.mark.parametrize("file_name,link", [("sample.txt", "https://example.org"), ("active.html", "")])
def test_invalid_upload_preserves_form_without_saving_results(
    client, execution, tmp_path, settings, file_name, link
):
    settings.MEDIA_ROOT = tmp_path
    assessment, run, owner, _ = execution
    client.force_login(owner)
    response = client.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        execution_data(
            run,
            **{
                "evidence-title": "Sample",
                "evidence-file": SimpleUploadedFile(file_name, b"<script>test</script>"),
                "evidence-url": link,
            },
        ),
    )
    assert response.status_code == 200
    assert response.context["form"]["justification"].value() == "Sample verified"
    assert response.context["form"].errors or response.context["evidence_form"].errors
    assessment.refresh_from_db()
    run.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    assert run.result == ""
    assert not assessment.evidence.exists()
    assert not list(tmp_path.rglob("*.*"))


def test_draft_save_remains_on_execution_screen_and_checks_executor(client, execution):
    assessment, run, owner, reviewer = execution
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    client.force_login(reviewer)
    assert client.post(url, execution_data(run)).status_code == 403
    client.force_login(owner)
    response = client.post(url, execution_data(run, intent="save"))
    assert response.status_code == 302 and without_analysis(response.url) == url
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.IN_PROGRESS
    assert assessment.submitted_at is None


@pytest.mark.parametrize("upload", [False, True])
def test_disabled_evidence_blocks_inline_assessment_upload_before_saving(
    client, execution, tmp_path, settings, upload
):
    settings.MEDIA_ROOT = tmp_path
    assessment, run, owner, _ = execution
    ModuleConfiguration.objects.create(disabled_keys=["compliance-evidence"])
    client.force_login(owner)
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    page = client.get(url)
    assert page.status_code == 200
    assert 'name="evidence-title"' not in without_analysis_html(page.content.decode())
    evidence = {"evidence-title": "Sample"}
    if upload:
        evidence["evidence-file"] = SimpleUploadedFile("sample.txt", b"Verified")
    else:
        evidence["evidence-url"] = "https://example.org/sample"
    response = client.post(url, execution_data(run, intent="save", **evidence))
    assert response.status_code == 403
    assessment.refresh_from_db()
    run.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    assert run.result == ""
    assert not assessment.evidence.exists()
    assert not list(tmp_path.rglob("*.*"))
    assert client.post(url, execution_data(run, intent="save")).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.IN_PROGRESS


def test_review_assigns_correction_without_changing_control_owner(client, execution, unit, user_factory):
    assessment, _, owner, reviewer = execution
    risk = submit_deficiency(client, execution, unit)
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(reviewer)
    url = reverse("compliance:assessment-review", args=[assessment.pk, "approve"])
    data = {
        "notes": "Sufficient sample",
        "severity": "HIGH",
        "remediation_due_date": timezone.localdate() + timedelta(days=10),
        "create_action": "on",
        "action_title": "Review access",
        "action_description": "Remove undue permissions",
        "action_owner": executor.pk,
        "action_due_date": timezone.localdate() + timedelta(days=5),
    }
    response = client.post(url, data)
    assert response.status_code == 302
    finding = assessment.findings.get()
    assert finding.owner == owner and list(finding.risks.all()) == [risk]
    assert finding.actions.get().owner == executor
    assert finding.severity == "HIGH"
    assessment.refresh_from_db()
    assessment.campaign.refresh_from_db()
    assert assessment.approved_by == reviewer
    assert assessment.campaign.status == CampaignStatus.COMPLETED
    assert without_analysis(response.url) == reverse("compliance:finding-detail", args=[finding.pk])
    assert client.post(url, data).status_code == 200
    assert finding.actions.count() == 1

    detail = reverse("compliance:finding-detail", args=[finding.pk])
    action = finding.actions.get()
    client.force_login(owner)
    page = client.get(detail)
    assert page.context["next_action"]["action_url"] == detail + "#finding-disposition"
    form = page.context["disposition_form"]
    assert form["action"].value() == action.pk
    assert not form["decision"].value()
    assert not form["rationale"].value()
    disposition_url = reverse("compliance:finding-disposition", args=[finding.pk])
    response = client.post(disposition_url, {"action": action.pk, "decision": "CORRECT"})
    assert response.status_code == 200 and "rationale" in response.context["form"].errors
    response = client.post(
        disposition_url,
        {
            "action": action.pk,
            "decision": "CORRECT",
            "severity": "HIGH",
            "rationale": "Use the existing action",
        },
    )
    assert response.status_code == 302 and finding.disposition.action_id == action.pk
    assert finding.actions.count() == 1
    client.force_login(executor)
    assert client.get(detail).context["next_action"]["action_url"] == detail + f"#finding-action-{action.pk}"
    client.force_login(user_factory(role=Role.AUDITOR))
    assert not client.get(detail).context["next_action"]["action_url"]


def test_invalid_correction_rolls_back_approval_and_preserves_fields(client, execution, unit):
    assessment, _, owner, reviewer = execution
    submit_deficiency(client, execution, unit)
    client.force_login(reviewer)
    response = client.post(
        reverse("compliance:assessment-review", args=[assessment.pk, "approve"]),
        {
            "create_action": "on",
            "action_title": "Fix",
            "action_description": "Details",
            "action_owner": owner.pk,
            "remediation_due_date": timezone.localdate() + timedelta(days=2),
            "action_due_date": timezone.localdate() + timedelta(days=3),
        },
    )
    assert response.status_code == 200
    assert "may not exceed the deadline of the finding" in without_analysis_html(response.content.decode())
    assert response.context["review_form"]["action_title"].value() == "Fix"
    with pytest.raises(ValidationError, match="may not exceed the deadline of the finding"):
        approve_assessment(
            assessment,
            reviewer,
            finding_details={"remediation_due_date": timezone.localdate()},
            action_details={
                "title": "Fix",
                "description": "Details",
                "owner": owner,
                "due_date": timezone.localdate() + timedelta(days=1),
            },
        )
    assessment.refresh_from_db()
    assessment.campaign.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.campaign.status == CampaignStatus.ACTIVE
    assert not assessment.findings.exists()


def test_reviewer_cannot_gain_finding_coordination_permission(client, execution, unit, user_factory):
    assessment, _, owner, _ = execution
    role = AccessRole.objects.create(code="REVIEW_ONLY", name="Review only")
    role.capabilities.set(
        Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.programs.read",
                "compliance.programs.review",
                "compliance.programs.approve",
            }
        )
    )
    reviewer = user_factory(role=role)
    assessment.reviewer = reviewer
    assessment.save()
    submit_deficiency(client, execution, unit)
    client.force_login(reviewer)
    page = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    assert "Forward correction in this review" not in without_analysis_html(page.content.decode())
    response = client.post(
        reverse("compliance:assessment-review", args=[assessment.pk, "approve"]), {"severity": "HIGH"}
    )
    assert response.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    with pytest.raises(ValidationError, match="permission"):
        approve_assessment(assessment, reviewer, finding_details={"severity": "HIGH"})
    client.force_login(owner)
    assert (
        client.post(reverse("compliance:assessment-review", args=[assessment.pk, "approve"])).status_code
        == 403
    )


def test_owner_can_create_and_complete_action_with_evidence(client, execution, unit, tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    assessment, _, owner, reviewer = execution
    submit_deficiency(client, execution, unit)
    approve_assessment(
        assessment,
        reviewer,
        finding_details={"remediation_due_date": timezone.localdate() + timedelta(days=5)},
    )
    finding = assessment.findings.get()
    client.force_login(owner)
    create_url = reverse("compliance:finding-action-create", args=[finding.pk])
    page = client.get(create_url)
    assert page.context["form"]["owner"].value() == owner.pk
    assert page.context["form"]["due_date"].value() == finding.remediation_due_date
    assert (
        client.post(
            create_url,
            {
                "title": "Fix",
                "description": "Review access",
                "owner": owner.pk,
                "due_date": finding.remediation_due_date,
            },
        ).status_code
        == 302
    )
    action = finding.actions.get()
    url = reverse("compliance:finding-action-move", args=[action.pk, "COMPLETED"])
    data = {
        "completion_notes": "Access fixed",
        "title": "Proof",
        "file": SimpleUploadedFile("correction.txt", b"Reviewed"),
    }
    response = client.post(url, data)
    assert response.status_code == 302
    assert "Action completed; awaiting independent confirmation of its evidence." in [
        str(m) for m in get_messages(response.wsgi_request)
    ]
    action.refresh_from_db()
    assert action.status == FindingActionStatus.COMPLETED and action.completed_by == owner
    assert action.evidence.get().file.read() == b"Reviewed"
    assert (
        client.post(
            url, {"completion_notes": "Repeat", "title": "Repeat", "url": "https://example.org"}
        ).status_code
        == 302
    )
    assert action.evidence.count() == 1


def test_completion_requires_notes_and_evidence(client, execution):
    assessment, _, owner, _ = execution
    finding = ComplianceFinding.objects.create(
        program=assessment.campaign.program,
        assessment=assessment,
        title="Failure",
        description="Observation",
        owner=owner,
    )
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Fix",
        description="Details",
        owner=owner,
        due_date=timezone.localdate(),
    )
    client.force_login(owner)
    url = reverse("compliance:finding-action-move", args=[action.pk, "COMPLETED"])
    response = client.post(url, {"title": "Evidence", "url": "https://example.org"})
    assert [str(m) for m in get_messages(response.wsgi_request)] == [
        "Conclusion of action: This field is required."
    ]
    assert not action.evidence.exists()
    client.post(url, {"completion_notes": "Done"})
    action.refresh_from_db()
    assert action.status == FindingActionStatus.OPEN


@pytest.mark.locale("en")
def test_refused_completion_keeps_the_typed_conclusion(client, execution):
    assessment, _, owner, _ = execution
    finding = ComplianceFinding.objects.create(
        program=assessment.campaign.program,
        assessment=assessment,
        title="Failure",
        description="Observation",
        owner=owner,
    )
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Fix",
        description="Details",
        owner=owner,
        due_date=timezone.localdate(),
    )
    client.force_login(owner)
    url = reverse("compliance:finding-action-move", args=[action.pk, "COMPLETED"])
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk])).content.decode()
    assert "Evidence is required to complete the action." in page
    assert "attach the file again" not in page
    response = client.post(url, {"completion_notes": "Vault deployed"})
    assert response.status_code == 200
    html = response.content.decode()
    assert "Attach at least one piece of evidence" in html
    assert ">Vault deployed</textarea>" in html
    assert "Evidence is required to complete the action; attach the file again." in html
    action.refresh_from_db()
    assert action.status == FindingActionStatus.OPEN


@pytest.mark.parametrize("upload", [False, True])
def test_disabled_evidence_blocks_inline_action_upload(client, execution, tmp_path, settings, upload):
    settings.MEDIA_ROOT = tmp_path
    assessment, _, owner, _ = execution
    finding = ComplianceFinding.objects.create(
        program=assessment.campaign.program,
        assessment=assessment,
        title="Failure",
        description="Observation",
        owner=owner,
    )
    action = create_finding_action(
        finding=finding,
        actor=owner,
        title="Fix",
        description="Details",
        owner=owner,
        due_date=timezone.localdate(),
    )
    ModuleConfiguration.objects.create(disabled_keys=["compliance-evidence"])
    client.force_login(owner)
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.status_code == 200
    assert "Add Evidence" not in without_analysis_html(page.content.decode())
    data = {"completion_notes": "Done", "title": "Proof"}
    if upload:
        data["file"] = SimpleUploadedFile("sample.txt", b"Verified")
    else:
        data["url"] = "https://example.org/sample"
    url = reverse("compliance:finding-action-move", args=[action.pk, "COMPLETED"])
    assert client.post(url, data).status_code == 403
    action.refresh_from_db()
    assert action.status == FindingActionStatus.OPEN
    assert not action.evidence.exists()
    assert not list(tmp_path.rglob("*.*"))
    start_url = reverse("compliance:finding-action-move", args=[action.pk, "IN_PROGRESS"])
    assert client.post(start_url).status_code == 302
    action.refresh_from_db()
    assert action.status == FindingActionStatus.IN_PROGRESS


def test_reassessment_prefills_current_control_and_creates_fresh_tests(client, execution, unit, user_factory):
    assessment, _, owner, reviewer = execution
    submit_deficiency(client, execution, unit)
    approve_assessment(assessment, reviewer)
    finding = assessment.findings.get()
    url = reverse("compliance:finding-reassess", args=[finding.pk])
    client.force_login(owner)
    count = assessment.campaign.program.campaigns.count()
    page = client.get(url)
    assert page.status_code == 200
    assert page.context["form"].control_picker["selected_items"][0]["id"] == str(
        assessment.program_control_id
    )
    assert page.context["form"]["reviewer"].value() == reviewer.pk
    assert assessment.campaign.program.campaigns.count() == count
    response = client.post(
        url,
        {
            "name": "Correction verification",
            "starts_on": timezone.localdate(),
            "due_date": timezone.localdate() + timedelta(days=5),
            "reviewer": reviewer.pk,
            "controls": [assessment.program_control_id],
        },
    )
    assert response.status_code == 302
    new = assessment.campaign.program.campaigns.exclude(pk=assessment.campaign_id).get().assessments.get()
    assert new.test_runs.get().result == ""
    assert not new.evidence.exists()
    assert new.result == ""
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    client.force_login(user_factory(role=Role.VIEWER))
    assert client.get(url).status_code in {403, 404}


def test_exports_both_formats_in_campaign_context_and_polls_until_ready(client, execution):
    assessment, _, owner, _ = execution
    program = assessment.campaign.program
    client.force_login(owner)
    url = reverse("compliance:report-request", args=[program.pk]) + f"?campaign={assessment.campaign_id}"
    page = client.get(url)
    assert page.context["form"]["campaign"].value() == assessment.campaign_id
    assert "AssessmentCampaign object" not in without_analysis_html(page.content.decode())
    response = client.post(url, {"campaign": assessment.campaign_id, "format": "BOTH"})
    assert response.status_code == 302
    reports = ComplianceReport.objects.filter(program=program)
    assert set(reports.values_list("format", flat=True)) == {"PDF", "CSV"}
    assert all(
        BackgroundJob.objects.filter(
            job_type="compliance.report.generate", payload__report_id=str(report.pk)
        ).exists()
        for report in reports
    )
    list_url = reverse("compliance:report-list") + "?q=Assess"
    page = client.get(list_url)
    assert b'hx-trigger="every 3s"' in page.content
    reports.update(status=ReportStatus.FAILED, error="Test failure")
    page = client.get(list_url, HTTP_HX_REQUEST="true")
    assert b'hx-trigger="every 3s"' not in page.content
    assert "Test failure" in without_analysis_html(page.content.decode())


def test_exports_reject_wrong_program_and_missing_baseline(client, execution):
    assessment, _, owner, _ = execution
    other = ComplianceProgram.objects.create(code="OTHER", name="Other program")
    client.force_login(owner)
    url = reverse("compliance:report-request", args=[other.pk])
    response = client.post(url, {"campaign": assessment.campaign_id, "format": "BOTH"})
    assert response.status_code == 200 and response.context["form"].errors
    response = client.post(url, {"format": "BOTH"})
    assert response.status_code == 200 and response.context["form"].errors
    assert not ComplianceReport.objects.exists()
    assert client.get(url + f"?campaign={assessment.campaign_id}").status_code == 404
    assert client.get(url + "?campaign=invalid").status_code == 404


def test_audit_followups_distinguish_review_send_and_close(client, user_factory):
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUDIT", name="Audit")
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD-1",
        title="Audit",
        audit_firm="Firm",
        scope="TIC",
        starts_on=timezone.localdate(),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=reviewer,
        reference="DIL-1",
        title="Request",
        request_text="Present documents",
        owner=owner,
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate(),
    )
    response = submit_diligence_response(diligence, owner, response_text="Documents gathered")
    client.force_login(reviewer)
    url = reverse("compliance:external-audit-engagement-detail", args=[engagement.pk])
    page = client.get(url)
    assert "Review the answer" in without_analysis_html(page.content.decode())
    review_diligence_response(response, reviewer, approve=True)
    page = client.get(url)
    assert "Register the external submission of the approved response" in without_analysis_html(
        page.content.decode()
    )
    assert page.context["closure_issues"]
    detail = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert detail.context["next_action"]["step"] == 4
    send_diligence_response(response, reviewer, delivery_reference="PROTO-001")
    page = client.get(url)
    assert "Confirm receipt and close the audit request" in without_analysis_html(page.content.decode())
    assert page.context["closure_issues"]


def test_review_does_not_discard_an_unconfirmed_correction(client, execution, unit):
    assessment, _, _, reviewer = execution
    submit_deficiency(client, execution, unit)
    client.force_login(reviewer)
    response = client.post(
        reverse("compliance:assessment-review", args=[assessment.pk, "approve"]),
        {"action_title": "Filled correction"},
    )
    assert response.status_code == 200
    assert "create_action" not in response.context["review_form"].errors
    assert "action_description" in response.context["review_form"].errors
    assert response.context["review_form"]["action_title"].value() == "Filled correction"
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert not assessment.findings.exists()


def test_execution_page_offers_evidence_download_only_to_who_can_export(
    client, execution, tmp_path, settings
):
    from django.core.files.base import ContentFile

    from compliance.models import EvidenceArtifact, EvidenceKind

    settings.MEDIA_ROOT = tmp_path
    assessment, _run, owner, _ = execution
    evidence = EvidenceArtifact.objects.create(
        program=assessment.campaign.program,
        assessment=assessment,
        kind=EvidenceKind.FILE,
        title="Sample",
        file=ContentFile(b"10/10 verified", name="sample.txt"),
        original_name="sample.txt",
        uploaded_by=owner,
    )
    url = reverse("compliance:assessment-execute", args=[assessment.pk])
    download = reverse("compliance:evidence-download", args=[evidence.pk])
    client.force_login(owner)
    assert download in client.get(url).text
    AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER).capabilities.remove(
        Capability.objects.get(pk="compliance.export")
    )
    assert download not in client.get(url).text
