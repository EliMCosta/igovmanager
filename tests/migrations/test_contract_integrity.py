from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor


pytestmark = pytest.mark.django_db(transaction=True)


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


def test_contract_integrity_upgrade_preserves_entries_evaluations_and_identity_guards():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        apps = migrate("0040_solution_predecessor_readonly")
        actor = apps.get_model("auth", "User").objects.create(username="contract-upgrade")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="UPGRADE", name="Upgrade")
        supplier = apps.get_model("governance", "Supplier").objects.create(legal_name="Existing supplier")
        contract = apps.get_model("governance", "Contract").objects.create(
            number="UPGRADE", year=2026, supplier=supplier, unit=unit, object="Service"
        )
        entry = apps.get_model("governance", "FinancialEntry").objects.create(
            contract=contract,
            entry_type="ADJUSTMENT",
            reference="Legacy adjustment",
            amount=Decimal("-100"),
            fiscal_year=2026,
            occurred_on=date(2026, 1, 1),
        )
        evaluation = apps.get_model("governance", "SupplierEvaluation").objects.create(
            supplier=supplier,
            unit=unit,
            evaluator=actor,
            period_start=date(2026, 1, 1),
            period_end=date(2026, 6, 30),
            quality_score=3,
            timeliness_score=3,
            support_score=3,
            compliance_score=3,
        )
        for target in (
            "0041_contract_integrity",
            "0040_solution_predecessor_readonly",
            "0041_contract_integrity",
        ):
            apps = migrate(target)
            entries = apps.get_model("governance", "FinancialEntry").objects
            preserved = entries.get(pk=entry.pk)
            assert preserved.entry_type == "ADJUSTMENT" and preserved.amount == Decimal("-100")
            assert (
                apps.get_model("governance", "SupplierEvaluation").objects.filter(pk=evaluation.pk).exists()
            )
            assert {"governance_financialentry", "governance_supplierevaluation"} <= protected_tables()
            with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
                entries.filter(pk=entry.pk).update(id=uuid4())
    finally:
        MigrationExecutor(connection).migrate(leaves)


def ledger_guarded_tables():
    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            cursor.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE t.tgname = 'govtic_ledger_guard'"
            )
        else:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_ledger_immutable'"
            )
        return {row[0] for row in cursor.fetchall()}


def test_ledger_guards_follow_their_migration_and_return_after_a_table_rebuild():
    from django.apps import apps

    from core.database_protection import LEDGER_TABLES, ensure_identity_triggers

    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    assert ledger_guarded_tables() == set(LEDGER_TABLES)
    try:
        # A SQLite table rebuild drops the table's triggers; the identity step of that migration restores them.
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("DROP TRIGGER govtic_ledger_guard ON governance_financialentry")
            else:
                cursor.execute(f"DROP TRIGGER {quote('governance_financialentry_ledger_immutable')}")
        assert "governance_financialentry" not in ledger_guarded_tables()
        with connection.schema_editor() as editor:
            ensure_identity_triggers().code(apps, editor)
        assert ledger_guarded_tables() == set(LEDGER_TABLES)

        # Below the ledger migration, reversing later schema changes restores identity guards only.
        targets = [(app, migration) for app, migration in leaves if app != "governance"]
        MigrationExecutor(connection).migrate(
            [*targets, ("governance", "0092_alter_contractperformancereview_gross_amount")]
        )
        assert not ledger_guarded_tables()
        assert "governance_financialentry" in protected_tables()
    finally:
        MigrationExecutor(connection).migrate(leaves)
    assert ledger_guarded_tables() == set(LEDGER_TABLES)
