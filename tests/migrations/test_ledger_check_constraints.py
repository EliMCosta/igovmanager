from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("governance", "0100_source_text_verbose_names")]


def test_ledger_constraints_upgrade_fixes_out_of_range_years_and_refuses_other_bad_rows():
    """S02-21: a legacy year becomes the year of the entry's date (a reversal's, its original's); an amount
    the constraints refuse cannot be guessed, so the upgrade stops and names it."""
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(BEFORE)
        apps = executor.loader.project_state(BEFORE).apps
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="LEDGER", name="Ledger")
        supplier = apps.get_model("governance", "Supplier").objects.create(legal_name="Legacy supplier")
        contract = apps.get_model("governance", "Contract").objects.create(
            number="LEDGER", year=2026, supplier=supplier, unit=unit, object="Service"
        )
        entries = apps.get_model("governance", "FinancialEntry").objects

        def entry(reference, **values):
            values = {
                "entry_type": "COMMITMENT",
                "amount": Decimal("100"),
                "occurred_on": date(2026, 3, 1),
                **values,
            }
            return entries.create(contract=contract, reference=reference, **values)

        original = entry("NE-0", fiscal_year=0)
        entry(
            "NE-0-R",
            entry_type="REVERSAL",
            amount=Decimal("10"),
            fiscal_year=0,
            occurred_on=date(2027, 1, 5),
            reversal_of=original,
        )
        entry("NE-1", fiscal_year=2025)
        negative = entry("NE-2", fiscal_year=2026, amount=Decimal("-5"))

        with pytest.raises(RuntimeError, match=f"{negative.pk}"):
            MigrationExecutor(connection).migrate(leaves)
        assert entries.get(pk=original.pk).fiscal_year == 0  # rolled back with the failed upgrade
        entries.filter(pk=negative.pk).delete()

        MigrationExecutor(connection).migrate(leaves)
        years = dict(
            apps.get_model("governance", "FinancialEntry").objects.values_list("reference", "fiscal_year")
        )
        assert years == {"NE-0": 2026, "NE-0-R": 2026, "NE-1": 2025}
    finally:
        MigrationExecutor(connection).migrate(leaves)
