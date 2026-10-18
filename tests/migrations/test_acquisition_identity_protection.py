from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

AFFECTED_TABLES = {
    "governance_acquisitionacceptance",
    "governance_acquisitionitem",
    "governance_acquisitionitemsource",
    "governance_planningprocurement",
    "governance_planningprocurement_participating_demands",
    "governance_procurementlot",
}


def protected_tables():
    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            cursor.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE t.tgname = 'govtic_identity_immutable' AND NOT t.tgisinternal"
            )
        else:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' "
                "AND name LIKE '%_identity_immutable'"
            )
        return {row[0] for row in cursor.fetchall()}


def assert_protected(apps, procurement_id, every_app=False):
    # Between governance steps, other apps' tables keep the guards of their own last migration, which
    # undoing a governance migration (and the later migrations depending on it) lifts.
    expected = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if (every_app or model._meta.app_label == "governance")
        and model._meta.managed
        and not model._meta.proxy
    }
    assert expected <= protected_tables()
    procurement = apps.get_model("governance", "PlanningProcurement")
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        procurement.objects.filter(pk=procurement_id).update(id=uuid4())
    assert procurement.objects.filter(pk=procurement_id).exists()


def test_existing_installation_keeps_identity_guards_on_upgrade_repair_and_rollback():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Migrating governance alone makes Django unapply the later migrations of other apps that depend on it,
        # so the database and the project state stay at the same governance migration.
        target = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    # Fresh installs run work.0002 last, masking the missing guards on an upgrade.
    assert ("work", "0002_kpi_okr") in MigrationExecutor(connection).loader.applied_migrations
    try:
        apps = migrate("0006_neutral_contract_labels")
        actor = apps.get_model("auth", "User").objects.create(username="identity-upgrade")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="UPGRADE", name="Upgrade")
        demand = apps.get_model("governance", "PlanningDemand").objects.create(
            unit=unit,
            owner=actor,
            requester=actor,
            title="Upgrade need",
            category="SERVICE",
            description="Need",
            justification="Review",
            expected_outcome="Result",
        )
        procurement = apps.get_model("governance", "PlanningProcurement").objects.create(
            demand=demand,
            title="Upgrade procurement",
            fiscal_year=2026,
            pca_reference="PCA-UPGRADE",
            external_url="https://example.org/procurement",
        )
        assert_protected(apps, procurement.pk)
        for target in ("0007_acquisition_lots_and_acceptance", "0009_remove_planningprocurement_contract"):
            assert_protected(migrate(target), procurement.pk)

        # Emulate an installation that already applied the original unprotected schema.
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            for table in sorted(AFFECTED_TABLES):
                if connection.vendor == "postgresql":
                    cursor.execute(f"DROP TRIGGER govtic_identity_immutable ON {quote(table)}")
                else:
                    cursor.execute(f"DROP TRIGGER {quote(table + '_identity_immutable')}")
        assert not AFFECTED_TABLES & protected_tables()
        assert_protected(migrate("0010_restore_acquisition_identity_protection"), procurement.pk)

        for target in (
            "0008_legacy_lots_and_acceptances",
            "0007_acquisition_lots_and_acceptance",
            "0006_neutral_contract_labels",
            "0010_restore_acquisition_identity_protection",
        ):
            assert_protected(migrate(target), procurement.pk)
        # A full upgrade runs every app's migrations: tables added after the repair migration must be guarded too.
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        assert_protected(executor.loader.project_state(leaves).apps, procurement.pk, every_app=True)
    finally:
        MigrationExecutor(connection).migrate(leaves)
