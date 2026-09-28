from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.forms import ContractForm, SupplierForm
from governance.models import Contract, Supplier

pytestmark = pytest.mark.django_db


def _blocked(**kwargs):
    return Supplier.objects.create(
        legal_name="Blocked Ltd", status="BLOCKED", sanction="BARRED", sanction_reason="Fraud", **kwargs
    )


def test_block_needs_basis_and_reason():
    form = SupplierForm({"legal_name": "X", "status": "BLOCKED"})
    assert not form.is_valid()
    assert {"sanction", "sanction_reason"} <= set(form.errors)


def test_blocked_supplier_cannot_receive_a_new_contract_until_the_sanction_ends(unit):
    supplier = _blocked(blocked_until=timezone.localdate() + timedelta(days=30))
    with pytest.raises(ValidationError):
        supplier.ensure_can_contract()
    form = ContractForm(
        {
            "number": "9",
            "year": 2026,
            "supplier": supplier.pk,
            "object": "Obj",
            "unit": unit.pk,
            "status": "ACTIVE",
        }
    )
    assert not form.is_valid() and "supplier" in form.errors

    Supplier.objects.filter(pk=supplier.pk).update(blocked_until=timezone.localdate() - timedelta(days=1))
    supplier.refresh_from_db()
    supplier.ensure_can_contract()


def test_existing_contract_of_a_later_blocked_supplier_stays_editable(unit):
    supplier = Supplier.objects.create(legal_name="Later")
    contract = Contract.objects.create(number="1", year=2026, object="Obj", supplier=supplier, unit=unit)
    Supplier.objects.filter(pk=supplier.pk).update(status="BLOCKED", sanction="FINE", sanction_reason="Late")
    contract.refresh_from_db()
    form = ContractForm(instance=contract)
    data = {name: form.initial.get(name) for name in form.fields}
    bound = ContractForm({k: v for k, v in data.items() if v is not None}, instance=contract)
    bound.is_valid()
    assert "supplier" not in bound.errors
