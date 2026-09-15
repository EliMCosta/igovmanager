from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    ComplianceReport,
    ConformityResult,
    FindingActionStatus,
)
from core.models import Role
from tests.support import compliance_assessment_tests as assessment_cases
from tests.support.compliance_streamlined import execution as _fixture_execution
from tests.support.compliance_streamlined import execution_data as execution_data
from tests.support.compliance_streamlined import submit_deficiency as submit_deficiency
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.risk_governance import create_risk as create_risk

execution = _fixture_execution

catalog_factory = assessment_cases.catalog_factory


assessment_setup = assessment_cases.assessment_setup


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_simplified_workflow_in_browser(request, tmp_path, settings):
    import json
    import os
    import subprocess

    from django.test import Client

    live_server = request.getfixturevalue("live_server")
    execution = request.getfixturevalue("execution")
    unit = request.getfixturevalue("unit")
    user_factory = request.getfixturevalue("user_factory")
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    assessment, _, owner, reviewer = execution
    risk = create_risk(unit, owner)
    clients = [Client(), Client(), Client()]
    for client, user in zip(clients, (owner, reviewer, user_factory(role=Role.AUDITOR)), strict=True):
        client.force_login(user)
    root = REPO_ROOT
    setup = {
        "baseURL": live_server.url,
        "ownerSession": clients[0].cookies["sessionid"].value,
        "reviewerSession": clients[1].cookies["sessionid"].value,
        "auditorSession": clients[2].cookies["sessionid"].value,
        "executeURL": reverse("compliance:assessment-execute", args=[assessment.pk]),
        "detailURL": reverse("compliance:assessment-detail", args=[assessment.pk]),
        "partial": ConformityResult.PARTIAL,
        "risk": str(risk.pk),
        "controlCode": assessment.program_control.control.code,
        "dueDate": (timezone.localdate() + timedelta(days=5)).isoformat(),
    }
    (tmp_path / "setup.json").write_text(json.dumps(setup))
    screenshots = ARTIFACTS / "acceptance" / "compliance-simplified"
    screenshots.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{root}:/app:ro",
            "-v",
            f"{tmp_path}:/fixtures:ro",
            "-v",
            f"{screenshots}:/screenshots",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/compliance-simplified.browser.cjs",
        ],
        capture_output=True,
        text=True,
        timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    assert assessment.findings.get().actions.get().status == FindingActionStatus.COMPLETED
    assert ComplianceReport.objects.count() == 2
