import json
import os
import subprocess

import pytest
from django.test import Client
from django.urls import reverse

from compliance.models import ComplianceFinding
from compliance.services.programs import create_next_baseline
from core.models import Role, UserIdentity
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign
from tests.support.paths import ARTIFACTS, REPO_ROOT

catalog_factory = compliance_cases.catalog_factory


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_compliance_journey_browsers(request, tmp_path, settings, catalog_factory, user_factory, unit):
    server = request.getfixturevalue("live_server")
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    UserIdentity.objects.filter(user=manager).update(preferred_language="")
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    finding = ComplianceFinding.objects.create(
        program=campaign.program,
        assessment=assessment,
        title="Review access permissions",
        description="A realistic test finding",
        owner=manager,
    )
    sessions = []
    for user in (manager, user_factory(role=Role.AUDITOR)):
        client = Client()
        client.force_login(user)
        sessions.append(client.cookies["sessionid"].value)
    setup = {
        "baseURL": server.url,
        "managerSession": sessions[0],
        "auditorSession": sessions[1],
        "pages": {
            "overview": reverse("compliance:dashboard"),
            "program": reverse("compliance:program-detail", args=[campaign.program_id]),
            "baseline": reverse("compliance:baseline-detail", args=[draft.pk]),
            "procedures": reverse("compliance:baseline-procedures", args=[draft.pk]),
            "finding": reverse("compliance:finding-detail", args=[finding.pk]),
        },
        "decideURL": reverse("compliance:finding-disposition", args=[finding.pk]),
    }
    fixture = tmp_path / "setup.json"
    fixture.write_text(json.dumps(setup))
    fixture.chmod(0o600)
    output = ARTIFACTS / "acceptance" / "compliance-journey"
    output.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--security-opt",
                "label=disable",
                "--network",
                "host",
                "-v",
                f"{REPO_ROOT}:/app:ro",
                "-v",
                f"{tmp_path}:/fixtures:ro",
                "-v",
                f"{output}:/screenshots",
                "-w",
                "/app",
                "-e",
                "NODE_PATH=/work/node_modules",
                os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
                "node",
                "tests/acceptance/compliance-journey.browser.cjs",
            ],
            capture_output=True,
            text=True,
            timeout=480,
        )
    finally:
        fixture.unlink(missing_ok=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    print(completed.stdout)
