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


def test_import_rejects_a_new_contract_for_a_blocked_supplier(unit, user_factory):
    from core.models import Role
    from governance.services.imports import stage_csv

    Supplier.objects.create(
        legal_name="Blocked Co",
        tax_id="11222333000181",
        tax_country="BR",
        status="BLOCKED",
        sanction="UNFIT",
        sanction_reason="Fraud",
    )
    content = (
        "number;year;supplier_name;tax_id;tax_country;object;unit\n7;2026;Blocked Co;11222333000181;BR;Obj;TIC\n"
    ).encode()
    batch = stage_csv(content, "blocked.csv", user_factory(role=Role.ADMIN))
    row = batch.rows.get()
    assert row.status == "INVALID"


def test_supplier_api_block_needs_a_basis(client, user_factory):
    from core.models import Role

    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    response = client.post(
        "/api/v1/portfolio/suppliers/",
        {"legal_name": "S", "status": "BLOCKED"},
        content_type="application/json",
    )
    assert response.status_code == 400
    response = client.post(
        "/api/v1/portfolio/suppliers/",
        {"legal_name": "S", "status": "BLOCKED", "sanction": "FINE", "sanction_reason": "Late"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content


def test_lifting_a_block_clears_the_sanction_and_expired_blocks_are_not_counted():
    supplier = _blocked(blocked_until=timezone.localdate() - timedelta(days=1))
    assert not Supplier.objects.currently_blocked().filter(pk=supplier.pk).exists()
    form = SupplierForm({"legal_name": "Blocked Ltd", "status": "ACTIVE"}, instance=supplier)
    assert form.is_valid(), form.errors
    saved = form.save()
    assert (saved.sanction, saved.sanction_reason, saved.blocked_until) == ("", "", None)
