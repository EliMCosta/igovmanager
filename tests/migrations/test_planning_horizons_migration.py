from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_planning_horizons_preserve_identifier_guards_on_upgrade_and_rollback():
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = [("governance", "0049_acquisitionconsumption_unit_and_more")]
    tables = {"governance_planningcycle", "governance_planningtemplate"}
    try:
        for index, targets in enumerate((before, leaves)):
            executor = MigrationExecutor(connection)
            executor.migrate(targets)
            apps = executor.loader.project_state(targets).apps
            with connection.cursor() as cursor:
                if connection.vendor == "sqlite":
                    cursor.execute(
                        "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' "
                        "AND name LIKE '%_identity_immutable'"
                    )
                else:
                    cursor.execute(
                        "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                        "WHERE t.tgname = 'govtic_identity_immutable' AND NOT t.tgisinternal"
                    )
                assert tables <= {row[0] for row in cursor.fetchall()}
            template = apps.get_model("governance", "PlanningTemplate").objects.create(
                code=f"GUARD-{index}", name="Guarded template", minimum_pdti_months=12
            )
            original = template.pk.hex if connection.vendor == "sqlite" else template.pk
            replacement = uuid4().hex if connection.vendor == "sqlite" else uuid4()
            with pytest.raises(DatabaseError, match="Record identifier is immutable"), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE governance_planningtemplate SET id = %s WHERE id = %s",
                        [replacement, original],
                    )
            assert type(template).objects.filter(pk=template.pk).exists()
    finally:
        MigrationExecutor(connection).migrate(leaves)
