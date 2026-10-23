import json
import os
import subprocess

import pytest
from django.test import Client
from django.urls import reverse

from compliance.models import ComplianceFinding, ControlAssessment
from governance.models import PlanningAction, PlanningNeedDisposition
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.paths import ARTIFACTS, REPO_ROOT
from tests.support.planning_workspace import planning_case as _planning_case

catalog_factory = _catalog_factory
planning_case = _planning_case


@pytest.mark.browser
@pytest.mark.locale("pt-br")
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_beginner_workflows_in_browser(
    engine, planning_case, catalog_factory, user_factory, unit, live_server
):
    manager, _, _, _, need, revision, action = planning_case
    manager.first_name, manager.last_name = "Kátia", "Planejamento"
    manager.save(update_fields=["first_name", "last_name"])
    PlanningAction.objects.filter(pk=action.pk).update(execution_unit=None)
    PlanningNeedDisposition.objects.filter(plan_revision=revision, need=need).update(
        state="DEFERRED", reason="Aguardando orçamento"
    )
    case = beginner_campaign(catalog_factory, user_factory, unit)
    sessions = {}
    for name, user in {
        "planner": manager,
        **{key: getattr(case, key) for key in ("manager", "reviewer", "auditor", "outsider")},
    }.items():
        client = Client()
        client.force_login(user)
        sessions[name] = client.session.session_key
    output = ARTIFACTS / "acceptance" / "beginner-journeys-review" / engine
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "baseURL": live_server.url,
        "engine": engine,
        "sessions": sessions,
        "revision": str(revision.pk),
        "action": str(action.pk),
        "need": str(need.pk),
        "unit": str(unit.pk),
        "planning": reverse("management:planning-tactical-detail", args=[revision.plan_id])
        + f"?revision={revision.pk}&tab=plan&section=actions",
        "editAction": reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        "campaign": reverse("compliance:campaign-detail", args=[case.campaign.pk]),
        "finding": reverse("compliance:finding-detail", args=[case.finding.pk]),
        "linkRisks": reverse("compliance:finding-link-risks", args=[case.finding.pk]),
        "execute": reverse("compliance:assessment-execute", args=[case.draft.pk]),
        "submitted": reverse("compliance:assessment-detail", args=[case.submitted.pk]),
        "returnURL": reverse("compliance:assessment-review", args=[case.submitted.pk, "return"]),
        "risks": {key: str(getattr(case, key).pk) for key in ("first", "second", "closed", "foreign")},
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
            f"{output}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/beginner-journeys.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((output / "results.json").read_text())["status"] == "PASSED"
    action.refresh_from_db()
    assert action.execution_unit_id == unit.pk
    assert PlanningNeedDisposition.objects.get(plan_revision=revision, need=need).state == "INCLUDED"
    case.submitted.refresh_from_db()
    assert (
        case.submitted.state == "RETURNED"
        and case.submitted.review_notes == "Detalhar a evidência de acesso."
    )
    assert set(ComplianceFinding.objects.get(pk=case.finding.pk).risks.values_list("pk", flat=True)) == {
        case.first.pk,
        case.second.pk,
    }
    assert ControlAssessment.objects.get(pk=case.approved.pk).state == "APPROVED"
    assert ControlAssessment.objects.get(pk=case.removed.pk).state == "REMOVED"
