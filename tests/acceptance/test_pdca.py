from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram
from core.models import Role
from governance import models as m
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.pdca import _dashboard_authorization as _dashboard_authorization
from tests.support.pdca import _executive_metrics as _executive_metrics
from tests.support.pdca import approve as approve
from tests.support.pdca import commitment_case as commitment_case
from tests.support.planning import _decision as _decision
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory


planning_case = planning_cases.planning_case


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_pdca_journey(planning_case, catalog_factory, live_server, client, user_factory):
    import json
    import os
    import subprocess

    from django.test import Client

    manager, approver, cycle, _, _, revision, action = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="BROWSER-PDCA", name="Program planned in the browser")
    # People pickers offer only those who can execute tasks; the correction goes to an editor.
    improvement_owner = user_factory(username="pdca-improvement-owner", role=Role.EDITOR)
    client.force_login(manager)
    approver_client = Client()
    approver_client.force_login(approver)
    payload = {
        "base": live_server.url,
        "managerSession": client.session.session_key,
        "approverSession": approver_client.session.session_key,
        "manager": str(manager.pk),
        "approver": str(approver.pk),
        "improvementOwner": str(improvement_owner.pk),
        "program": str(program.pk),
        "release": str(release.pk),
        "action": str(action.pk),
        "control": str(control.pk),
        "controlCode": control.code,
        "workspace": reverse("management:planning-pdca", args=[revision.pk]),
        "approval": reverse("management:planning-cycle-detail", args=[cycle.pk])
        + f"?revision={revision.pk}&tab=plan&section=approvals",
        "today": timezone.localdate().isoformat(),
        "due": (timezone.localdate() + timedelta(days=10)).isoformat(),
    }
    root = REPO_ROOT
    artifacts = ARTIFACTS / "acceptance" / "pdca"
    artifacts.mkdir(parents=True, exist_ok=True)
    command = [
        "podman",
        "run",
        "--rm",
        "-i",
        "--security-opt",
        "label=disable",
        "--network",
        "host",
        "-v",
        f"{root}:/app:ro",
        "-v",
        f"{artifacts}:/artifacts",
        "-w",
        "/app",
        "-e",
        "NODE_PATH=/work/node_modules",
        os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
        "node",
        "tests/acceptance/pdca.browser.cjs",
    ]
    result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=240)
    assert result.returncode == 0, result.stdout + result.stderr
    revision.refresh_from_db()
    assert revision.state == "APPROVED"
    assert program.baselines.get().state == "ACTIVE"
    assert m.PlanningImprovement.objects.filter(review__action=action, owner=improvement_owner).exists()
