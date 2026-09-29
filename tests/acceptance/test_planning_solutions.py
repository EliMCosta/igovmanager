import json
import os
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from governance import models as m
from tests.support.paths import ARTIFACTS, REPO_ROOT
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_solution_before_actions(planning_case, live_server, client, user_factory):
    actor, _, _, _, _, _, action = planning_case
    solution = action.solution
    m.PlanningAction.objects.filter(pk=action.pk).update(solution=None)
    m.PlanningSolution.objects.filter(pk=solution.pk).update(state="DRAFT", selected_option=None)
    client.force_login(actor)
    session = client.session.session_key
    from django.test import Client

    outsider_client = Client()
    outsider_client.force_login(user_factory(role=None))
    payload = {
        "base": live_server.url,
        "session": session,
        "outsider": outsider_client.session.session_key,
        "detail": reverse("management:planning-value-detail", args=["solutions", solution.pk]),
        "select": reverse("management:planning-solution-select", args=[solution.pk]),
        "option": str(solution.assessment.option_id),
    }
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", ARTIFACTS / "acceptance")) / "planning-solutions"
    artifacts.mkdir(parents=True, exist_ok=True)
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
            f"{artifacts}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/planning-solutions.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    solution.refresh_from_db()
    assert solution.state == "SELECTED"
    assert not solution.actions.exists()
