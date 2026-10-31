"""The real task list remains usable with enlarged text and a short viewport."""

import json
import os
import subprocess

import pytest
from django.test import Client
from django.urls import reverse

from core.models import Role, RoleAssignment
from governance.models import BudgetAppropriation
from tests.support.paths import ARTIFACTS, REPO_ROOT
from work.models import Task


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_task_list_reflows_and_preserves_keyboard_controls(
    settings, live_server, unit, other_unit, user_factory
):
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=actor, role_id=Role.BUDGET_MANAGER)
    BudgetAppropriation.objects.create(
        unit=unit, fiscal_year=2024, code="LONG-AMOUNT", name="Large amount", initial_amount="999999999.99"
    )
    task = Task.objects.create(
        unit=unit,
        assignee=actor,
        created_by=actor,
        title="Review the incomplete vulnerability scan and document the results",
    )
    session_client = Client()
    session_client.force_login(actor)
    output = ARTIFACTS / "task-reflow"
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "baseURL": live_server.url,
        "session": session_client.session.session_key,
        "tasks": reverse("management:task-list"),
        "finance": reverse("management:finance"),
        "task": str(task.pk),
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
            "tests/acceptance/task-reflow.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
