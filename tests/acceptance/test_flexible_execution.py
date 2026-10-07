# ruff: noqa: F811
import json
import os
import subprocess
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import UserIdentity
from tests.support.paths import REPO_ROOT
from tests.support.project_workspace import project_setup as project_setup
from tests.support.work import grant_work_management
from work import routines
from work.execution import link_execution
from work.models import PlanningActionProjectLink, RoutineSchedule


@pytest.mark.browser
@pytest.mark.locale("en")
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_flexible_execution_browser(project_setup, unit, live_server, client, user_factory):
    _actor, project = project_setup
    action = PlanningActionProjectLink.objects.get(project=project).action
    actor = action.owner
    grant_work_management(actor)
    UserIdentity.objects.filter(user=actor).update(preferred_language="en")
    today = timezone.localdate()
    routine = routines.save_routine(
        actor,
        {"title": "Daily service review", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={
            "start_date": today - timedelta(days=2),
            "effective_from": today - timedelta(days=2),
            "frequency": "DAILY",
            "due_after_days": 1,
        },
    )
    routine = routines.change_state(actor, routine, "activate")
    routines.generate(routine.pk)
    link_execution(actor=actor, action=action, target=routine, kind="routines")
    from governance.services.planning import create_plan_revision

    copied = create_plan_revision(
        action.plan_revision.plan, actor, foundation=action.plan_revision.foundation
    )
    editable_action = copied.planningactions.get(code=action.code)
    from governance.models import PlanningDemand, PlanningNeed, PlanningNeedCampaign

    campaign = PlanningNeedCampaign.objects.create(
        foundation=copied.foundation,
        title="Browser inventory",
        instructions="Describe needs",
        starts_on=today,
        ends_on=today,
        created_by=actor,
    )
    demand = PlanningDemand.objects.create(
        category="SERVICE",
        title="Service review",
        description="Review service daily",
        unit=unit,
        owner=actor,
        requester=actor,
        expected_outcome="Verified service",
        justification="Operational reliability",
    )
    need = PlanningNeed.objects.create(
        inventory_item=demand,
        campaign=campaign,
        code="BROWSER",
        unit=unit,
        requester=actor,
        category="SERVICE",
        title="Service review",
        description="Review service daily",
        justification="Operational reliability",
        expected_outcome="Verified service",
        state="ACCEPTED",
    )
    editable_action.solution.needs.add(need)
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode

    role = AccessRole.objects.create(code="BROWSER_PLANNING_ONLY", name="Planning only")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    reader = user_factory(role=role)
    UserIdentity.objects.filter(user=reader).update(preferred_language="en")
    from django.test import Client

    reader_client = Client()
    reader_client.force_login(reader)
    reader_session = reader_client.session.session_key
    client.force_login(actor)
    output = REPO_ROOT / "artifacts/tests/flexible-execution"
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "reader_session": reader_session,
        "routine": reverse("management:routine-detail", args=[routine.pk]),
        "execution": reverse("management:planning-action-projects", args=[action.pk]),
        "alignment": reverse(
            "management:planning-content-edit", args=["action", copied.pk, editable_action.pk]
        ),
        "objective": str(editable_action.strategic_objective.pk),
        "need": str(need.pk),
        "create": reverse("management:routine-create"),
        "unit": str(unit.pk),
        "actor": str(actor.pk),
        "today": today.isoformat(),
        "task": str(routine.occurrences.first().task_id),
    }
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--shm-size=1g",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{output}:/screenshots",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "/app/tests/acceptance/flexible-execution.browser.cjs",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=240,
    )
    (output / "browser.log").write_text(result.stdout + result.stderr)
    assert result.returncode == 0, result.stdout + result.stderr
    editable_action.refresh_from_db()
    assert editable_action.objective_id and not editable_action.operational_objective_id
    schedule = RoutineSchedule.objects.get(routine__title="Browser routine")
    assert (schedule.frequency, schedule.weekdays) == ("WEEKLY", [today.weekday()])
