import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

LEGACY = {
    "NORMAL": ("NORMAL", "UNDECIDED"),
    "RENEWING": ("NORMAL", "RENEW"),
    "NEW_PROCUREMENT": ("NORMAL", "NEW_PROCUREMENT"),
    "WILL_NOT_RENEW": ("NORMAL", "WILL_NOT_RENEW"),
    "SUSPENDED": ("SUSPENDED", "UNDECIDED"),
    "CLOSED": ("CLOSED", "UNDECIDED"),
}


def test_legacy_renewal_statuses_split_into_lifecycle_and_decision_and_back():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        apps = migrate("0041_contract_integrity")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="SPLIT", name="Split")
        supplier = apps.get_model("governance", "Supplier").objects.create(legal_name="Split supplier")
        Contract = apps.get_model("governance", "Contract")
        for status in LEGACY:
            Contract.objects.create(
                number=status, year=2026, supplier=supplier, unit=unit, object="Service", status=status
            )

        apps = migrate("0042_contract_renewal_decision")
        rows = dict(
            (number, (status, decision))
            for number, status, decision in apps.get_model("governance", "Contract").objects.values_list(
                "number", "status", "renewal_decision"
            )
        )
        assert rows == LEGACY

        apps = migrate("0041_contract_integrity")
        assert dict(apps.get_model("governance", "Contract").objects.values_list("number", "status")) == {
            status: status for status in LEGACY
        }
    finally:
        MigrationExecutor(connection).migrate(leaves)
