import uuid

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from integrations.models import ExternalMapping, GLPIConnection


@pytest.mark.django_db(transaction=True)
def test_intention_column_round_trip_preserves_conflicts_and_identity_guard():
    glpi = GLPIConnection.objects.create(
        name="Migration peer", base_url="https://glpi.example/", version="10", supplier_tax_country="BR"
    )
    mapping = ExternalMapping.objects.create(
        connection=glpi,
        entity_type="SUPPLIER",
        external_type="Supplier",
        external_id="1",
        state="CONFLICT",
        conflict={"local": {"legal_name": "Local"}, "external": {"legal_name": "Remote"}},
    )
    previous = [("integrations", "0001_initial")]
    current = [("integrations", "0002_externalmapping_reconciliation")]
    try:
        MigrationExecutor(connection).migrate(previous)
        old_apps = MigrationExecutor(connection).loader.project_state(previous).apps
        stored = old_apps.get_model("integrations", "ExternalMapping").objects.get(pk=mapping.pk)
        assert stored.conflict == mapping.conflict
        assert not hasattr(stored, "reconciliation")
    finally:
        MigrationExecutor(connection).migrate(current)
    mapping.refresh_from_db()
    assert mapping.reconciliation == {} and mapping.state == "CONFLICT"
    with (
        pytest.raises(DatabaseError, match="identifier"),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "UPDATE integrations_externalmapping SET id=%s WHERE id=%s", [uuid.uuid4().hex, mapping.pk.hex]
        )
