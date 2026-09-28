import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.services.procedures import draft_revision
from core.models import Role
from governance.models import GRCReport
from governance.services import grc_reports as reports
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.institutional_grc import failed_assessment as failed_assessment
from tests.support.institutional_grc import grc_case as grc_case
from tests.support.institutional_grc import pdf_upload as pdf_upload
from tests.support.institutional_grc import report_for as report_for
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.risk_governance import create_risk as create_risk
from tests.support.work import grant_work_management as grant_work_management

catalog_factory = compliance_cases.catalog_factory


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_grc_browser_journey(request, settings, tmp_path):
    import base64
    import json
    import subprocess

    from django.test import Client

    settings.MEDIA_ROOT = tmp_path
    case = request.getfixturevalue("grc_case")
    a = failed_assessment(case)
    owner, reviewer, _, test, risk = case
    procedure_revision = draft_revision(test, owner, procedure="Procedimento aprimorado")
    report_reviewer = request.getfixturevalue("user_factory")(role=Role.GOVERNANCE_MANAGER)
    sessions = []
    for user in [owner, reviewer, report_reviewer]:
        c = Client()
        c.force_login(user)
        sessions.append(c.session.session_key)
    live = request.getfixturevalue("live_server")
    payload = {
        "base": live.url,
        "procedureVersion": str(procedure_revision.semver),
        "ownerSession": sessions[0],
        "reviewerSession": sessions[1],
        "reportReviewerSession": sessions[2],
        "reviewer": str(reviewer.pk),
        "reportReviewer": str(report_reviewer.pk),
        "unit": str(risk.unit_id),
        "procedureURL": reverse("compliance:test-revisions", args=[test.pk]),
        "dispositionURL": reverse("compliance:finding-disposition", args=[a.findings.get().pk]),
        "treatmentURL": reverse("management:risk-treatment", args=[risk.pk]),
        "today": timezone.localdate().isoformat(),
        "pdf": base64.b64encode(pdf_upload().read()).decode(),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/grc.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = GRCReport.objects.get(kind="RISKS", state="VALIDATED")
    assert report.columns[:2] == ["id", "event"]
    assert GRCReport.objects.filter(kind="PERFORMANCE").exists()
    reports.generate_report(report)
    payload["downloadURL"] = reverse("management:grc-report-detail", args=[report.pk])
    result = subprocess.run(
        ["node", "tests/acceptance/grc.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=50,
    )
    assert result.returncode == 0, result.stdout + result.stderr
