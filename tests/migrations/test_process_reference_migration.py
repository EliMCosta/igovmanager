from uuid import UUID

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from tests.support.it_processes import make_process


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_process_identity_survives_reference_migration_roundtrip(unit, user_factory):
    process = make_process(unit, user_factory())
    original_id = process.pk
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    previous = ("governance", "0055_alter_governancesettings_default_language")

    def assert_preserved(apps):
        model = apps.get_model("governance", "ITProcess")
        assert model.objects.get(pk=original_id).name == process.name
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            model.objects.filter(pk=original_id).update(
                id=UUID("00000000-0000-0000-0000-000000000056")
            )

    try:
        executor.migrate([previous])
        assert_preserved(executor.loader.project_state([previous]).apps)
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        current = executor.loader.project_state(leaves).apps
        assert_preserved(current)
        migrated = current.get_model("governance", "ITProcess").objects.get(pk=original_id)
        assert (migrated.reference_key, migrated.reference_version, migrated.reference_snapshot) == (
            "",
            "",
            {},
        )
    finally:
        MigrationExecutor(connection).migrate(leaves)
