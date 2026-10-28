from __future__ import annotations

import csv
import io
import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    DiligenceArtifactDirection,
    DiligenceResponseStatus,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditReport,
    ReportFormat,
    RiskDisposition,
)
from compliance.services import reports as report_service
from compliance.services.diligences import (
    close_diligence,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import create_action_evidence, create_evidence
from compliance.services.findings import create_external_audit_report, create_finding_action
from compliance.services.programs import activate_baseline
from compliance.services.reports import generate_report
from compliance.services.workflow import (
    approve_assessment,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.models import AccessRole, AuditEvent, Capability, Notification, Role
from governance.models import GovernanceRisk, ReferenceValue, ReferenceValueKind, RiskResponse
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.client import institutional_url, without_analysis, without_analysis_html
from tests.support.compliance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import complete_control_test as complete_control_test
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.frontend import Elements
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = _fixture_catalog_factory


@pytest.mark.django_db
def test_second_line_registers_external_report_and_finding_through_web(tmp_path, client, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="WEB-EXT", name="External findings via web")
    client.force_login(second_line)
    response = client.post(
        reverse("compliance:external-audit-engagement-create", args=[program.pk]),
        {
            "reference": "AUD-WEB-01",
            "title": "Audit through the interface",
            "audit_firm": "Contracted Audit Ltd.",
            "scope": "Contracted scope.",
            "starts_on": timezone.localdate().isoformat(),
            "notes": "Contracted audit.",
        },
    )
    engagement = ExternalAuditEngagement.objects.get(reference="AUD-WEB-01")
    assert response.status_code == 302
    assert without_analysis(response.url) == reverse(
        "compliance:external-audit-engagement-detail", args=[engagement.pk]
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        response = client.post(
            reverse("compliance:external-report-create", args=[engagement.pk]),
            {
                "reference": "RAI-WEB-01",
                "title": "Report through the interface",
                "issued_on": timezone.localdate().isoformat(),
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "file": SimpleUploadedFile(
                    "web-report.pdf",
                    _passive_pdf_bytes(),
                    content_type="application/pdf",
                ),
                "notes": "Received by official letter.",
            },
        )
        report = ExternalAuditReport.objects.get(reference="RAI-WEB-01")
        assert response.status_code == 302
        assert without_analysis(response.url) == reverse(
            "compliance:external-report-detail", args=[report.pk]
        )

        response = client.post(
            reverse("compliance:external-finding-create", args=[report.pk]),
            {
                "reference": "ACH-WEB-01",
                "title": "Finding registered through the interface",
                "description": "Original description.",
                "recommendation": "Arrange a correction.",
                "severity": "HIGH",
                "owner": str(owner.pk),
                "response_due_date": report.response_due_date.isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        finding = ComplianceFinding.objects.get(reference="ACH-WEB-01")
        assert response.status_code == 302
        detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
        assert detail.status_code == 200
        assert (
            "The response goes through preparation, review and a recorded delivery"
            in without_analysis_html(detail.content.decode())
        )
        # Every column of the report's findings table has a value (no Status the finding lacks).
        page = client.get(reverse("compliance:external-report-detail", args=[report.pk])).content.decode()
        row = re.search(r"<tr>\s*<td>.*?ACH-WEB-01.*?</tr>", page, re.S).group(0)
        assert all(cell.strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S))


@pytest.mark.django_db
def test_external_audit_reports_api_is_for_second_line_not_audit_unit(tmp_path, client, user_factory, unit):
    audit_user = user_factory(role=Role.AUDITOR)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    action_role = AccessRole.objects.create(code="ACTION_OWNER", name="Action owner")
    action_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.findings.read",
                "compliance.findings.create",
            }
        )
    )
    action_owner = user_factory(role=action_role)
    program = ComplianceProgram.objects.create(code="API-EXT", name="External findings via API")

    client.force_login(audit_user)
    management_response = client.get(institutional_url(reverse("management:grc-overview")))
    assert management_response.status_code == 200
    # Independent auditors hold the assurance-read capability: read-only access.
    assert "compliance_dashboard" in management_response.context
    assert client.get(institutional_url(reverse("management:grc-overview"))).status_code == 200
    assert client.get("/api/v1/management/compliance/audit-reports/").status_code == 200
    engagement_attempt = client.post(
        "/api/v1/management/compliance/external-audits/",
        {
            "program": str(program.pk),
            "reference": "AUD-API-AUDITOR",
            "title": "Improper attempt",
            "audit_firm": "Contracted Audit Ltd.",
            "scope": "Contracted scope.",
            "starts_on": timezone.localdate().isoformat(),
        },
    )
    assert engagement_attempt.status_code == 403

    client.force_login(second_line)
    with override_settings(MEDIA_ROOT=tmp_path):
        engagement_response = client.post(
            "/api/v1/management/compliance/external-audits/",
            {
                "program": str(program.pk),
                "reference": "AUD-API-01",
                "title": "Audit via API",
                "audit_firm": "Contracted Audit Ltd.",
                "scope": "Contracted scope.",
                "starts_on": timezone.localdate().isoformat(),
            },
        )
        assert engagement_response.status_code == 201
        engagement_id = engagement_response.json()["id"]
        diligence_response = client.post(
            "/api/v1/management/compliance/diligences/",
            {
                "engagement": engagement_id,
                "reference": "DIL-API-01",
                "title": "Preliminary evidence",
                "request_text": "Present documents before the report is issued.",
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
                "owner": str(owner.pk),
            },
        )
        assert diligence_response.status_code == 201
        assert diligence_response.json()["engagement"] == engagement_id
        response = client.post(
            "/api/v1/management/compliance/audit-reports/",
            {
                "engagement": engagement_id,
                "reference": "RAI-API-01",
                "title": "Report via API",
                "issued_on": timezone.localdate().isoformat(),
                "received_on": timezone.localdate().isoformat(),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "file": SimpleUploadedFile(
                    "api-report.pdf",
                    _passive_pdf_bytes(),
                    content_type="application/pdf",
                ),
            },
        )
        assert response.status_code == 201
        report_id = response.json()["id"]
        response = client.post(
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
            {
                "reference": "ACH-AUDIT-01",
                "title": "Finding improperly assigned to AUDIT",
                "description": "The third line must not receive actions on the platform.",
                "severity": "HIGH",
                "owner": str(audit_user.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert response.status_code == 400
        response = client.post(
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
            {
                "reference": "ACH-API-01",
                "title": "Finding via API",
                "description": "Original description.",
                "recommendation": "Execute the action.",
                "severity": "HIGH",
                "owner": str(owner.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert response.status_code == 201
        assert response.json()["external_report"] == report_id
        visible_finding = ComplianceFinding.objects.get(pk=response.json()["id"])
        create_finding_action(
            finding=visible_finding,
            actor=owner,
            title="Assigned action",
            description="Action visible to the designated owner.",
            owner=action_owner,
            due_date=visible_finding.remediation_due_date,
        )
        sibling_response = client.post(
            f"/api/v1/management/compliance/audit-reports/{report_id}/findings/",
            {
                "reference": "ACH-CONFIDENTIAL",
                "title": "Finding reserved for another team",
                "description": "This finding is outside the scope of the action owner.",
                "severity": "MEDIUM",
                "owner": str(owner.pk),
                "response_due_date": (timezone.localdate() + timedelta(days=10)).isoformat(),
                "remediation_due_date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            },
        )
        assert sibling_response.status_code == 201

        risk_category = ReferenceValue.objects.create(
            kind=ReferenceValueKind.RISK_CATEGORY,
            code="API-COMPLIANCE",
            label="API compliance",
        )
        risk = GovernanceRisk.objects.create(
            code="R-API-COMPLIANCE",
            title="Risk linked via API",
            description="Risk used to validate triage consistency.",
            category=risk_category,
            unit=unit,
            owner=owner,
            probability=2,
            impact=2,
            residual_probability=1,
            residual_impact=1,
            response=RiskResponse.MITIGATE,
            treatment_plan="Follow up on the finding.",
            next_review=timezone.localdate() + timedelta(days=30),
        )
        inconsistent_risk_response = client.patch(
            f"/api/v1/management/compliance/findings/{visible_finding.pk}/",
            {
                "risk_disposition": RiskDisposition.NOT_APPLICABLE,
                "risk_justification": "Justification incompatible with the link.",
                "risks": [str(risk.pk)],
            },
            content_type="application/json",
        )
        assert inconsistent_risk_response.status_code == 400
        assert "risk_disposition" in inconsistent_risk_response.json()["error"]["detail"]

        client.force_login(action_owner)
        scoped_children = client.get(f"/api/v1/management/compliance/audit-reports/{report_id}/findings/")
        assert scoped_children.status_code == 200
        assert {item["id"] for item in scoped_children.json()} == {
            str(visible_finding.pk),
            sibling_response.json()["id"],
        }
        report_detail = client.get(
            institutional_url(reverse("compliance:external-report-detail", args=[report_id]))
        )
        assert report_detail.status_code == 200
        assert "Finding via API" in without_analysis_html(report_detail.content.decode())
        assert "Finding reserved for another team" in without_analysis_html(report_detail.content.decode())
        assert (
            client.get(
                institutional_url(reverse("compliance:external-report-download", args=[report_id]))
            ).status_code
            == 403
        )
        assert (
            client.get(f"/api/v1/management/compliance/audit-reports/{report_id}/download/").status_code
            == 403
        )
        engagement_detail = client.get(
            institutional_url(reverse("compliance:external-audit-engagement-detail", args=[engagement_id]))
        )
        assert engagement_detail.status_code == 200
        assert "Preliminary evidence" in without_analysis_html(engagement_detail.content.decode())
        report_list = client.get(institutional_url(reverse("compliance:external-report-list")))
        assert report_list.status_code == 200
        listed_report = list(report_list.context["reports"])[0]
        assert listed_report.findings.count() == 2
        engagement_list = client.get(institutional_url(reverse("compliance:external-audit-engagement-list")))
        assert engagement_list.status_code == 200
        listed_engagement = list(engagement_list.context["engagements"])[0]
        assert listed_engagement.diligences.count() == 1
        assert listed_engagement.reports.count() == 1

        client.force_login(second_line)
        response = client.post(f"/api/v1/management/compliance/external-audits/{engagement_id}/close/")
        assert response.status_code == 400


@pytest.mark.django_db
def test_pre_report_diligence_is_linked_reviewed_sent_and_closed(tmp_path, client, user_factory):
    coordinator = user_factory(role=Role.COMPLIANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    governance_coordinator = user_factory(role=Role.GOVERNANCE_MANAGER)
    audit_user = user_factory(role=Role.AUDITOR)
    program = ComplianceProgram.objects.create(code="DIL-EXT", name="External requests")
    engagement = create_external_audit_engagement(
        program=program,
        actor=coordinator,
        reference="AUD-DIL-2026",
        title="Independent audit 2026",
        audit_firm="Contracted Audit Ltd.",
        scope="IT governance controls.",
        starts_on=timezone.localdate() - timedelta(days=2),
        expected_report_on=timezone.localdate() + timedelta(days=30),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=coordinator,
        reference="DIL-001",
        title="Evidence request",
        request_text="Present minutes and supporting documents.",
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate() + timedelta(days=5),
        owner=owner,
    )
    assert diligence.engagement == engagement
    assert Notification.objects.filter(
        recipient=owner,
        dedup_key__startswith="external-audit-diligence-assigned:",
    ).exists()
    overdue_diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=coordinator,
        reference="DIL-OVERDUE",
        title="Overdue request",
        request_text="Present an additional document.",
        received_on=timezone.localdate() - timedelta(days=2),
        response_due_date=timezone.localdate() - timedelta(days=1),
        owner=owner,
    )
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=owner,
        dedup_key__startswith=f"external-audit-diligence-due:{overdue_diligence.pk}:",
    ).exists()
    assert Notification.objects.filter(
        recipient=reviewer,
        dedup_key__startswith=(f"external-audit-diligence-escalation:{overdue_diligence.pk}:"),
    ).exists()
    assert any(
        item["url"]
        == reverse(
            "compliance:external-audit-diligence-detail",
            args=[overdue_diligence.pk],
        )
        for item in collect_open_responsibilities(owner)["tasks"]
    )

    create_diligence_artifact(
        diligence=diligence,
        actor=coordinator,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Audit official letter",
        url="https://example.org/request-letter",
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=owner,
        direction=DiligenceArtifactDirection.RESPONSE,
        title="Requested minutes",
        url="https://example.org/minutes",
    )
    diligence.refresh_from_db()
    assert diligence.status == ExternalAuditDiligenceStatus.IN_PROGRESS
    with pytest.raises(ValidationError, match="2nd line"):
        create_diligence_artifact(
            diligence=diligence,
            actor=owner,
            direction=DiligenceArtifactDirection.DELIVERY,
            title="Improper protocol",
            url="https://example.org/protocol",
        )

    extension = request_diligence_extension(
        diligence,
        owner,
        requested_due_date=diligence.response_due_date + timedelta(days=3),
        justification="Need to consolidate documents from two areas.",
    )
    with pytest.raises(ValidationError, match="second line"):
        decide_diligence_extension(extension, owner, approve=True)
    decide_diligence_extension(
        extension,
        reviewer,
        approve=True,
        notes="Deadline compatible with the external request.",
    )
    diligence.refresh_from_db()
    assert diligence.response_due_date == extension.requested_due_date

    with pytest.raises(ValidationError, match="person responsible or the second line"):
        submit_diligence_response(
            diligence,
            governance_coordinator,
            response_text="Response prepared by a coordinator without responsibility.",
        )
    client.force_login(governance_coordinator)
    detail = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert detail.status_code == 200
    assert reverse(
        "compliance:external-audit-diligence-response-submit", args=[diligence.pk]
    ) not in without_analysis_html(detail.content.decode())

    response = submit_diligence_response(
        diligence,
        owner,
        response_text="We are forwarding the requested minutes and evidence.",
    )
    assert response.status == DiligenceResponseStatus.SUBMITTED
    client.force_login(coordinator)
    page = without_analysis_html(
        client.get(
            reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
        ).content.decode()
    )
    approve = reverse("compliance:external-audit-diligence-response-review", args=[response.pk, "approve"])
    # The remarks typed before approving are posted with the approval, not left in another form.
    review_form = page[page.rindex("<form", 0, page.index(f'formaction="{approve}"')) :]
    assert 'name="notes"' in review_form[: review_form.index("</form>")]
    with pytest.raises(ValidationError, match="second line"):
        review_diligence_response(response, owner, approve=True)
    review_diligence_response(response, coordinator, approve=True)
    pending_extension = request_diligence_extension(
        diligence,
        owner,
        requested_due_date=diligence.response_due_date + timedelta(days=2),
        justification="Request created during the response review.",
    )
    with pytest.raises(ValidationError, match="pending extension"):
        send_diligence_response(
            response,
            coordinator,
            delivery_reference="PROTOCOL-DIL-BLOCKED",
        )
    decide_diligence_extension(
        pending_extension,
        reviewer,
        approve=False,
        notes="The response is already ready to send.",
    )
    client.force_login(coordinator)
    send_result = client.post(
        reverse("compliance:external-audit-diligence-response-send", args=[response.pk]),
        {"delivery_reference": "PROTOCOL-DIL-001"},
    )
    assert send_result.status_code == 302
    response.refresh_from_db()
    assert response.status == DiligenceResponseStatus.SENT
    create_diligence_artifact(
        diligence=diligence,
        actor=coordinator,
        direction=DiligenceArtifactDirection.DELIVERY,
        title="Delivery receipt",
        url="https://example.org/protocol-dil-001",
    )
    close_diligence(
        diligence,
        reviewer,
        notes="Receipt confirmed by the audit firm.",
    )
    diligence.refresh_from_db()
    assert diligence.status == ExternalAuditDiligenceStatus.CLOSED

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=coordinator,
            reference="RAI-DIL-2026",
            title="Report resulting from the audit",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "request-report.pdf",
                _passive_pdf_bytes(),
                content_type="application/pdf",
            ),
        )
    assert report.engagement == engagement
    assert ExternalAuditEngagement.objects.get(pk=engagement.pk).reports.get() == report

    client.force_login(owner)
    detail = client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]))
    assert detail.status_code == 200
    assert "PROTOCOL-DIL-001" in without_analysis_html(detail.content.decode())
    client.force_login(audit_user)
    # Assurance-read grants visibility of the diligence, never write access.
    assert (
        client.get(reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])).status_code
        == 200
    )
    assert (
        client.post(
            reverse("compliance:external-audit-diligence-response-submit", args=[diligence.pk])
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_csv_report_uses_snapshot_and_evidence_manifest(tmp_path, catalog_factory, user_factory, monkeypatch):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Report",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Control not yet implemented"
    assessment.save()
    evidence = create_evidence(
        actor=executor,
        program=program,
        assessment=assessment,
        title="External record",
        url="https://example.com/evidence",
    )
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = assessment.findings.get()
    action = create_finding_action(
        finding=finding,
        actor=executor,
        title="Fix the control",
        description="Execute the correction recorded in the finding.",
        owner=executor,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    action_evidence = create_action_evidence(
        actor=executor,
        action=action,
        title="Action proof",
        url="https://example.com/action-evidence",
    )
    report = ComplianceReport.objects.create(
        program=program,
        campaign=campaign,
        format=ReportFormat.CSV,
        requested_by=executor,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        generate_report(report)
        report.refresh_from_db()
        baseline.refresh_from_db()
        assert report.status == "READY"
        assert report.snapshot["baseline"]["snapshot_hash"] == baseline.snapshot_hash
        assert len(report.sha256) == 64
        csv_content = report.file.read().decode("utf-8-sig")
        assert "FINDINGS" in csv_content
        assert assessment.findings.get().title in csv_content
        assert "MANIFESTMENT OF EVIDENCE" in csv_content
        assert evidence.sha256 in csv_content
        assert action_evidence.sha256 in csv_content
        rows = list(csv.reader(io.StringIO(csv_content), delimiter=";"))
        assert rows[0] == [
            "Program",
            "SCF version",
            "Baseline",
            "Campaign",
            "Control",
            "Title",
            "Classification",
            "Implementation",
            "Result",
            "Current maturity",
            "Target maturity",
            "Executor",
            "Approver",
            "Approved at",
            "Reason",
        ]
        assert rows[1][0] == program.name
        assert rows[1][4] == control.code
        assert rows[1][8] == assessment.get_result_display()
        assert rows[1][14] == assessment.justification
        assessment.refresh_from_db()
        assert rows[1][13] == timezone.localtime(assessment.approved_at).strftime("%Y-%m-%d %H:%M")
        assert {item["sha256"] for item in report.snapshot["evidence_manifest"]} == {
            evidence.sha256,
            action_evidence.sha256,
        }
        report.filename = "changed.csv"
        with pytest.raises(ValidationError, match="immutable"):
            report.save()

        pdf = ComplianceReport.objects.create(
            program=program,
            campaign=campaign,
            format=ReportFormat.PDF,
            requested_by=executor,
        )
        rendered = {}

        class CapturingHTML:
            def __init__(self, *, string):
                rendered["html"] = string

            def write_pdf(self, **options):
                return b"%PDF-test"

        monkeypatch.setattr(report_service, "HTML", CapturingHTML)
        pdf = generate_report(pdf)
        assert pdf.file.read().startswith(b"%PDF")
        assert "<td>Control assessment</td>" in rendered["html"]

        failed = ComplianceReport.objects.create(
            program=program,
            campaign=campaign,
            format=ReportFormat.CSV,
            requested_by=executor,
        )
        monkeypatch.setattr(
            report_service,
            "_csv_content",
            lambda snapshot: (_ for _ in ()).throw(RuntimeError("controlled failure")),
        )
        with pytest.raises(RuntimeError, match="controlled failure"):
            generate_report(failed)
        failed.refresh_from_db()
        assert failed.status == "FAILED"
        assert failed.error == "controlled failure"


@pytest.mark.django_db
def test_report_names_people_and_labels_the_execution_and_risk_columns_alike(
    tmp_path, catalog_factory, user_factory, unit, monkeypatch
):
    from tests.support.risk_governance import create_risk

    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    executor.first_name, executor.last_name = "Ana", "Souza"
    executor.save()
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    second_line.first_name, second_line.last_name = "Carla", "Lima"
    second_line.save()
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Report",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    complete_control_test(assessment, executor)
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Control not yet implemented"
    assessment.save()
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    finding = assessment.findings.get()
    finding.owner = executor
    finding.save()
    ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    finding.risks.add(create_risk(unit, executor, code="ACE-RISK-02"))

    def build(format):
        report = ComplianceReport.objects.create(
            program=program, campaign=campaign, format=format, requested_by=executor
        )
        with override_settings(MEDIA_ROOT=tmp_path):
            return generate_report(report).file.read()

    rows = list(csv.reader(io.StringIO(build(ReportFormat.CSV).decode("utf-8-sig")), delimiter=";"))
    result = rows[1]
    assert (result[11], result[12]) == ("Ana Souza", "Carla Lima")
    # The same words as the PDF for who executed the control.
    assert result[7] == "Local control"
    finding_row = rows[rows.index(next(row for row in rows if row[:1] == ["Origin"])) + 1]
    assert finding_row[7] == "Ana Souza" and finding_row[6] == "Linked risk: ACE-RISK-02"

    rendered = {}

    class CapturingHTML:
        def __init__(self, *, string):
            rendered["html"] = string

        def write_pdf(self, **options):
            return b"%PDF-test"

    monkeypatch.setattr(report_service, "HTML", CapturingHTML)
    build(ReportFormat.PDF)
    assert "<td>Local control</td>" in " ".join(rendered["html"].split()).replace("<td> ", "<td>").replace(
        " </td>", "</td>"
    )
    assert "Carla Lima" in rendered["html"] and "Linked risk: ACE-RISK-02" in rendered["html"]


@pytest.mark.django_db
def test_report_exports_preserve_program_scope(client, user_factory, unit, other_unit):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    local = ComplianceProgram.objects.create(code="LOCAL-EXPORT", name="Local", unit=unit)
    other = ComplianceProgram.objects.create(code="OTHER-EXPORT", name="Other unit", unit=other_unit)
    local_report = ComplianceReport.objects.create(
        program=local, format=ReportFormat.CSV, requested_by=manager
    )
    other_report = ComplianceReport.objects.create(
        program=other, format=ReportFormat.CSV, requested_by=manager
    )
    client.force_login(manager)

    listing = client.get(reverse("compliance:report-list"))
    assert listing.status_code == 200
    assert list(listing.context["reports"]) == [local_report]
    assert client.get(reverse("compliance:report-request", args=[other.pk])).status_code == 403
    assert client.get(reverse("compliance:report-download", args=[other_report.pk])).status_code == 403


@pytest.mark.django_db
def test_report_download_links_identify_the_report(client, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ACCESSIBLE-REPORT", name="Accessible reports")
    reports = [
        ComplianceReport.objects.create(program=program, format=fmt, requested_by=manager, status="READY")
        for fmt in (ReportFormat.CSV, ReportFormat.PDF, ReportFormat.CSV)
    ]
    client.force_login(manager)
    elements = Elements(client.get(reverse("compliance:report-list")).content.decode()).elements
    names = set()
    for report in reports:
        url = reverse("compliance:report-download", args=[report.pk])
        links = [attrs for tag, attrs in elements if tag == "a" and url in attrs.get("href", "")]
        assert len(links) == 1
        assert "ACCESSIBLE-REPORT" in links[0]["aria-label"]
        assert report.format in links[0]["aria-label"]
        names.add(links[0]["aria-label"])
    assert len(names) == len(reports)


@pytest.mark.django_db
def test_report_download_is_audited_for_web_and_api(tmp_path, client, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DOWN", name="Audited downloads")
    report = ComplianceReport(
        program=program,
        format=ReportFormat.CSV,
        requested_by=manager,
        status="READY",
        filename="report-down.csv",
        sha256="a" * 64,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report.file.save("report-down.csv", ContentFile(b"program;baseline"), save=True)

        client.force_login(manager)
        web_response = client.get(reverse("compliance:report-download", args=[report.pk]))
        assert web_response.status_code == 200
        api_response = client.get(f"/api/v1/management/compliance/reports/{report.pk}/download/")
        assert api_response.status_code == 200

    assert set(
        AuditEvent.objects.filter(action="DOWNLOAD", object_id=str(report.pk)).values_list(
            "source", flat=True
        )
    ) == {"WEB", "API"}


@pytest.mark.django_db
def test_report_api_shows_the_export_content_only_to_users_who_may_export(client, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="SNAP", name="Report snapshots")
    report = ComplianceReport.objects.create(
        program=program,
        format=ReportFormat.CSV,
        requested_by=manager,
        status="READY",
        snapshot={"results": [{"justification": "Confidential deficiency"}]},
        filename="report-snap.csv",
        sha256="a" * 64,
    )
    base = "/api/v1/management/compliance/reports/"
    export_fields = {"snapshot", "filename", "sha256"}
    client.force_login(user_factory(role=Role.VIEWER))
    detail = client.get(f"{base}{report.pk}/").json()
    [listed] = client.get(base).json()["results"]
    assert detail["id"] == listed["id"] == str(report.pk)
    assert not export_fields & (detail.keys() | listed.keys())
    client.force_login(manager)
    assert client.get(f"{base}{report.pk}/").json()["snapshot"] == report.snapshot


@pytest.mark.django_db
def test_auditor_downloads_exports_and_readers_get_no_dead_download_link(tmp_path, client, user_factory):
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUDIT-EXPORT", name="Audited exports")
    report = ComplianceReport(
        program=program,
        format=ReportFormat.CSV,
        requested_by=manager,
        status="READY",
        filename="report-audit.csv",
        sha256="a" * 64,
    )
    with override_settings(MEDIA_ROOT=tmp_path):
        report.file.save("report-audit.csv", ContentFile(b"program;baseline"), save=True)
        download = reverse("compliance:report-download", args=[report.pk])
        # The auditor reads compliance like a reader and keeps the assurance export of the audit role.
        client.force_login(user_factory(role=Role.AUDITOR))
        assert download in client.get(reverse("compliance:report-list")).content.decode()
        assert client.get(download).status_code == 200
        client.force_login(user_factory(role=Role.VIEWER))
        listing = client.get(reverse("compliance:report-list"))
        assert list(listing.context["reports"]) == [report]
        assert download not in listing.content.decode()


@pytest.mark.django_db
def test_external_report_form_asks_to_attach_the_file_again_after_errors(client, user_factory):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXT-FILE", name="External report file")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-FILE",
        title="Audit",
        audit_firm="Firm",
        scope="Scope",
        starts_on=timezone.localdate(),
    )
    client.force_login(second_line)

    response = client.post(
        reverse("compliance:external-report-create", args=[engagement.pk]),
        {"file": SimpleUploadedFile("report.pdf", _passive_pdf_bytes(), content_type="application/pdf")},
    )

    assert response.status_code == 200
    assert "Attach the file again" in response.content.decode()
