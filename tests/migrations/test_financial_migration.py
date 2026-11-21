"""The budget-exception column preserves historical rows and ledger/identifier guards."""

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

pytestmark = [pytest.mark.migration, pytest.mark.slow]


@pytest.mark.django_db(transaction=True)
def test_budget_exception_migration_forward_and_reverse():
    before = [("governance", "0007_initial_partial_and_contextual_coverage")]
    after = [("governance", "0008_financial_budget_exception")]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        unit = old.get_model("core", "OrganizationUnit").objects.create(code="MIG", name="Migration test")
        supplier = old.get_model("governance", "Supplier").objects.create(legal_name="Migration test")
        contract = old.get_model("governance", "Contract").objects.create(
            number="MIG", unit=unit, supplier=supplier, object="Historical"
        )
        Entry = old.get_model("governance", "FinancialEntry")
        row = Entry.objects.create(
            contract=contract,
            entry_type="COMMITMENT",
            reference="OLD",
            amount=10,
            fiscal_year=2026,
            occurred_on="2026-01-01",
        )
        key = row.pk
        for target in [after, before, after]:
            executor = MigrationExecutor(connection)
            executor.migrate(target)
            model = executor.loader.project_state(target).apps.get_model("governance", "FinancialEntry")
            with connection.cursor() as cursor:
                if connection.vendor == "postgresql":
                    cursor.execute(
                        "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid WHERE c.relname=%s AND NOT t.tgisinternal",
                        [model._meta.db_table],
                    )
                    expected = {"govtic_identity_immutable", "govtic_ledger_guard"}
                else:
                    cursor.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=%s",
                        [model._meta.db_table],
                    )
                    expected = {
                        model._meta.db_table + "_identity_immutable",
                        model._meta.db_table + "_ledger_immutable",
                    }
                assert expected <= {r[0] for r in cursor.fetchall()}
            row = model.objects.get(pk=key)
            assert row.amount == 10
            if target == after:
                assert row.budget_exception_reason == ""
            with pytest.raises(IntegrityError), transaction.atomic():
                model.objects.filter(pk=key).update(amount=11)
            model.objects.filter(pk=key).update(notes="Clarified historical record")
            if target == after:
                with pytest.raises(IntegrityError), transaction.atomic():
                    model.objects.filter(pk=key).update(budget_exception_reason="Rewritten")
    finally:
        MigrationExecutor(connection).migrate(latest)
