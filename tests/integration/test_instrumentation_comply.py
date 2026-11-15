"""Compliance workflows (GOVTIC-5.2, 5.3) observed from the audit trail of real compliance services."""

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from compliance.models import ComplianceProgram, ControlException, ControlTestRevision, ProgramControl
from core.models import AccessRole, Role, RoleAssignment
from governance.models import OperationalEvent, ProcessExecution
from governance.services import process_execution as monitoring
from governance.services.instrumentations import comply
from tests.support import compliance as compliance_cases
from tests.support import institutional_grc
from tests.support.compliance import _passive_pdf_bytes
from tests.support.compliance_campaigns import running_campaign
from tests.support.risk_governance import create_risk

catalog_factory = compliance_cases.catalog_factory
grc_case = institutional_grc.grc_case
pytestmark = pytest.mark.django_db
COMPLY = [item.process_key for item in comply.INSTRUMENTATIONS]


def _execution(process_key, record, cycle=1):
    return ProcessExecution.objects.get(process_key=process_key, subject_id=str(record.pk), cycle=cycle)


def _reconciled():
    """No compliance execution diverges from its record (the fixture's forced plan is flagged on its own)."""
    monitoring.reconcile()
    return not ProcessExecution.objects.filter(process_key__in=COMPLY).exclude(divergence="").exists()


def _visits(execution):
    return list(execution.occurrences.order_by("entered_at", "pk").values_list("activity", "responsible_id"))


def test_baseline_procedure_assessment_and_disposition_are_observed(catalog_factory, user_factory, unit):
    from compliance.services.dispositions import decide_disposition
    from compliance.services.workflow import approve_assessment, return_assessment, submit_assessment

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    baseline = _execution("compliance-baseline", campaign.baseline)
    assert (baseline.state, baseline.outcome, baseline.path, baseline.unit_id) == (
        "COMPLETED",
        "ACTIVE",
        "activate",
        unit.pk,
    )
    assert _visits(baseline) == [("prepare", manager.pk)]

    revision = ControlTestRevision.objects.get(test__program_control=assessment.program_control)
    procedure = _execution("control-test-procedures", revision)
    assert (procedure.state, procedure.outcome, procedure.unit_id) == ("COMPLETED", "APPROVED", unit.pk)
    assert _visits(procedure) == [("draft", revision.author_id), ("review", revision.reviewer_id)]

    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    assessment.result, assessment.actual_maturity, assessment.justification = "NONCONFORMING", 0, "Gap"
    assessment.save()
    assessment.test_runs.update(result="PASS")
    assessment.risks.add(create_risk(unit, manager))
    submit_assessment(assessment, manager)
    return_assessment(assessment, reviewer, "Explain the gap")
    submit_assessment(assessment, manager)
    approve_assessment(assessment, reviewer)
    execution = _execution("control-assessment", assessment)
    assert (execution.state, execution.outcome, execution.coverage) == ("COMPLETED", "APPROVED", "FULL")
    assert (execution.rework_count, execution.unit_id) == (1, unit.pk)
    assert _visits(execution) == [
        ("prepare", manager.pk),
        ("review", None),
        ("prepare", manager.pk),
        ("review", None),
    ]

    # The deficient approval raised a finding and its pending disposition.
    finding = assessment.findings.get()
    decide_disposition(finding, manager, decision="KEEP", rationale="Accepted residual gap")
    disposition = _execution("finding-dispositions", finding.disposition)
    assert (disposition.state, disposition.outcome, disposition.path) == ("COMPLETED", "KEEP", "apply")
    assert _visits(disposition) == [("decide", None)]
    assert list(
        OperationalEvent.objects.filter(process_key="finding-response")
        .order_by("task_key")
        .values_list("task_key", "unit_id")
    ) == [("finding-response-record-1", unit.pk), ("finding-response-record-raise", unit.pk)]

    assert _reconciled()


def test_exception_expiry_and_withdrawal_are_observed(catalog_factory, user_factory, unit, monkeypatch):
    from compliance.services.workflow import decide_exception, revoke_exception, schedule_compliance_work

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ProgramControl.objects.filter(pk=assessment.program_control_id).update(classification="MCS")
    fields = {"justification": "Legacy system retired", "compensating_controls": "Manual review"}
    today = timezone.localdate()
    approved = ControlException.objects.create(
        program_control=assessment.program_control,
        requested_by=manager,
        valid_until=today + timedelta(days=30),
        **fields,
    )
    decide_exception(approved, user_factory(role=Role.COMPLIANCE_MANAGER), approve=True, notes="Ok")
    # The approval takes the control out of the running campaign.
    assert _execution("control-assessment", assessment).state == "CANCELLED"
    monkeypatch.setattr(timezone, "localdate", lambda *args: today + timedelta(days=31))
    schedule_compliance_work()
    expired = _execution("control-exception", approved)
    assert (expired.state, expired.outcome, expired.path, expired.unit_id) == (
        "COMPLETED",
        "EXPIRED",
        "expire",
        unit.pk,
    )
    assert _visits(expired) == [("decide", None), ("monitor", manager.pk)]

    withdrawn = ControlException.objects.create(
        program_control=assessment.program_control,
        requested_by=manager,
        valid_until=today + timedelta(days=90),
        **fields,
    )
    revoke_exception(withdrawn, manager, reason="No longer needed")
    execution = _execution("control-exception", withdrawn)
    assert (execution.state, execution.outcome, execution.path) == ("COMPLETED", "REVOKED", "withdraw")


def test_grc_report_review_and_new_version_are_observed_for_its_readers(grc_case, user_factory):
    from governance.services import grc_reports as reports

    owner = grc_case[0]
    report = institutional_grc.report_for(grc_case)
    reviewer, substitute = (
        user_factory(role=Role.GOVERNANCE_MANAGER),
        user_factory(role=Role.GOVERNANCE_MANAGER),
    )
    report = reports.submit_report(report, owner, reviewer)
    report = reports.review_report(report, reviewer, approve=False, notes="Add the treatment plan")
    report = reports.submit_report(report, owner, reviewer)
    report = reports.reassign_report(report, owner, substitute, reason="Reviewer on leave")
    reports.review_report(report, substitute, approve=True)
    execution = _execution("compliance-reports", report)
    assert (execution.state, execution.outcome, execution.rework_count) == ("COMPLETED", "VALIDATED", 1)
    assert _visits(execution) == [
        ("submit", owner.pk),
        ("review", reviewer.pk),
        ("request", owner.pk),
        ("review", substitute.pk),
    ]
    successor = reports.revise_report(report, owner)
    following = _execution("compliance-reports", successor)
    assert (following.state, following.predecessor_id) == ("RUNNING", execution.pk)

    # Global compliance readers pass the unit scope, but a risk report is read only by who prepares it.
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="COMPLIANCE_READER", name="Compliance reader")
    role.capabilities.set({"compliance.read"})
    RoleAssignment.objects.create(user=reader, role=role)
    from core.permissions import scope_queryset

    reports_only = ProcessExecution.objects.filter(process_key="compliance-reports")
    assert scope_queryset(reports_only, reader, roles=comply.COMPLIANCE_REPORTS.roles).exists()
    assert not monitoring.executions(reader, "compliance-reports").exists()
    assert set(monitoring.executions(owner, "compliance-reports")) == {execution, following}


def test_audit_diligence_is_observed_and_finding_responses_are_counted(user_factory, tmp_path, settings):
    from compliance.services.diligences import (
        close_diligence,
        create_external_audit_diligence,
        create_external_audit_engagement,
        review_diligence_response,
        send_diligence_response,
        submit_diligence_response,
    )
    from compliance.services.findings import (
        create_external_audit_report,
        create_external_finding,
        review_finding_response,
        send_finding_response,
        submit_finding_response,
    )

    settings.MEDIA_ROOT = tmp_path
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AUD-MON", name="External audit")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=second_line,
        reference="AUD-1",
        title="Annual audit",
        audit_firm="Audit Ltd.",
        scope="IT controls.",
        starts_on=today - timedelta(days=3),
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=second_line,
        reference="REQ-1",
        title="Access reviews",
        request_text="Send the access reviews.",
        received_on=today,
        response_due_date=today + timedelta(days=10),
        owner=owner,
    )
    rejected = submit_diligence_response(diligence, owner, response_text="Draft answer")
    review_diligence_response(rejected, second_line, approve=False, notes="Attach the reviews")
    answer = submit_diligence_response(diligence, owner, response_text="Reviews attached")
    review_diligence_response(answer, second_line, approve=True)
    send_diligence_response(answer, second_line, delivery_reference="PROT-1")
    diligence.refresh_from_db()
    close_diligence(diligence, second_line, notes="Auditor confirmed receipt")
    execution = _execution("audit-diligence", diligence)
    assert (execution.state, execution.outcome, execution.rework_count) == ("COMPLETED", "CLOSED", 1)
    assert _visits(execution) == [
        ("prepare", owner.pk),
        ("review", None),
        ("prepare", owner.pk),
        ("review", None),
        ("close", None),
    ]

    upload = SimpleUploadedFile("report.pdf", _passive_pdf_bytes(), content_type="application/pdf")
    report = create_external_audit_report(
        engagement=engagement,
        actor=second_line,
        reference="RAI-1",
        title="Annual report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=10),
        upload=upload,
    )
    finding = create_external_finding(
        report=report, actor=second_line, reference="F-1", title="No review", description="Gap.", owner=owner
    )
    response = submit_finding_response(finding, owner, response_text="We will review quarterly")
    review_finding_response(response, second_line, approve=True)
    send_finding_response(response, second_line, delivery_reference="PROT-2")
    counted = OperationalEvent.objects.filter(process_key="finding-response")
    assert sorted(counted.values_list("task_key", flat=True)) == [
        "finding-response-record-external",
        "finding-response-record-external",
        "finding-response-respond-1",
        "finding-response-review-1",
        "finding-response-send-1",
    ]
    assert _reconciled()
