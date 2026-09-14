from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_scheduling_migration_preserves_dates_policy_and_baselines(user_factory):
    actor = user_factory(role="ADMIN")
    previous = ("work", "0019_project_task_workflow")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([previous])
    old = executor.loader.project_state([previous]).apps
    try:
        project = old.get_model("work", "Project").objects.create(
            code="MIG-SCHEDULE",
            title="Preserved",
            manager_id=actor.pk,
            created_by_id=actor.pk,
            updated_by_id=actor.pk,
            planned_start=date(2026, 1, 1),
            planned_end=date(2026, 12, 31),
        )
        task_model = old.get_model("work", "Task")
        dated = task_model.objects.create(
            project=project,
            title="Dated",
            assignee_id=actor.pk,
            start_date=date(2026, 9, 11),
            due_date=date(2026, 9, 15),
        )
        undated = task_model.objects.create(project=project, title="Unscheduled", assignee_id=actor.pk)
        old.get_model("work", "CalendarException").objects.create(
            project=project, date=date(2026, 9, 14), working=False, label="Holiday"
        )
        snapshot = {
            "tasks": [{"id": str(dated.pk), "start": "2026-09-11", "end": "2026-09-15"}],
            "dependencies": [],
        }
        baseline = old.get_model("work", "ScheduleBaseline").objects.create(
            project=project,
            title="Historical",
            justification="Approved",
            created_by_id=actor.pk,
            snapshot=snapshot,
        )
        workflow = project.task_workflow
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        apps = executor.loader.project_state(leaves).apps
        migrated = apps.get_model("work", "Project").objects.get(pk=project.pk)
        dated = apps.get_model("work", "Task").objects.get(pk=dated.pk)
        undated = apps.get_model("work", "Task").objects.get(pk=undated.pk)
        assert migrated.default_scheduling_mode == "MANUAL" and migrated.task_workflow == workflow
        assert dated.scheduling_mode == "MANUAL" and dated.working_duration == 2
        assert (dated.start_date, dated.due_date) == (date(2026, 9, 11), date(2026, 9, 15))
        assert dated.deadline is None and dated.earliest_start is None
        assert undated.start_date is None and undated.working_duration is None
        assert apps.get_model("work", "ScheduleBaseline").objects.get(pk=baseline.pk).snapshot == snapshot
        fresh = apps.get_model("work", "Project").objects.create(
            code="MIG-NEW",
            title="New",
            manager_id=actor.pk,
            created_by_id=actor.pk,
            updated_by_id=actor.pk,
            planned_start=date(2026, 1, 1),
            planned_end=date(2026, 12, 31),
        )
        assert fresh.default_scheduling_mode == "AUTO"
    finally:
        MigrationExecutor(connection).migrate(leaves)
