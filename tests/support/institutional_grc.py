from datetime import timedelta
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from pypdf import PdfWriter

from compliance.models import ComplianceProgram, ControlTest
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from compliance.services.programs import activate_baseline
from compliance.services.workflow import approve_assessment, start_campaign, submit_assessment
from core.models import Role
from governance.models import GRCReport, ReferenceValue, ReferenceValueKind, RiskManagementProgram
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.risk_governance import create_risk as create_risk
from tests.support.work import grant_work_management as grant_work_management

catalog_factory = compliance_cases.catalog_factory


def pdf_upload():
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    data = BytesIO()
    writer.write(data)
    return SimpleUploadedFile("decision.pdf", data.getvalue(), content_type="application/pdf")


@pytest.fixture
def grc_case(catalog_factory, user_factory, unit):
    ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="CONTINUITY",
        defaults={"label": "Continuity"},
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="GRC-INST", name="Compliance")
    baseline, item = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    test = ControlTest.objects.create(
        program_control=item,
        name="Verify",
        objective="Examine control",
        procedure="Inspect sample",
        expected_result="Effective control",
    )
    revision = draft_revision(test, owner)
    submit_revision(revision, owner, reviewer)
    review_revision(revision, reviewer, approve=True)
    test.refresh_from_db()
    risk = create_risk(unit, owner)
    return owner, reviewer, baseline, test, risk


def failed_assessment(case, classification="MCR", *, finding=None):
    owner, reviewer, baseline, test, risk = case
    today = timezone.localdate()
    campaign = start_campaign(
        program=baseline.program,
        name="Confirmation",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=owner,
        reviewer=reviewer,
        finding=finding,
    )
    a = campaign.assessments.get()
    a.snapshot["classification"] = classification
    a.result, a.actual_maturity, a.justification = "NONCONFORMING", 0, "Confirmed failure"
    a.save()
    a.risks.add(risk)
    run = a.test_runs.get()
    run.result = "FAIL"
    run.save()
    if finding:
        from tests.support.compliance_campaigns import record_retest

        record_retest(a, owner, result="FAIL")
    submit_assessment(a, owner)
    approve_assessment(a, reviewer)
    a.refresh_from_db()
    return a


def report_for(case, **kwargs):
    owner, reviewer, baseline, test, risk = case
    risks.institutionalize(risk, owner)
    today = timezone.localdate()
    return GRCReport.objects.create(
        program=RiskManagementProgram.objects.get(code="RISCOS-TI"),
        period_start=today.replace(day=1),
        period_end=today,
        as_of=today,
        due_date=today + timedelta(days=15),
        created_by=owner,
        columns=kwargs.pop("columns", reports.DEFAULT_COLUMNS),
        **kwargs,
    )
