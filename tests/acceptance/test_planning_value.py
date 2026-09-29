from datetime import timedelta

import pytest
from django.urls import reverse

from governance import models as m
from governance.services import planning_value as value
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning_value import demand as demand
from tests.support.planning_value import english_messages as english_messages
from tests.support.planning_value import option as option
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


pytestmark = pytest.mark.django_db


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_need_to_verified_result(planning_case, live_server, client):
    import json
    import os
    import subprocess
    from pathlib import Path

    from governance.services.planning import submit_plan_revision
    from tests.support.planning import _decision

    actor, approver, _, _, need, revision, action = planning_case
    submit_plan_revision(revision, actor, approver)
    _approve_plan(revision, approver, **_decision("VALUE-BROWSER"))
    item = need.inventory_item
    assert item is not None
    choice = m.PlanningSolution.objects.get(pk=action.solution_id).selected_option
    from governance.services import planning_assurance

    action.refresh_from_db()
    handover = planning_assurance.save_handover(
        actor,
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": actor,
            "support": "Service owner",
            "knowledge": "Operating procedure",
            "service_levels": "Agreed turnaround",
            "monitoring": "Approved measurements",
            "recovery": "Recovery plan",
            "acceptance": "Delivery accepted by operations",
        },
    )
    planning_assurance.accept_handover(actor, handover)
    value.transition_demand(actor, item, "VERIFY", "Delivery accepted; verify the outcome")
    commitment = action.goal.indicator_commitments.get()
    measurement = m.IndicatorMeasurement.objects.create(
        indicator=commitment.indicator,
        period_start=revision.start_date,
        period_end=revision.start_date + timedelta(days=10),
        actual_value=commitment.target_value,
        measured_by=actor,
        notes="Evidence",
        evidence_url="https://example.test/value",
    )
    m.IndicatorMeasurement.objects.filter(pk=measurement.pk).update(state="APPROVED")
    from core.models import Role, RoleAssignment

    RoleAssignment.objects.get_or_create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=None)
    service = m.Service.objects.create(
        unit=need.unit,
        owner=actor,
        name="Service outcome",
        service_type="BUSINESS",
        description="Operational result",
    )
    benefit = m.ServiceBenefit.objects.create(
        unit=need.unit,
        owner=actor,
        title="Realized service benefit",
        service=service,
        planning_action=action,
        indicator=commitment.indicator,
        expected_result="Effective service",
        due_date=revision.end_date,
        target_value=commitment.target_value,
        handover_evidence="Accepted by operations",
    )
    client.force_login(actor)
    payload = {
        "benefit": reverse("management:service-management-detail", args=["benefits", benefit.pk]),
        "base": live_server.url,
        "session": client.session.session_key,
        "title": item.title,
        "option": str(choice.pk),
        "measurement": str(measurement.pk),
        "detail": reverse("management:planning-value-detail", args=["needs", item.pk]),
        "solution": reverse("management:planning-value-detail", args=["solutions", action.solution_id]),
        "review": reverse("management:planning-value-command", args=[item.pk, "review"]),
        "list": reverse("management:planning-value-list", args=["needs"]),
    }
    root = REPO_ROOT
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", ARTIFACTS / "acceptance")) / "planning-value"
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
            f"{root}:/app:ro",
            "-v",
            f"{artifacts}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/planning-value.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    item.refresh_from_db()
    assert item.state == "SATISFIED" and action.solution.selected_option_id == choice.pk
    assert benefit.result_reviews.get().outcome == "MET"
