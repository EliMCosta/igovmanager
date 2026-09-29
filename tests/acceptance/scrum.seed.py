"""Seed an isolated database for the optional Scrum browser scenario."""

import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.conf import settings  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import Client  # noqa: E402
from django.utils import timezone  # noqa: E402

from core.access_control import granular_codes_for_capability  # noqa: E402
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment  # noqa: E402
from tests.support.planning_helpers import plan_execution  # noqa: E402
from work.services import create_project, create_task, transition_project  # noqa: E402

if not Path(settings.DATABASES["default"]["NAME"]).name.startswith(("govtic_scrum_", "test_govtic_")):
    raise RuntimeError("Use an isolated database with the govtic_scrum_ prefix")
suffix = uuid4().hex[:8]
actor = get_user_model().objects.create_user(username=f"scrum.{suffix}", password="scrum-browser-local")
role = AccessRole.objects.create(code=f"SCRUM_BROWSER_{suffix}", name="Scrum acceptance manager")
role.capabilities.add(
    *Capability.objects.filter(
        code__in={
            *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
            *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
        }
    )
)
RoleAssignment.objects.create(user=actor, role=role)
today = timezone.localdate()
project = create_project(
    actor=actor,
    code=f"SCRUM-{suffix}",
    title="Optional Scrum project",
    description="Acceptance",
    manager=actor,
    approach="SCRUM",
    manager_role="SCRUM_MASTER",
    planned_start=today - timedelta(days=30),
    planned_end=today + timedelta(days=180),
)
# Keep codes independent when repeating this scenario in the same test database.
from tests.support import planning_helpers  # noqa: E402

planning_helpers._counter = int(suffix, 16)
plan_execution(project=project)
project = transition_project(actor=actor, project=project, target_status="ACTIVE")
task = create_task(actor=actor, project=project, title="Implement service desk", assignee=actor)
delivery = create_task(
    actor=actor, project=project, title="Reused delivery", structure_type="PACKAGE", assignee=actor
)
client = Client()
client.force_login(actor)
fixture = {
    "project": str(project.pk),
    "task": str(task.pk),
    "delivery": str(delivery.pk),
    "actor": str(actor.pk),
    "session": client.cookies["sessionid"].value,
    "start": today.isoformat(),
    "end": (today + timedelta(days=14)).isoformat(),
}
Path(os.environ["SCRUM_FIXTURE"]).write_text(json.dumps(fixture))
