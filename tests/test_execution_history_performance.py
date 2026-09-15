from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.permissions import read_capability_snapshot
from tests.test_project_workspace import project_setup as make_project_setup
from work.models import Task, TaskActivity
from work.permissions import can_view_task
from work.project_services import execution_not_started, schedule_snapshot

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup.__wrapped__(user_factory)


@pytest.mark.parametrize("unstarted", [True, False])
def test_prefetched_execution_history_preserves_latest_event_order(unstarted, user_factory):
    task = Task.objects.create(title="History ordering", status="BLOCKED", assignee=user_factory())
    instant = datetime(2026, 1, 5, tzinfo=UTC)
    with patch("django.utils.timezone.now", return_value=instant):
        # Insert the higher UUID first: insertion order must not break ties.
        for number, value in ((2, unstarted), (1, not unstarted)):
            TaskActivity.objects.create(
                id=UUID(int=number),
                task=task,
                event_type="STATUS_CHANGED",
                metadata={"policy_version": 1, "execution_start": None, "execution_unstarted": value},
            )
    assert execution_not_started(task) is unstarted
    loaded = Task.objects.prefetch_related("activities").get(pk=task.pk)
    with CaptureQueriesContext(connection) as queries:
        assert execution_not_started(loaded) is unstarted
    assert len(queries) == 0


def test_schedule_history_queries_do_not_grow_with_task_count(project_setup):
    actor, project = project_setup
    task_ids = set()
    for index in range(20):
        task = Task.objects.create(
            project=project, title=f"History {index}", status="BLOCKED", assignee=actor
        )
        task_ids.add(str(task.pk))
        TaskActivity.objects.create(
            task=task, event_type="STATUS_CHANGED", metadata={"from": "TODO", "to": "BLOCKED"}
        )
    with CaptureQueriesContext(connection) as queries:
        snapshot = schedule_snapshot([project])
    assert len(snapshot["tasks"]) >= 20
    assert all(row["execution_unstarted"] for row in snapshot["tasks"] if row["id"] in task_ids)
    assert len(queries) == 4


def test_manager_visibility_does_not_query_task_followers(project_setup, user_factory):
    actor, project = project_setup
    other = user_factory()
    tasks = [Task.objects.create(project=project, title=f"Visibility {i}", assignee=other) for i in range(20)]
    with read_capability_snapshot(actor), CaptureQueriesContext(connection) as queries:
        assert all(can_view_task(actor, task) for task in tasks)
    assert len(queries) == 1
