from datetime import date

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.support.project_workspace import project_setup as project_setup

PREVIOUS = ("work", "0008_project_products")
CURRENT = ("work", "0009_required_project_deliveries")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("invalid", [None, "cycle", "foreign_parent"])
def test_regularization_preserves_hierarchy_links_and_history(project_setup, invalid):  # noqa: F811
    actor, project = project_setup
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    executor.migrate([PREVIOUS])
    try:
        apps = executor.loader.project_state([PREVIOUS]).apps
        Task = apps.get_model("work", "Task")
        Project = apps.get_model("work", "Project")
        root = Task.objects.get(project_id=project.pk)

        def task(title, kind="ACTIVITY", parent=None, position=0):
            return Task.objects.create(
                project_id=project.pk,
                assignee_id=actor.pk,
                title=title,
                structure_type=kind,
                parent=parent,
                position=position,
                start_date=date(2026, 9, 14),
                due_date=date(2026, 9, 18),
            )

        first = task("Pacote A", "PACKAGE", root)
        nested = task("Pacote profundo", "PACKAGE", first)
        deepest = task("Pacote muito profundo", "PACKAGE", nested)
        second = task("Pacote B", "PACKAGE", root, 1)
        activity = task("Tarefa preservada", parent=deepest)
        subtask = task("Subtarefa preservada", parent=activity)
        loose = task("Solta")
        milestone = task("Marco solto", "MILESTONE")
        Task.objects.filter(pk=milestone.pk).update(due_date=milestone.start_date)
        dependency = apps.get_model("work", "TaskDependency").objects.create(
            predecessor=subtask, successor=loose, created_by_id=actor.pk
        )
        backlog = apps.get_model("work", "BacklogItem").objects.create(project_id=project.pk, delivery=root)
        sprint = apps.get_model("work", "Sprint").objects.create(
            project_id=project.pk,
            title="Histórica",
            start_date=date(2026, 9, 1),
            end_date=date(2026, 9, 30),
            state="CLOSED",
        )
        snapshot = {"task": str(subtask.pk), "parent": str(activity.pk), "title": "Versão histórica"}
        entry = apps.get_model("work", "SprintItem").objects.create(
            sprint=sprint, item=backlog, allocated=False, result=snapshot
        )
        baseline = apps.get_model("work", "ScheduleBaseline").objects.create(
            project_id=project.pk,
            title="Original",
            created_by_id=actor.pk,
            justification="Preservar",
            snapshot=snapshot,
        )
        empties = [
            Project.objects.create(
                code=f"EMPTY-{status}",
                title="Vazio",
                manager_id=actor.pk,
                created_by_id=actor.pk,
                updated_by_id=actor.pk,
                status=status,
                planned_start=project.planned_start,
                planned_end=project.planned_end,
            )
            for status in ["PLANNED", "COMPLETED", "CANCELLED"]
        ]
        original_ids = set(Task.objects.filter(project_id=project.pk).values_list("pk", flat=True))
        if invalid:
            Task.objects.filter(pk=root.pk).update(parent_id=deepest.pk if invalid == "cycle" else None)
            if invalid == "foreign_parent":
                Task.objects.filter(pk=deepest.pk).update(project_id=empties[0].pk)
            before = list(Task.objects.order_by("pk").values())
            with pytest.raises(RuntimeError, match="Ciclo|incompatível"):
                MigrationExecutor(connection).migrate([CURRENT])
            assert list(Task.objects.order_by("pk").values()) == before
            assert not Task.objects.filter(project_id=empties[1].pk).exists()
            Task.objects.filter(pk=root.pk).update(parent_id=None)
            Task.objects.filter(pk=deepest.pk).update(project_id=project.pk)
        MigrationExecutor(connection).migrate(leaves)
        apps = MigrationExecutor(connection).loader.project_state(leaves).apps
        Task = apps.get_model("work", "Task")
        assert list(
            Task.objects.filter(parent_id=root.pk).order_by("position").values_list("pk", flat=True)
        ) == [first.pk, nested.pk, deepest.pk, second.pk]
        assert Task.objects.get(pk=activity.pk).parent_id == deepest.pk
        assert Task.objects.get(pk=subtask.pk).parent_id == activity.pk
        assert Task.objects.get(pk=subtask.pk).assignee_id == actor.pk
        complement = Task.objects.get(project_id=project.pk, title="Entrega complementar")
        assert set(Task.objects.filter(parent_id=complement.pk).values_list("pk", flat=True)) == {
            loose.pk,
            milestone.pk,
        }
        assert (
            set(
                Task.objects.filter(project_id=project.pk)
                .exclude(pk=complement.pk)
                .values_list("pk", flat=True)
            )
            == original_ids
        )
        assert Task.objects.get(pk=root.pk).start_date == subtask.start_date
        assert (
            apps.get_model("work", "TaskDependency").objects.get(pk=dependency.pk).predecessor_id
            == subtask.pk
        )
        assert apps.get_model("work", "BacklogItem").objects.get(pk=backlog.pk).delivery_id == root.pk
        assert apps.get_model("work", "SprintItem").objects.get(pk=entry.pk).result == snapshot
        assert apps.get_model("work", "ScheduleBaseline").objects.get(pk=baseline.pk).snapshot == snapshot
        for empty, status in zip(empties, ["TODO", "DONE", "CANCELLED"], strict=True):
            delivery = Task.objects.get(project_id=empty.pk)
            assert delivery.title == "Entrega principal" and delivery.status == status
            assert delivery.assignee_id == actor.pk
            assert bool(delivery.closed_at) == (status != "TODO")
    finally:
        if "root" in locals():
            Task.objects.filter(pk=root.pk).update(parent_id=None)
        if "deepest" in locals():
            Task.objects.filter(pk=deepest.pk).update(project_id=project.pk)
        MigrationExecutor(connection).migrate(leaves)
