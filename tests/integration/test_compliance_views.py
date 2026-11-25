from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    ReportFormat,
)
from compliance.services.diligences import create_external_audit_engagement
from compliance.services.findings import create_external_audit_report, create_external_finding
from compliance.services.programs import activate_baseline, archive_program, create_next_baseline
from compliance.services.workflow import cancel_campaign, start_campaign
from core.models import AccessRole, Capability, Role
from tests.support.client import compact_html, institutional_url, without_analysis, without_analysis_html
from tests.support.compliance import _passive_pdf_bytes as _passive_pdf_bytes
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = _fixture_catalog_factory


@pytest.mark.django_db
def test_compliance_lists_expose_creation_at_the_required_context(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    ready_program = ComplianceProgram.objects.create(code="READY", name="Prepared program")
    baseline, _ = configured_baseline(ready_program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    unready_program = ComplianceProgram.objects.create(code="SETUP", name="Program without baseline")
    archived_program = ComplianceProgram.objects.create(code="ARCH", name="Archived program")
    archived_baseline, _ = configured_baseline(archived_program, release, control, manager)
    plan_execution(baseline=archived_baseline)
    activate_baseline(archived_baseline, manager)
    archive_program(archived_program, manager, reason="Program replaced.")
    client.force_login(manager)

    program_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:program-list"))).content.decode()
    )
    assert "create the program, configure and activate a revision" in program_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in program_page
    assert reverse("compliance:baseline-create", args=[unready_program.pk]) in program_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in program_page
    assert reverse("compliance:baseline-create", args=[archived_program.pk]) not in program_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in program_page

    campaign_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:campaign-list"))).content.decode()
    )
    assert "New campaign" in campaign_page
    assert "creates an assessment for each selected control" in campaign_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in campaign_page
    assert reverse("compliance:campaign-create", args=[unready_program.pk]) not in campaign_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in campaign_page

    campaign_form_page = without_analysis_html(
        client.get(
            institutional_url(reverse("compliance:campaign-create", args=[ready_program.pk]))
        ).content.decode()
    )
    assert 'data-multiple="true"' in campaign_form_page

    assessment_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:assessment-list"))).content.decode()
    )
    assert "Assessments are not created one by one" in assessment_page
    assert reverse("compliance:campaign-create", args=[ready_program.pk]) in assessment_page
    assert reverse("compliance:campaign-create", args=[archived_program.pk]) not in assessment_page

    prepare_procedures(ready_program)
    campaign = start_campaign(
        program=ready_program,
        name="Navigable campaign",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    evidence_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:evidence-list"))).content.decode()
    )
    assert "Add evidence" in evidence_page
    assert "This is the evidence inventory" in evidence_page
    assert reverse("compliance:assessment-detail", args=[assessment.pk]) in evidence_page

    exports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:report-list"))).content.decode()
    )
    assert "New export" in exports_page
    assert reverse("compliance:report-request", args=[ready_program.pk]) in exports_page
    assert reverse("compliance:report-request", args=[unready_program.pk]) not in exports_page

    request_url = reverse("compliance:report-request", args=[ready_program.pk])
    report_form = client.get(institutional_url(request_url))
    assert report_form.status_code == 200
    assert report_form.context["cancel_url"] == reverse("compliance:report-list")
    assert report_form.context["management_navigation"]["item"] == "compliance-reports"
    assert report_form.context["management_navigation"]["area"] == "compliance"
    submitted = client.post(request_url, {"format": ReportFormat.CSV, "campaign": campaign.pk})
    assert submitted.status_code == 302
    assert without_analysis(submitted.url) == reverse("compliance:report-list")
    assert ComplianceReport.objects.filter(
        program=ready_program, campaign=campaign, requested_by=manager
    ).exists()


@pytest.mark.django_db
def test_program_form_cancel_returns_creation_to_list_and_edit_to_detail(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(
        code="CANCEL-CONTEXT",
        name="Program with deterministic return",
    )
    client.force_login(manager)

    creation = client.get(reverse("compliance:program-create"))
    edition = client.get(reverse("compliance:program-edit", args=[program.pk]))

    assert creation.context["cancel_url"] == reverse("compliance:program-list")
    assert edition.context["cancel_url"] == reverse("compliance:program-detail", args=[program.pk])


@pytest.mark.django_db
def test_external_audit_lists_expose_the_next_allowed_creation_step(
    tmp_path,
    client,
    user_factory,
):
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXT-NAV", name="Navigable audit")
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-NAV-01",
        title="Independent audit",
        audit_firm="External Audit Ltd.",
        scope="Institutional controls.",
        starts_on=timezone.localdate(),
    )
    client.force_login(second_line)

    engagements_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-audit-engagement-list"))).content.decode()
    )
    assert "New external audit" in engagements_page
    assert (
        reverse(
            "compliance:external-audit-engagement-create",
            args=[program.pk],
        )
        in engagements_page
    )

    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
    assert "Register report" in reports_page
    assert reverse("compliance:external-report-create", args=[engagement.pk]) in reports_page

    with override_settings(MEDIA_ROOT=tmp_path):
        report = create_external_audit_report(
            engagement=engagement,
            actor=second_line,
            reference="REL-NAV-01",
            title="Independent report",
            issued_on=timezone.localdate(),
            received_on=timezone.localdate(),
            response_due_date=timezone.localdate() + timedelta(days=10),
            upload=SimpleUploadedFile(
                "navigation-report.pdf",
                _passive_pdf_bytes(),
                content_type="application/pdf",
            ),
        )
        external_finding = create_external_finding(
            report=report,
            actor=second_line,
            reference="ACH-NAV-01",
            title="Audit observation",
            description="External finding used to validate the list grouping.",
            owner=second_line,
        )
        report_page = client.get(reverse("compliance:external-report-detail", args=[report.pk]))
        finding_url = reverse("compliance:finding-detail", args=[external_finding.pk])
        assert finding_url in report_page.text
        for route in ("finding-detail", "finding-edit", "finding-action-create", "finding-disposition"):
            finding_page = client.get(reverse("compliance:" + route, args=[external_finding.pk]))
            assert finding_page.status_code == 200
            assert finding_page.context["management_navigation"]["item"] == "compliance-external-reports"
            breadcrumbs = finding_page.text.split('aria-label="Navigation trail"', 1)[1].split("</nav>", 1)[0]
            assert reverse("compliance:external-report-detail", args=[report.pk]) in breadcrumbs
            assert f'href="{reverse("compliance:finding-list")}"' not in without_analysis_html(breadcrumbs)
            assert "Correct and verify" not in finding_page.text
            if route == "finding-detail":
                assert 'id="finding-actions"' in finding_page.text
                assert 'id="finding-verification"' in finding_page.text
        findings_response = client.get(institutional_url(reverse("compliance:finding-list")))
        findings_page = without_analysis_html(findings_response.content.decode())
    assert "Register external finding" in findings_page
    assert findings_page.index("Internal findings") < findings_page.index("External findings")
    assert findings_response.context["internal_findings"].paginator.count == 0
    assert list(findings_response.context["external_findings"]) == [external_finding]
    assert reverse("compliance:external-finding-create", args=[report.pk]) in findings_page

    engagement.status = ExternalAuditEngagementStatus.CLOSED
    engagement.save(update_fields=["status", "updated_at"])
    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
    findings_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:finding-list"))).content.decode()
    )
    assert reverse("compliance:external-report-create", args=[engagement.pk]) not in reports_page
    assert reverse("compliance:external-finding-create", args=[report.pk]) not in findings_page

    engagement.status = ExternalAuditEngagementStatus.REPORT_RECEIVED
    engagement.save(update_fields=["status", "updated_at"])
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)
    engagements_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-audit-engagement-list"))).content.decode()
    )
    reports_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:external-report-list"))).content.decode()
    )
    findings_page = without_analysis_html(
        client.get(institutional_url(reverse("compliance:finding-list"))).content.decode()
    )
    assert "New external audit" not in engagements_page
    assert "Register report" not in reports_page
    assert "Register external finding" not in findings_page


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_finding_list_internal_origin_heading_is_translated(client, user_factory):
    # The internal findings table used to pass a hard-coded Portuguese
    # origin_heading="Controle" regardless of the active UI language.
    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(manager)

    findings_page = without_analysis_html(client.get(reverse("compliance:finding-list")).content.decode())

    assert '<th scope="col">Control</th>' in findings_page
    assert "Controle" not in findings_page


@pytest.mark.django_db
def test_navigation_and_api_are_authenticated_and_menu_precedes_risks(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)
    response = client.get(reverse("management:grc-overview"))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert body.index("<span>Compliance</span>") < body.index("<span>Risks</span>")
    # Both summary tables render, as labelled cards on phones.
    assert 'aria-labelledby="dashboard-rcm-dsr-heading"' in body
    assert 'aria-labelledby="dashboard-coverage-source-heading"' in body
    assert body.count('class="ui-table-scroll operational-table"') >= 2
    api_response = client.get("/api/v1/management/compliance/catalog/")
    assert api_response.status_code == 200


@pytest.mark.django_db
def test_compliance_dashboard_drilldowns_and_unified_followups_use_the_same_records(
    client,
    catalog_factory,
    user_factory,
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    today = timezone.localdate()
    program = ComplianceProgram.objects.create(code="TRACE", name="Traceable program")
    baseline, program_control = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)

    prepare_procedures(program)
    cancelled_campaign = start_campaign(
        program=program,
        name="Cancelled campaign",
        starts_on=today - timedelta(days=10),
        due_date=today + timedelta(days=1),
        actor=owner,
        reviewer=reviewer,
    )
    cancelled_assessment = cancelled_campaign.assessments.get()
    cancelled_campaign.assessments.update(due_date=today - timedelta(days=4))
    cancel_campaign(cancelled_campaign, owner, reason="Replaced by a current campaign.")
    prepare_procedures(program)
    active_campaign = start_campaign(
        program=program,
        name="Current campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=owner,
        reviewer=reviewer,
    )
    assert active_campaign.assessments.count() == 1

    internal_finding = ComplianceFinding.objects.create(
        program=program,
        assessment=cancelled_assessment,
        title="Internal finding",
        description="Failure identified in the assessment.",
        owner=owner,
        remediation_due_date=today - timedelta(days=2),
    )
    FindingAction.objects.create(
        finding=internal_finding,
        title="Internal action",
        description="Fix the control.",
        owner=owner,
        due_date=today - timedelta(days=2),
    )
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="AUD-TRACE",
        title="Traceable audit",
        audit_firm="External Audit",
        scope="Program controls.",
        starts_on=today - timedelta(days=10),
        status=ExternalAuditEngagementStatus.REPORT_RECEIVED,
        registered_by=reviewer,
    )
    report = ExternalAuditReport.objects.create(
        engagement=engagement,
        program=program,
        reference="REL-TRACE",
        title="Traceable report",
        issuer=engagement.audit_firm,
        issued_on=today - timedelta(days=5),
        received_on=today - timedelta(days=4),
        response_due_date=today - timedelta(days=1),
        file="compliance/external-audit-reports/trace.pdf",
        original_name="trace.pdf",
        mime_type="application/pdf",
        size=1,
        sha256="a" * 64,
        registered_by=reviewer,
    )
    external_finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="AE-01",
        title="External finding",
        description="Failure pointed out by the audit.",
        owner=owner,
        response_due_date=today - timedelta(days=1),
        remediation_due_date=today + timedelta(days=5),
    )
    FindingAction.objects.create(
        finding=external_finding,
        title="External action",
        description="Respond to the report.",
        owner=owner,
        due_date=today + timedelta(days=2),
    )
    ExternalAuditDiligence.objects.create(
        engagement=engagement,
        reference="DIL-TRACE",
        title="Traceable request",
        request_text="Present evidence.",
        received_on=today - timedelta(days=5),
        response_due_date=today - timedelta(days=3),
        owner=owner,
    )

    AccessRole.objects.get(pk=Role.GOVERNANCE_MANAGER).capabilities.add(
        Capability.objects.get(pk="management.tasks.read")
    )
    client.force_login(owner)
    dashboard_response = client.get(institutional_url(reverse("management:grc-overview")))
    assert dashboard_response.status_code == 200
    assert dashboard_response.context["compliance_dashboard"]["overdue_count"] == 0
    assert dashboard_response.context["compliance_dashboard"]["pending_findings"] == 2
    assert dashboard_response.context["compliance_dashboard"]["open_diligences"] == 1
    assert dashboard_response.context["compliance_dashboard"]["pending_tracking_count"] == 3
    assert dashboard_response.context["compliance_dashboard"]["late_responses"] == 1
    assert dashboard_response.context["compliance_dashboard"]["late_remediations"] == 1
    assert dashboard_response.context["compliance_dashboard"]["late_diligences"] == 1
    assert "my_followups" not in dashboard_response.context["compliance_dashboard"]
    body = without_analysis_html(dashboard_response.content.decode())
    assert "2 / 1" not in body
    assert compact_html('3 <span class="metric-value-unit">pending items</span>') in compact_html(body)
    assert "My open tasks" not in body

    program_control.tests.update(active=False)
    effective_response = client.get(
        reverse("compliance:effective-control-list"),
        {**{"issue": "no-approved-test"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert effective_response.status_code == 200
    assert effective_response.context["total"] == 1
    assert effective_response.context["page"].object_list[0]["program_control"] == program_control
    invalid_response = client.get(
        reverse("compliance:effective-control-list"),
        {**{"issue": "unknown"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert invalid_response.context["issue"] == ""
    assert invalid_response.context["total"] == 1

    assert (
        client.get(
            reverse("compliance:assessment-list"),
            {**{"focus": "overdue"}, "scope_content": "institutional", "scope_unit": "all"},
        ).context["total"]
        == 0
    )
    for deadline in ["response-overdue", "remediation-overdue", "diligence-overdue"]:
        response = client.get(
            reverse("compliance:tracking-list"),
            {**{"deadline": deadline}, "scope_content": "institutional", "scope_unit": "all"},
        )
        assert response.status_code == 200
        assert response.context["total"] == 1
    default_tracking = client.get(institutional_url(reverse("compliance:tracking-list")))
    assert default_tracking.context["total"] == 3

    task_response = client.get(
        reverse("management:task-list"),
        {**{"domain": "conformidade"}, "scope_content": "institutional", "scope_unit": "all"},
    )
    assert task_response.status_code == 200
    assert {item.title.split(" · ", 1)[0] for item in task_response.context["page"].object_list} == {
        "Action",
        "Assessment",
        "Audit request",
        "Finding",
    }


@pytest.mark.django_db
def test_api_enforces_unit_scope_assignment_access_and_viewer_read_only(
    client, catalog_factory, user_factory, unit, other_unit
):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    unrelated = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    institutional_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institutional")
    parent, _ = configured_baseline(institutional, release, control, institutional_manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, institutional_manager)
    local = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    other = ComplianceProgram.objects.create(
        code="OTHER", name="Other", unit=other_unit, parent=institutional
    )

    client.force_login(viewer)
    listed = client.get("/api/v1/management/compliance/programs/")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["results"]} == {str(local.pk)}
    assert client.get(f"/api/v1/management/compliance/programs/{other.pk}/").status_code == 404
    assert client.delete(f"/api/v1/management/compliance/programs/{local.pk}/").status_code == 403

    client.force_login(unrelated)
    assert client.get("/api/v1/management/compliance/catalog/").status_code == 403

    baseline, _ = create_next_baseline(local, release, manager, parent_revision=parent)
    item = baseline.controls.get()
    item.execution_mode = ExecutionMode.LOCAL
    AccessRole.objects.get(pk=Role.SERVICE_ARCHITECT).capabilities.add(
        *Capability.objects.filter(
            code__in={
                "compliance.read",
                "compliance.programs.read",
                "compliance.programs.create",
                "compliance.programs.update",
                "compliance.programs.execute",
            }
        )
    )
    item.owner = unrelated
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(local)
    campaign = start_campaign(
        program=local,
        name="Assignment",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate(),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    client.force_login(unrelated)
    response = client.get("/api/v1/management/compliance/assessments/")
    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()["results"]] == [str(assessment.pk)]


@pytest.mark.django_db
def test_builtin_scf_catalog_marks_english_source_prose_with_lang_en(client, catalog_factory, user_factory):
    from compliance.models import SCFAssessmentObjective

    release, control, _ = catalog_factory()
    SCFAssessmentObjective.objects.create(
        control=control,
        code="GOV-01(a)",
        statement="Establish and maintain a cybersecurity governance program.",
        source_row=1,
    )
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)
    detail_url = institutional_url(reverse("compliance:control-detail", args=[control.pk]))

    custom_html = client.get(detail_url, HTTP_ACCEPT_LANGUAGE="pt-br").content.decode()
    assert '<span lang="en">Governance</span>' not in custom_html
    assert (
        '<p class="detail-prose" lang="en">Establish and maintain a cybersecurity governance program.</p>'
        not in custom_html
    )

    SCFCatalogRelease = type(release)
    SCFCatalogRelease.objects.filter(pk=release.pk).update(is_builtin=True)
    builtin_html = client.get(detail_url, HTTP_ACCEPT_LANGUAGE="pt-br").content.decode()
    assert '<span lang="en">Governance</span>' in builtin_html
    assert (
        '<p class="detail-prose" lang="en">Establish and maintain a cybersecurity governance program.</p>'
        in builtin_html
    )
