"""Seed a disposable database for scheduling browser acceptance."""

import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import django

django.setup()
from django.conf import settings  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import Client  # noqa: E402
from django.utils import timezone  # noqa: E402

from core.access_control import granular_codes_for_capability  # noqa: E402
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment  # noqa: E402
from tests.support.planning_helpers import plan_execution  # noqa: E402
from work.services import create_project, create_task, transition_project  # noqa: E402

if not str(settings.DATABASES["default"]["NAME"]).startswith(("govtic_projects_", "test_govtic_")):
    raise RuntimeError("Scheduling acceptance requires a disposable database")
suffix = uuid4().hex[:8]
actor = get_user_model().objects.create_user(username=f"scheduling.{suffix}", password="scheduling-test-only")
role = AccessRole.objects.create(code=f"SCHED_{suffix}", name="Scheduling acceptance")
role.capabilities.add(
    *Capability.objects.filter(
        code__in={
            *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
            *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
        }
    )
)
RoleAssignment.objects.create(user=actor, role=role)
start = timezone.localdate()
while start.weekday() != 0:
    start += timedelta(days=1)
project = create_project(
    actor=actor,
    kanban_enabled=True,
    code=f"SCHED-{suffix}",
    title="Scheduling acceptance",
    description="Scheduling",
    manager=actor,
    planned_start=start,
    planned_end=start + timedelta(days=10),
)
from tests.support import planning_helpers  # noqa: E402

planning_helpers._counter = int(suffix, 16)
plan_execution(project=project)
project = transition_project(actor=actor, project=project, target_status="ACTIVE")
first = create_task(
    actor=actor,
    project=project,
    title="Scheduling predecessor",
    assignee=actor,
    start_date=start,
    due_date=start + timedelta(days=1),
)
second = create_task(
    actor=actor,
    project=project,
    title="Scheduling successor",
    assignee=actor,
    working_duration=2,
    deadline=start + timedelta(days=3),
)
client = Client()
client.force_login(actor)
Path(os.environ["SCHEDULING_FIXTURE"]).write_text(
    json.dumps(
        {
            "project": str(project.pk),
            "first": str(first.pk),
            "second": str(second.pk),
            "session": client.cookies["sessionid"].value,
            "start": start.isoformat(),
        }
    )
)
print("Scheduling fixture created")
