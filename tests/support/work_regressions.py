from datetime import timedelta

from django.utils import timezone

from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from work.services import create_project


def make_project(admin, *, unit=None):
    return create_project(
        actor=admin,
        code="REVIEW",
        title="Restricted project",
        description="Internal description",
        manager=admin,
        unit=unit,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=30),
    )
