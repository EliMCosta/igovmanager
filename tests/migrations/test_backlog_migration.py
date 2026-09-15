import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.support.project_workspace import project_setup as project_setup

PREVIOUS = ("work", "0004_project_scrum_enabled_backlogitem_task_backlog_item_and_more")
CURRENT = ("work", "0007_finish_backlog_deliveries")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("conflict", [False, True])
def test_backlog_migration_preserves_history_or_fails_without_changes(project_setup, conflict):  # noqa: F811
    actor, project = project_setup
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([PREVIOUS])
    apps = executor.loader.project_state([PREVIOUS]).apps
    Item = apps.get_model("work", "BacklogItem")
    Task = apps.get_model("work", "Task")
    Sprint = apps.get_model("work", "Sprint")
    Entry = apps.get_model("work", "SprintItem")
    item = Item.objects.create(
        project_id=project.pk,
        title="Entrega histórica",
        description="Escopo",
        acceptance_criteria="Aceite",
        position=7,
        state="ARCHIVED",
    )
    root = Task.objects.create(
        project_id=project.pk, assignee_id=actor.pk, title="Raiz", backlog_item_id=item.pk
    )
    child = Task.objects.create(project_id=project.pk, assignee_id=actor.pk, title="Filha", parent_id=root.pk)
    sprint = Sprint.objects.create(
        project_id=project.pk,
        title="Sprint histórica",
        start_date=project.planned_start,
        end_date=project.planned_end,
        state="CLOSED",
    )
    entry = Entry.objects.create(
        sprint=sprint, item=item, allocated=False, result={"title": "Título histórico", "outcome": "RETURNED"}
    )
    incompatible = None
    try:
        if conflict:
            incompatible = Task.objects.create(
                project_id=project.pk, assignee_id=actor.pk, title="Outro agrupador", structure_type="PACKAGE"
            )
            Task.objects.filter(pk=root.pk).update(parent_id=incompatible.pk)
            with pytest.raises(RuntimeError, match=str(root.pk)):
                MigrationExecutor(connection).migrate([CURRENT])
            assert Item.objects.get(pk=item.pk).title == "Entrega histórica"
            assert Task.objects.filter(project_id=project.pk).count() == 4
            assert Task.objects.get(pk=root.pk).parent_id == incompatible.pk
            Task.objects.filter(pk=root.pk).update(parent_id=None)
        MigrationExecutor(connection).migrate([CURRENT])
        current_apps = MigrationExecutor(connection).loader.project_state([CURRENT]).apps
        migrated = current_apps.get_model("work", "BacklogItem").objects.get(pk=item.pk)
        current_tasks = current_apps.get_model("work", "Task").objects
        assert migrated.position == 7 and migrated.state == "ARCHIVED"
        assert migrated.delivery.title == "Entrega histórica"
        assert migrated.delivery.description == "Escopo"
        assert migrated.delivery.acceptance_criteria == "Aceite"
        assert current_tasks.get(pk=root.pk).parent_id == migrated.delivery_id
        assert current_tasks.get(pk=child.pk).parent_id == root.pk
        assert current_apps.get_model("work", "SprintItem").objects.get(pk=entry.pk).result == entry.result
    finally:
        if CURRENT not in MigrationExecutor(connection).loader.applied_migrations:
            Task.objects.filter(pk=root.pk).update(parent_id=None)
        MigrationExecutor(connection).migrate(leaves)
