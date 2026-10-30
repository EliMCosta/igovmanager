"""Rendered verification of the GRC usability changes on isolated synthetic data."""

import json
import os
import subprocess

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Role, UserIdentity
from governance.models import GovernanceBody, GovernanceDecision
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.institutional_grc import grc_case as _grc_case
from tests.support.paths import ARTIFACTS, REPO_ROOT
from tests.support.planning_workspace import planning_case as _planning_case

catalog_factory = _catalog_factory
grc_case = _grc_case
planning_case = _planning_case


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_grc_adjustments_render_and_preserve_handoffs(
    settings, live_server, grc_case, planning_case, catalog_factory, user_factory, unit
):
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    owner, _, baseline, _, risk = grc_case
    planner, _, cycle, _, _, revision, _ = planning_case
    case = beginner_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    type(risk).objects.filter(pk=risk.pk).update(external_decision_required=True)
    body = GovernanceBody.objects.create(code="UX-CG", name="Committee", unit=unit, chair=owner)
    decision = GovernanceDecision.objects.create(
        reference="UX-DEC",
        title="Test decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Implement",
        rationale="Test",
        owner=owner,
        status="IN_PROGRESS",
    )
    users = {"owner": owner, "planner": planner, "reviewer": reviewer, "assessor": case.manager}
    UserIdentity.objects.filter(user__in=users.values()).update(preferred_language="")
    sessions = {}
    for role, user in users.items():
        browser_client = Client()
        browser_client.force_login(user)
        sessions[role] = browser_client.session.session_key
    output = ARTIFACTS / "usabilidade-ajustes-20261030" / "browser"
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "baseURL": live_server.url,
        "sessions": sessions,
        "risk": reverse("management:risk-detail", args=[risk.pk]),
        "treatment": reverse("management:risk-treatment", args=[risk.pk]),
        "decision": reverse("management:decision-detail", args=[decision.pk]),
        "governance": reverse("management:governance-overview"),
        "planning": reverse("management:planning-cycle-detail", args=[cycle.pk])
        + f"?revision={revision.pk}&tab=plan",
        "revision": str(revision.pk),
        "dashboard": reverse("compliance:dashboard"),
        "program": reverse("compliance:program-detail", args=[baseline.program_id]),
        "campaigns": reverse("compliance:campaign-list"),
        "today": timezone.localdate().isoformat(),
    }
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{output}:/screenshots",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/usability-grc-adjustments.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=420,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    results = json.loads((output / "results.json").read_text())
    assert results["status"] == "PASSED"
    referral = risk.referrals.get(reference="UX-REFERENCE")
    assert referral.outcome == "RETURNED" and referral.returned_by == reviewer
    assert not risk.treatment_actions.exists()
