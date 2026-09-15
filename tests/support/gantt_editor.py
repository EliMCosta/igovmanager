from datetime import timedelta

import pytest
from django.utils import timezone

from tests.support.project_workspace import make_project_setup as make_project_setup
from tests.support.project_workspace import task_for as task_for
from work.gantt_services import editor_data, simulate_gantt
from work.project_services import WorkCalendar


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)


def review(actor, project, ops):
    return simulate_gantt(
        actor=actor,
        project=project,
        version=editor_data(actor=actor, project=project)["version"],
        operations=ops,
    )


def working(project):
    day = timezone.localdate()
    calendar = WorkCalendar(project)
    while not calendar.working(day):
        day += timedelta(days=1)
    return day.isoformat()
