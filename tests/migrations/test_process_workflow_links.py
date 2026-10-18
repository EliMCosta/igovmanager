from datetime import date
from uuid import UUID, uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)


def test_existing_processes_keep_documentation_and_identity_on_upgrade_and_rollback():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def assert_identity(model, pk):
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            model.objects.filter(pk=pk).update(id=uuid4() if isinstance(pk, UUID) else pk + 1_000_000)

    try:
        apps = migrate("0061_sentence_case_labels")
        actor = apps.get_model("auth", "User").objects.create(username="workflow-upgrade")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="LINKS", name="Links")
        Process = apps.get_model("governance", "ITProcess")
        category = apps.get_model("governance", "ReferenceValue").objects.get(
            kind="PROCESS_CATEGORY", code="OPERATION"
        )
        snapshot = {"key": "guiding-documents", "level": "PROCESS", "xml": "Frozen documentation"}
        process = Process.objects.create(
            code="LEGACY",
            slug="legacy",
            name="Locally edited name",
            unit=unit,
            owner=actor,
            category=category,
            next_review=date(2027, 1, 1),
            reference_key="guiding-documents",
            reference_version="2.0.0",
            reference_snapshot=snapshot,
        )
        local = Process.objects.create(
            code="LOCAL",
            slug="local",
            name="Local",
            unit=unit,
            owner=actor,
            category=category,
            next_review=date(2027, 1, 1),
        )
        indicator = apps.get_model("governance", "PerformanceIndicator").objects.create(
            code="LINKED",
            target_value=1,
            name="Linked",
            process=process,
            unit=unit,
            owner=actor,
            unit_of_measure=apps.get_model("governance", "ReferenceValue")
            .objects.filter(kind="INDICATOR_UNIT")
            .first(),
        )
        source = apps.get_model("governance", "IndicatorOperationalSource").objects.create(
            indicator=indicator,
            measure="COMPLETED",
            created_by=actor,
        )
        apps = migrate("0062_process_workflow_links")
        Process = apps.get_model("governance", "ITProcess")
        current = Process.objects.get(pk=process.pk)
        assert current.workflow_keys == ["guiding-documents"]
        assert current.name == "Locally edited name"
        assert current.reference_snapshot == snapshot
        assert Process.objects.get(pk=local.pk).workflow_keys == []
        Source = apps.get_model("governance", "IndicatorOperationalSource")
        assert Source.objects.get(pk=source.pk).workflow_key == "guiding-documents"
        assert_identity(Process, process.pk)
        assert_identity(Source, source.pk)
        apps = migrate("0061_sentence_case_labels")
        Process = apps.get_model("governance", "ITProcess")
        assert Process.objects.get(pk=process.pk).reference_snapshot == snapshot
        assert_identity(Process, process.pk)
        assert_identity(apps.get_model("governance", "IndicatorOperationalSource"), source.pk)
    finally:
        MigrationExecutor(connection).migrate(leaves)
