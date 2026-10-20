from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.models import (
    Contract,
    ContractInstrument,
    ContractObligation,
    InstrumentType,
    ReferenceValue,
    Supplier,
)

pytestmark = pytest.mark.django_db


def _obligation(unit, code="QUARTERLY", due_date=date(2026, 3, 31), **kwargs):
    frequency, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code=code, defaults={"label": code}
    )
    contract = Contract.objects.filter(number="1", year=2026).first() or Contract.objects.create(
        number="1", year=2026, object="Obj", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    return ContractObligation.objects.create(
        contract=contract,
        title="Guarantee renewal",
        description="Renew the performance guarantee",
        frequency=frequency,
        due_date=due_date,
        **kwargs,
    )


def test_fulfilling_a_recurring_obligation_schedules_the_next_one(unit):
    obligation = _obligation(unit)
    obligation.status = "COMPLIANT"
    with pytest.raises(ValidationError):
        obligation.full_clean()
    obligation.evidence_url = "https://docs.example/guarantee.pdf"
    obligation.full_clean()
    obligation.save()
    obligation.save()
    nxt = ContractObligation.objects.get(previous_occurrence=obligation)
    assert (nxt.due_date, nxt.status, nxt.title) == (date(2026, 6, 30), "PENDING", "Guarantee renewal")


def test_one_off_obligation_does_not_recur_and_waiver_needs_a_reason(unit):
    obligation = _obligation(unit, code="ONCE")
    obligation.status = "WAIVED"
    with pytest.raises(ValidationError):
        obligation.full_clean()
    obligation.notes = "Replaced by insurance"
    obligation.full_clean()
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://docs.example/x.pdf"
    obligation.save()
    assert not ContractObligation.objects.filter(previous_occurrence=obligation).exists()


def test_month_end_duties_stay_at_month_end_and_undoing_withdraws_the_next(unit):
    obligation = _obligation(unit, evidence_url="https://docs.example/g.pdf")
    dates = []
    current = obligation
    for _ in range(3):
        current.status = "COMPLIANT"
        current.evidence_url = "https://docs.example/g.pdf"
        current.save()
        current = ContractObligation.objects.get(previous_occurrence=current)
        dates.append(current.due_date)
    assert dates == [date(2026, 6, 30), date(2026, 9, 30), date(2026, 12, 31)]


def test_undoing_a_fulfilment_withdraws_the_untouched_next_occurrence(unit):
    obligation = _obligation(unit)
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://docs.example/g.pdf"
    obligation.save()
    assert ContractObligation.objects.filter(previous_occurrence=obligation).exists()
    obligation.status = "PENDING"
    obligation.save()
    assert not ContractObligation.objects.filter(previous_occurrence=obligation).exists()


def _fulfil(obligation):
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://docs.example/x.pdf"
    obligation.save()
    return ContractObligation.objects.get(previous_occurrence=obligation)


@pytest.mark.parametrize(
    ("code", "first", "expected"),
    [
        ("MONTHLY", date(2027, 1, 28), [date(2027, 2, 28), date(2027, 3, 28), date(2027, 4, 28)]),
        ("MONTHLY", date(2026, 1, 30), [date(2026, 2, 28), date(2026, 3, 30), date(2026, 4, 30)]),
        ("MONTHLY", date(2027, 1, 29), [date(2027, 2, 28), date(2027, 3, 29), date(2027, 4, 29)]),
        ("MONTHLY", date(2027, 12, 29), [date(2028, 1, 29), date(2028, 2, 29), date(2028, 3, 29)]),
        ("MONTHLY", date(2026, 1, 31), [date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]),
        # A first occurrence at a month end stays at month end.
        ("QUARTERLY", date(2026, 4, 30), [date(2026, 7, 31), date(2026, 10, 31), date(2027, 1, 31)]),
        ("MONTHLY", date(2027, 2, 28), [date(2027, 3, 31), date(2027, 4, 30), date(2027, 5, 31)]),
        ("ANNUAL", date(2027, 2, 28), [date(2028, 2, 29), date(2029, 2, 28)]),
    ],
)
def test_recurrence_keeps_the_day_of_the_first_occurrence(unit, code, first, expected):
    current = _obligation(unit, code=code, due_date=first)
    dates = []
    for _ in expected:
        current = _fulfil(current)
        dates.append(current.due_date)
    assert dates == expected


def test_recurring_obligation_requires_a_deadline(unit):
    obligation = _obligation(unit)
    obligation.due_date = None
    with pytest.raises(ValidationError) as refused:
        obligation.full_clean()
    assert "due_date" in refused.value.message_dict
    one_off = _obligation(unit, code="ONCE")
    one_off.due_date = None
    one_off.full_clean()


def test_fulfilled_obligation_keeps_its_evidence_and_a_waived_one_its_reason(unit):
    obligation = _obligation(unit, evidence_url="https://docs.example/g.pdf", status="COMPLIANT")
    obligation.evidence_url = ""
    with pytest.raises(ValidationError) as refused:
        obligation.full_clean()
    assert "evidence_url" in refused.value.message_dict
    waived = _obligation(unit, code="ONCE", status="WAIVED", notes="Replaced by insurance")
    waived.notes = " "
    with pytest.raises(ValidationError) as refused:
        waived.full_clean()
    assert "notes" in refused.value.message_dict
    waived.notes = "Waived for another reason"
    waived.full_clean()


def test_legacy_fulfilled_obligation_without_evidence_stays_editable(unit):
    obligation = _obligation(unit, code="ONCE")
    ContractObligation.objects.filter(pk=obligation.pk).update(status="COMPLIANT", evidence_url="")
    obligation.refresh_from_db()
    obligation.title = "Renamed"
    obligation.full_clean()


def test_extending_the_term_resumes_a_series_cut_by_the_end_of_the_contract(unit):
    today = timezone.localdate()
    obligation = _obligation(unit, code="MONTHLY", due_date=today + timedelta(days=10))
    contract = obligation.contract
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=20),
        value=Decimal("10"),
    )
    obligation.refresh_from_db()
    obligation.status = "COMPLIANT"
    obligation.evidence_url = "https://docs.example/x.pdf"
    obligation.save()
    assert not ContractObligation.objects.filter(previous_occurrence=obligation).exists()
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=today,
        end_date=today + timedelta(days=400),
        value=Decimal("20"),
    )
    resumed = ContractObligation.objects.get(previous_occurrence=obligation)
    assert (resumed.status, resumed.due_date) == ("PENDING", obligation.next_due_date())
    assert ContractObligation.objects.filter(contract=contract).count() == 2


def test_extending_the_term_does_not_recreate_a_deleted_or_never_created_successor(unit):
    today = timezone.localdate()
    obligation = _obligation(unit, code="MONTHLY", due_date=today - timedelta(days=60))
    contract = obligation.contract
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=20),
        value=Decimal("10"),
    )
    obligation.refresh_from_db()
    successor = _fulfil(obligation)
    successor.delete()
    legacy = _obligation(unit, code="ONCE", due_date=today - timedelta(days=90))
    ContractObligation.objects.filter(pk=legacy.pk).update(
        status="COMPLIANT", evidence_url="https://docs.example/x.pdf", frequency=obligation.frequency
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=today,
        end_date=today + timedelta(days=400),
        value=Decimal("20"),
    )
    assert ContractObligation.objects.filter(contract=contract).count() == 2
    assert not ContractObligation.objects.filter(previous_occurrence__in=[obligation, legacy]).exists()


@pytest.mark.locale("en")
def test_a_deadline_past_the_year_2200_is_refused_before_the_next_is_scheduled(unit, client, user_factory):
    """G23: marking a monthly duty due in 9999 compliant overflowed its next deadline (500)."""
    from core.models import Role

    obligation = _obligation(unit, code="MONTHLY", due_date=date(9999, 12, 15))
    client.force_login(user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit))
    response = client.patch(
        f"/api/v1/portfolio/contracts/obligations/{obligation.pk}/",
        {"status": "COMPLIANT", "evidence_url": "https://example.org/proof"},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"]["detail"]["due_date"] == ["Enter a date up to the year 2200."]
    assert not ContractObligation.objects.filter(previous_occurrence=obligation).exists()
