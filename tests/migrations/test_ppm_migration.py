import pytest

from work.models import ExecutiveReport, ManagementMembership, Project


@pytest.mark.django_db(transaction=True)
def test_ppm_migration_preserves_existing_projects():
    from datetime import date

    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    previous = [("work", "0009_required_project_deliveries")]
    executor.migrate(previous)
    try:
        apps = executor.loader.project_state(previous).apps
        user = apps.get_model("auth", "User").objects.create(username="ppm-migration")
        project = apps.get_model("work", "Project").objects.create(
            code="LEGACY-PPM",
            title="Preservado",
            description="Original",
            manager_id=user.pk,
            created_by_id=user.pk,
            planned_start=date(2026, 1, 1),
            planned_end=date(2026, 12, 31),
            status_note="Justificativa histórica",
        )
        MigrationExecutor(connection).migrate(leaves)
        migrated = Project.objects.get(pk=project.pk)
        assert migrated.status_note == "Justificativa histórica"
        assert not ManagementMembership.objects.exists()
        assert not ExecutiveReport.objects.exists()
    finally:
        MigrationExecutor(connection).migrate(leaves)
