from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_approach_migration_only_changes_view_availability(user_factory):
    actor = user_factory(role="ADMIN")
    previous = ("work", "0020_scheduling_foundation")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([previous])
    old = executor.loader.project_state([previous]).apps
    records = []
    try:
        for approach in ("SCRUM", "TRADITIONAL"):
            project = old.get_model("work", "Project").objects.create(
                code=f"MIG-VIEW-{approach}",
                title="Preserve configuration",
                approach=approach,
                manager_role="TECHNICAL_LEAD" if approach == "SCRUM" else "PROJECT_MANAGER",
                manager_id=actor.pk,
                created_by_id=actor.pk,
                planned_start=date(2026, 1, 1),
                planned_end=date(2026, 12, 31),
                default_scheduling_mode="AUTO",
            )
            task = old.get_model("work", "Task").objects.create(
                project=project,
                assignee_id=actor.pk,
                title="Preserve schedule",
                start_date=date(2026, 9, 14),
                due_date=date(2026, 9, 15),
                scheduling_mode="AUTO",
                working_duration=2,
            )
            records.append((project.pk, task.pk, approach, project.task_workflow))
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        apps = executor.loader.project_state(leaves).apps
        for project_id, task_id, approach, policy in records:
            project = apps.get_model("work", "Project").objects.get(pk=project_id)
            task = apps.get_model("work", "Task").objects.get(pk=task_id)
            assert project.gantt_enabled == (approach == "TRADITIONAL")
            assert project.kanban_enabled == (approach == "SCRUM")
            assert project.default_scheduling_mode == "AUTO" and project.task_workflow == policy
            assert task.scheduling_mode == "AUTO" and task.working_duration == 2
            assert (task.start_date, task.due_date) == (date(2026, 9, 14), date(2026, 9, 15))
    finally:
        MigrationExecutor(connection).migrate(leaves)
