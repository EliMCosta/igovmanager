from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.models import Role
from governance.models import IndicatorMeasurement, ReferenceValue
from governance.service_management_models import ServiceAgreement, ServiceObservation
from tests.support.unit_scope import indicator_at


@pytest.mark.django_db(transaction=True)
def test_observation_upgrade_and_reverse_preserve_rows_and_identity_guards(user_factory, unit):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    ReferenceValue.objects.get_or_create(kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"})
    indicator = indicator_at(unit, actor)
    start = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    agreement = ServiceAgreement.objects.create(
        title="Migration agreement",
        unit=unit,
        owner=actor,
        service=indicator.service,
        indicator=indicator,
        audience="Public",
        valid_from=start.date(),
        valid_until=start.date(),
        calendar="24x7",
        availability_target=Decimal("99.5"),
        response_minutes=30,
        resolution_minutes=120,
    )
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=start.date(),
        period_end=start.date(),
        actual_value=Decimal("100"),
        measured_by=actor,
    )
    values = dict(
        title="Source interval",
        unit=unit,
        owner=actor,
        agreement=agreement,
        source="monitor",
        period_start=start,
        period_end=start + timedelta(hours=1),
        method="Probe",
        evidence="Evidence",
        quality="COMPLETE",
        availability=Decimal("100"),
        response_minutes=1,
        resolution_minutes=1,
        measurement=measurement,
        digest="a" * 64,
    )
    observation = ServiceObservation.objects.create(external_id="first", **values)
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps.get_model("governance", "ServiceObservation")

    try:
        for target in (
            "0017_indicator_system_source",
            "0018_service_observation_measurements",
            "0017_indicator_system_source",
            "0018_service_observation_measurements",
        ):
            model = migrate(target)
            assert model.objects.get(pk=observation.pk).measurement_id == measurement.pk
            with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
                model.objects.filter(pk=observation.pk).update(id=uuid4())
        ServiceObservation.objects.create(external_id="second", **values)
        assert measurement.service_observations.count() == 2
    finally:
        MigrationExecutor(connection).migrate(leaves)
