from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)


def test_monthly_reviews_become_periodic_monitoring_over_the_month_and_back():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        apps = migrate("0043_contract_final_report")
        actor = apps.get_model("auth", "User").objects.create(username="monitoring-upgrade")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="MONITOR", name="Monitor")
        supplier = apps.get_model("governance", "Supplier").objects.create(legal_name="Monitoring supplier")
        contract = apps.get_model("governance", "Contract").objects.create(
            number="MONITOR", year=2026, supplier=supplier, unit=unit, object="Service"
        )
        for month in (date(2026, 2, 1), date(2026, 12, 1)):
            apps.get_model("governance", "ContractPerformanceReview").objects.create(
                contract=contract,
                reference_month=month,
                prepared_by=actor,
                summary="Legacy",
                gross_amount=Decimal("100"),
                recommendation="ACCEPT",
            )

        apps = migrate("0044_execution_monitoring_period")
        Review = apps.get_model("governance", "ContractPerformanceReview")
        assert sorted(Review.objects.values_list("kind", "period_start", "period_end")) == [
            ("PERIODIC", date(2026, 2, 1), date(2026, 2, 28)),
            ("PERIODIC", date(2026, 12, 1), date(2026, 12, 31)),
        ]

        apps = migrate("0043_contract_final_report")
        assert sorted(
            apps.get_model("governance", "ContractPerformanceReview").objects.values_list(
                "reference_month", flat=True
            )
        ) == [date(2026, 2, 1), date(2026, 12, 1)]
    finally:
        MigrationExecutor(connection).migrate(leaves)
