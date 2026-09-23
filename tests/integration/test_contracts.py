from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import BackgroundJob, Notification
from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractStatus,
    GovernanceSettings,
    InstrumentType,
    RenewalState,
)
from governance.services.contracts import dashboard_summary, schedule_renewal_alerts
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier

contract = _fixture_contract


@pytest.mark.django_db
def test_current_value_uses_latest_instrument_and_validity_uses_latest_addendum(contract):
    today = timezone.localdate()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today - timedelta(days=365),
        end_date=today + timedelta(days=30),
        value=Decimal("100.00"),
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=4,
        start_date=today - timedelta(days=60),
        end_date=today + timedelta(days=500),
        value=Decimal("200.00"),
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.APOSTILLE,
        sequence=1,
        start_date=today - timedelta(days=10),
        end_date=today + timedelta(days=400),
        value=Decimal("250.00"),
    )
    contract.refresh_from_db()
    assert contract.current_value == Decimal("250.00")
    assert contract.current_end_date == today + timedelta(days=500)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("days", "status", "expected"),
    [
        (-1, ContractStatus.NORMAL, RenewalState.EXPIRED),
        (30, ContractStatus.NORMAL, RenewalState.URGENT),
        (150, ContractStatus.NORMAL, RenewalState.START),
        (300, ContractStatus.NORMAL, RenewalState.ON_TRACK),
        (30, ContractStatus.RENEWING, RenewalState.RENEWING),
        (30, ContractStatus.NEW_PROCUREMENT, RenewalState.RENEWING),
        (30, ContractStatus.WILL_NOT_RENEW, RenewalState.NO_RENEWAL),
    ],
)
def test_renewal_rules(contract, days, status, expected):
    GovernanceSettings.objects.update_or_create(
        singleton=1, defaults={"start_renewal_days": 180, "urgent_renewal_days": 120}
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=days)
    contract.status = status
    contract.save(update_fields=["current_end_date", "status", "updated_at"])
    assert contract.renewal_state == expected


@pytest.mark.django_db
def test_alerts_are_deduplicated_and_enqueued(contract, user_factory, unit):
    manager = user_factory(role=None)
    manager.email = "manager@example.gov.br"
    manager.save()
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Gestora",
        user=manager,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=90)
    contract.current_value = Decimal("500.00")
    contract.save(update_fields=["current_end_date", "current_value", "updated_at"])
    assert schedule_renewal_alerts()["created"] == 1
    assert schedule_renewal_alerts()["created"] == 0
    assert BackgroundJob.objects.filter(job_type="notification.email").count() == 1


@pytest.mark.django_db
def test_dashboard_annotation_treats_new_procurement_as_renewing(contract):
    from governance.services.attention import _with_contract_renewal_state

    contract.current_end_date = timezone.localdate() + timedelta(days=300)
    contract.status = ContractStatus.NEW_PROCUREMENT
    contract.save(update_fields=["current_end_date", "status", "updated_at"])
    settings = GovernanceSettings.load()

    annotated = _with_contract_renewal_state(
        Contract.objects.filter(pk=contract.pk), today=timezone.localdate(), settings=settings
    ).get()

    assert annotated._dashboard_renewal_state == RenewalState.RENEWING


@pytest.mark.django_db
def test_alerts_reach_substitute_inspector(contract, user_factory):
    substitute = user_factory(role=None)
    substitute.email = "substituto@example.gov.br"
    substitute.save()
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
        name="Fiscal substituto",
        user=substitute,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=90)
    contract.current_value = Decimal("500.00")
    contract.save(update_fields=["current_end_date", "current_value", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 1
    assert Notification.objects.filter(recipient=substitute).exists()


@pytest.mark.django_db
def test_alerts_catch_up_after_a_missed_milestone(contract, user_factory):
    manager = user_factory(role=None)
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Gestora",
        user=manager,
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=88)
    contract.save(update_fields=["current_end_date", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 1
    assert schedule_renewal_alerts()["created"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize("status", [ContractStatus.CLOSED, ContractStatus.WILL_NOT_RENEW])
def test_alerts_skip_contracts_without_renewal(contract, user_factory, status):
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.MANAGER,
        name="Gestora",
        user=user_factory(role=None),
    )
    contract.current_end_date = timezone.localdate() + timedelta(days=30)
    contract.status = status
    contract.save(update_fields=["current_end_date", "status", "updated_at"])

    assert schedule_renewal_alerts()["created"] == 0


@pytest.mark.django_db
def test_moving_instrument_recalculates_previous_contract(contract):
    other = Contract.objects.create(
        number="11", year=2026, object="Outro", supplier=contract.supplier, unit=contract.unit
    )
    end_date = timezone.localdate() + timedelta(days=30)
    instrument = ContractInstrument.objects.create(
        contract=contract, instrument_type=InstrumentType.ORIGINAL, value=Decimal("100.00"), end_date=end_date
    )
    instrument.contract = other
    instrument.save()

    contract.refresh_from_db()
    other.refresh_from_db()
    assert (contract.current_value, contract.current_end_date) == (None, None)
    assert (other.current_value, other.current_end_date) == (Decimal("100.00"), end_date)


@pytest.mark.django_db
def test_empty_scoped_dashboard_does_not_fall_back_to_all_contracts(contract):
    empty = Contract.objects.none()
    assert dashboard_summary(empty)["count"] == 0
