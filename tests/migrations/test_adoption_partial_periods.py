import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_new_fields_replay_keeps_identity_protection():
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    previous = [("governance", "0006_igovmanager_display_names")]
    try:
        executor.migrate(previous)
    finally:
        MigrationExecutor(connection).migrate(latest)
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name='governance_indicatormeasurement_identity_immutable'"
            )
            assert cursor.fetchone()
    else:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid='governance_indicatormeasurement'::regclass AND NOT tgisinternal"
            )
            assert cursor.fetchall()
