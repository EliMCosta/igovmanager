from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from core.models import Role
from governance.models import (
    Contract,
    ContractInstrument,
    FinancialEntry,
    IndicatorMeasurement,
    PerformanceIndicator,
    ReferenceValue,
    Supplier,
)
from tests.support.planning_helpers import plan_execution


@pytest.fixture
def contract_case(unit, user_factory):
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Contract integrity supplier")
    contract = Contract.objects.create(
        number="INTEGRITY-1", year=2026, object="Service", supplier=supplier, unit=unit
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=timezone.localdate(),
        end_date=timezone.localdate() + timedelta(days=90),
        value=Decimal("1000"),
    )
    contract.refresh_from_db()
    return actor, supplier, contract


def financial_entry(contract, entry_type, amount, reference, **kwargs):
    return FinancialEntry.objects.create(
        contract=contract,
        entry_type=entry_type,
        amount=Decimal(amount),
        reference=reference,
        **{"occurred_on": timezone.localdate(), "fiscal_year": timezone.localdate().year, **kwargs},
    )


@pytest.fixture
def measured_contract(contract_case):
    actor, supplier, contract = contract_case
    indicator = PerformanceIndicator.objects.create(
        code="IMR-INTEGRITY",
        name="Availability",
        description="Measured availability",
        unit=contract.unit,
        contract=contract,
        owner=actor,
        management_level="OPERATIONAL",
        nature="INPUT",
        unit_of_measure=ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT"),
        direction="AT_LEAST",
        target_value=Decimal("99"),
        periodicity="MONTHLY",
        calculation_method="Measurement",
        weight=Decimal("100"),
    )
    plan_execution(indicator=indicator)
    today = timezone.localdate()
    current = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=today.replace(day=1),
        period_end=today,
        actual_value=Decimal("80"),
        measured_by=actor,
        state="APPROVED",
        approved_by=actor,
    )
    previous_end = today.replace(day=1) - timedelta(days=1)
    previous = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=previous_end.replace(day=1),
        period_end=previous_end,
        actual_value=Decimal("90"),
        measured_by=actor,
        state="APPROVED",
        approved_by=actor,
    )
    return actor, contract, current, previous


def concurrently(count, action):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locking required")
    barrier = Barrier(count)

    def run(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return action(index)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def month_period(day):
    """Monitoring period covering the calendar month of ``day``."""
    start = day.replace(day=1)
    return {
        "period_start": start,
        "period_end": (start + timedelta(days=32)).replace(day=1) - timedelta(days=1),
    }
