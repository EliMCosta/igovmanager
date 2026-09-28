from datetime import date

import pytest
from django.core.exceptions import ValidationError

from governance.models import Contract, ContractObligation, ReferenceValue, Supplier

pytestmark = pytest.mark.django_db


def _obligation(unit, code="QUARTERLY", **kwargs):
    frequency, _ = ReferenceValue.objects.get_or_create(
        kind="OBLIGATION_FREQUENCY", code=code, defaults={"label": code}
    )
    contract = Contract.objects.create(
        number="1", year=2026, object="Obj", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    return ContractObligation.objects.create(
        contract=contract,
        title="Guarantee renewal",
        description="Renew the performance guarantee",
        frequency=frequency,
        due_date=date(2026, 3, 31),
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
