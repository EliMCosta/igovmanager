"""Seed real dependencies for integrated Gantt browser scenarios."""

import json
import os
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from core.models import RoleAssignment
from tests.support.planning_helpers import save_reviewed_dependency
from tests.support.project_workspace import make_project_setup, task_for
from work.project_services import WorkCalendar

if not settings.DATABASES["default"]["NAME"].startswith("test_govtic_"):
    raise RuntimeError("Gantt fixtures require a disposable test_govtic_ database")


def actor_factory(*, role):
    actor = get_user_model().objects.create_user(username="gantt.browser")
    RoleAssignment.objects.create(user=actor, role=role)
    return actor


actor, project = make_project_setup(actor_factory)
day = timezone.localdate()
calendar = WorkCalendar(project)
while not calendar.working(day):
    day += timedelta(days=1)
delivery = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
first = task_for(actor, project, "First scheduled task", parent=delivery, start_date=day, due_date=day)
second = task_for(actor, project, "Dependent task", parent=delivery, start_date=day, due_date=day)
save_reviewed_dependency(actor=actor, predecessor=first, successor=second)
client = Client()
client.force_login(actor)
Path(os.environ["GANTT_EDITOR_FIXTURE"]).write_text(
    json.dumps(
        {
            "session": client.session.session_key,
            "project": str(project.pk),
            "first": str(first.pk),
            "second": str(second.pk),
        }
    )
)
