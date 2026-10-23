import json
import os
import subprocess

import pytest
from django.test import Client
from django.urls import reverse

from compliance.models import ControlAssessment
from core.models import AuditEvent
from governance.models import ContractPerformanceReview
from tests.support.beginner_journey import beginner_campaign
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import run_jobs
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.contract_integrity import contract_case as _fixture_contract_case
from tests.support.extended_journey import extended_work
from tests.support.paths import ARTIFACTS, REPO_ROOT

actors = _fixture_actors
process = _fixture_process
catalog_factory = _fixture_catalog_factory
contract_case = _fixture_contract_case


def browse(payload, output):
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
            "tests/acceptance/extended-beginner-journeys.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((output / f"results-{payload['phase']}.json").read_text())["status"] == "PASSED"


@pytest.mark.browser
@pytest.mark.locale("pt-br")
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_extended_beginner_workflows_in_browser(
    engine, catalog_factory, user_factory, unit, actors, process, contract_case, live_server
):
    case = beginner_campaign(catalog_factory, user_factory, unit)
    work = extended_work(case, actors, process, contract_case, user_factory)
    sessions = {}
    for name, user in {
        "manager": case.manager,
        "reviewer": case.reviewer,
        "auditor": case.auditor,
        "outsider": case.outsider,
        "operator": work.operator,
        "inspector": work.inspector,
        "contractReviewer": work.contract_reviewer,
    }.items():
        client = Client()
        client.force_login(user)
        sessions[name] = client.session.session_key
    output = ARTIFACTS / "acceptance" / "extended-beginner-journeys-review" / engine
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "baseURL": live_server.url,
        "engine": engine,
        "sessions": sessions,
        "assessments": reverse("compliance:assessment-list"),
        "campaign": reverse("compliance:campaign-detail", args=[case.campaign.pk]),
        "draft": reverse("compliance:assessment-execute", args=[case.draft.pk]),
        "submitted": reverse("compliance:assessment-detail", args=[case.submitted.pk]),
        "returnAssessment": reverse("compliance:assessment-review", args=[case.submitted.pk, "return"]),
        "control": reverse("compliance:program-control-edit", args=[work.control.pk]),
        "services": [str(item.pk) for item in work.services],
        "foreignService": str(work.foreign_service.pk),
        "contractID": str(work.contract.pk),
        "contract": reverse("management:contract-detail", args=[work.contract.pk]),
        "submitContract": reverse("management:contract-review-submit", args=[work.review.pk]),
        "returnContract": reverse("management:contract-review-return", args=[work.review.pk]),
        "contractReviewer": str(work.contract_reviewer.pk),
        "instance": reverse("management:process-instance-detail", args=[work.instance.pk]),
        "correct": reverse("management:process-instance-correct", args=[work.instance.pk]),
        "retry": reverse("management:process-incident-retry", args=[work.incident.pk]),
    }
    browse({**payload, "phase": "journey"}, output)
    case.submitted.refresh_from_db()
    assert (
        case.submitted.state == "RETURNED"
        and case.submitted.review_notes == "Detalhar a evidência de acesso."
    )
    work.review.refresh_from_db()
    assert work.review.state == "RETURNED" and work.review.return_reason == "Detalhar o serviço entregue."
    assert set(work.control.services.values_list("pk", flat=True)) == {item.pk for item in work.services}
    assert list(work.control.contracts.values_list("pk", flat=True)) == [work.contract.pk]
    work.instance.refresh_from_db()
    assert work.instance.variables["amount"] == 20
    run_jobs()
    work.instance.refresh_from_db()
    assert work.instance.state == "COMPLETED"
    assert work.instance.incidents.filter(state="OPEN").count() == 0
    assert work.instance.incidents.filter(state="RESOLVED").count() == 6
    assert AuditEvent.objects.filter(
        action="WORKFLOW_BPMS_INCIDENT_RETRIED", object_id=str(work.incident.pk), actor=work.operator
    ).exists()
    assert ControlAssessment.objects.get(pk=case.approved.pk).state == "APPROVED"
    assert ControlAssessment.objects.get(pk=case.removed.pk).state == "REMOVED"
    assert set(
        ContractPerformanceReview.objects.filter(pk__in=[item.pk for item in work.history]).values_list(
            "state", flat=True
        )
    ) == {"APPROVED"}
    browse({**payload, "phase": "result"}, output)
