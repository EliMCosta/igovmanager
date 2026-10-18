from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.forms import ContractForm, SupplierForm
from governance.models import Contract, Supplier

pytestmark = pytest.mark.django_db


def _blocked(**kwargs):
    supplier = Supplier.objects.create(
        legal_name="Blocked Ltd",
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Fraud",
        sanction_reference="PROC-1",
    )
    # An end date that has passed since the block was recorded cannot be entered on a new block.
    Supplier.objects.filter(pk=supplier.pk).update(**kwargs)
    supplier.refresh_from_db()
    return supplier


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
        sanction_reference="PROC-1",
    )
    content = b"number;year;supplier_name;tax_id;tax_country;object;unit\n7;2026;Blocked Co;11222333000181;BR;Obj;TIC\n"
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
        {
            "legal_name": "S",
            "status": "BLOCKED",
            "sanction": "FINE",
            "sanction_reason": "Late",
            "sanction_reference": "PROC-1",
        },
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


def test_import_confirms_a_row_of_a_legacy_block_without_a_basis(unit, user_factory):
    from core.models import Role
    from governance.models import ImportStatus
    from governance.services.imports import confirm_import, stage_csv

    supplier = Supplier.objects.create(legal_name="Legacy Co", tax_id="11222333000181", tax_country="BR")
    contract = Contract.objects.create(number="7", year=2026, object="Obj", supplier=supplier, unit=unit)
    # A block recorded before the sanction fields existed, or by a sync: valid until edited.
    Supplier.objects.filter(pk=supplier.pk).update(status="BLOCKED")
    admin = user_factory(role=Role.ADMIN)
    header = b"number;year;supplier_name;tax_id;tax_country;object;unit\n"
    batch = stage_csv(header + b"7;2026;Legacy Co;11222333000181;BR;Obj changed;TIC\n", "legacy.csv", admin)
    assert confirm_import(batch).status == ImportStatus.COMPLETED
    contract.refresh_from_db()
    assert contract.object == "Obj changed"
    # Renaming the supplier edits it, so its block needs the basis: the batch fails with the line.
    batch = stage_csv(header + b"7;2026;Legacy Corp;11222333000181;BR;Obj;TIC\n", "renamed.csv", admin)
    batch = confirm_import(batch)
    assert batch.status == ImportStatus.FAILED
    assert batch.error == "Line 2: A block needs its legal basis. Explain the reason for the block."
    contract.refresh_from_db()
    assert contract.object == "Obj changed"


def test_supplier_refuses_a_tax_identifier_another_supplier_records_with_other_punctuation():
    Supplier.objects.create(legal_name="Acme Ltd", tax_id="11.222.333/0001-81", tax_country="BR")
    with pytest.raises(ValidationError) as refused:
        Supplier.objects.create(legal_name="Acme again", tax_id="11222333000181", tax_country="BR")
    assert refused.value.message_dict == {"tax_id": ["Another supplier already records this tax identifier."]}
    # Another country may issue the same identifier.
    Supplier.objects.create(legal_name="Acme US", tax_id="11222333000181", tax_country="US")


def test_the_file_of_a_failed_import_can_be_sent_again_once_the_cause_is_fixed(unit, user_factory):
    from core.models import Role
    from governance.models import ImportStatus
    from governance.services.imports import confirm_import, stage_csv

    supplier = Supplier.objects.create(legal_name="Legacy Co", tax_id="11222333000181", tax_country="BR")
    Contract.objects.create(number="7", year=2026, object="Obj", supplier=supplier, unit=unit)
    Supplier.objects.filter(pk=supplier.pk).update(status="BLOCKED")
    admin = user_factory(role=Role.ADMIN)
    content = b"number;year;supplier_name;tax_id;tax_country;object;unit\n7;2026;Legacy Corp;11222333000181;BR;Obj;TIC\n"
    assert confirm_import(stage_csv(content, "renamed.csv", admin)).status == ImportStatus.FAILED
    supplier.refresh_from_db()
    supplier.sanction, supplier.sanction_reason, supplier.sanction_reference = (
        "BARRED",
        "Recorded basis",
        "P-1",
    )
    supplier.save()
    batch = stage_csv(content, "renamed-again.csv", admin)
    assert batch.rows.get().status != "INVALID"
    assert confirm_import(batch).status == ImportStatus.COMPLETED
    supplier.refresh_from_db()
    assert supplier.legal_name == "Legacy Corp"


@pytest.mark.locale("en")
def test_the_contract_model_refuses_a_blocked_supplier_on_a_new_contract_or_a_new_supplier(
    unit, user_factory
):
    from django.contrib import admin
    from django.test import RequestFactory

    from core.models import Role

    blocked = _blocked()
    message = "Blocked Ltd is blocked and cannot receive new contracts or awards."
    with pytest.raises(ValidationError) as refused:
        Contract(number="88", year=2026, object="Obj", supplier=blocked, unit=unit).full_clean()
    assert refused.value.message_dict["supplier"] == [message]
    # The admin form runs the model rule too.
    staff = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    request = RequestFactory().post("/")
    request.user = staff
    form = admin.site._registry[Contract].get_form(request)(
        {
            "number": "88",
            "year": "2026",
            "object": "Obj",
            "supplier": str(blocked.pk),
            "unit": str(unit.pk),
            "renewal_decision": "UNDECIDED",
            "phase": "EXECUTION",
            "status": "NORMAL",
        }
    )
    assert not form.is_valid() and form.errors["supplier"] == [message]
    free = Supplier.objects.create(legal_name="Free Ltd")
    contract = Contract.objects.create(number="89", year=2026, object="Obj", supplier=free, unit=unit)
    contract.supplier = blocked
    with pytest.raises(ValidationError) as refused:
        contract.full_clean()
    assert refused.value.message_dict["supplier"] == [message]
    # A contract keeps a supplier blocked after it was signed.
    Supplier.objects.filter(pk=free.pk).update(status="BLOCKED", sanction="BARRED", sanction_reason="Fraud")
    contract.refresh_from_db()
    contract.full_clean()


def test_a_new_block_needs_its_sanctioning_process_and_a_current_end_date():
    form = SupplierForm(
        {"legal_name": "X", "status": "BLOCKED", "sanction": "BARRED", "sanction_reason": "Fraud"}
    )
    assert not form.is_valid()
    assert set(form.errors) == {"sanction_reference"}
    form = SupplierForm(
        {
            "legal_name": "X",
            "status": "BLOCKED",
            "sanction": "BARRED",
            "sanction_reason": "Fraud",
            "sanction_reference": "PROC-1",
            "blocked_until": timezone.localdate() - timedelta(days=1),
        }
    )
    assert not form.is_valid()
    assert set(form.errors) == {"blocked_until"}
    # Blocking an existing supplier is a new block too.
    supplier = Supplier.objects.create(legal_name="Active Ltd")
    supplier.status, supplier.sanction, supplier.sanction_reason = "BLOCKED", "BARRED", "Fraud"
    with pytest.raises(ValidationError) as error:
        supplier.save()
    assert set(error.value.message_dict) == {"sanction_reference"}


def test_a_new_sanction_on_a_blocked_supplier_needs_its_sanctioning_process():
    supplier = _blocked()
    supplier.sanction, supplier.sanction_reference = "FINE", ""
    with pytest.raises(ValidationError) as error:
        supplier.save()
    assert set(error.value.message_dict) == {"sanction_reference"}


def test_an_existing_block_stays_valid_when_edited_for_other_fields():
    supplier = _blocked(blocked_until=timezone.localdate() - timedelta(days=1))
    Supplier.objects.filter(pk=supplier.pk).update(sanction_reference="")
    supplier.refresh_from_db()
    supplier.legal_name = "Renamed Ltd"
    supplier.save()
    supplier.refresh_from_db()
    assert supplier.legal_name == "Renamed Ltd" and supplier.status == "BLOCKED"


def test_supplier_api_exposes_whether_the_block_is_current_and_keeps_the_stored_status(client, user_factory):
    from core.models import Role

    expired = _blocked(blocked_until=timezone.localdate() - timedelta(days=1))
    current = Supplier.objects.create(
        legal_name="Current Ltd",
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Fraud",
        sanction_reference="PROC-2",
    )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    rows = {row["id"]: row for row in client.get("/api/v1/portfolio/suppliers/").json()["results"]}
    assert (rows[str(expired.pk)]["status"], rows[str(expired.pk)]["currently_blocked"]) == ("BLOCKED", False)
    assert (rows[str(current.pk)]["status"], rows[str(current.pk)]["currently_blocked"]) == ("BLOCKED", True)
    response = client.patch(
        f"/api/v1/portfolio/suppliers/{current.pk}/",
        {"currently_blocked": False},
        content_type="application/json",
    )
    assert response.status_code == 200
    current.refresh_from_db()
    assert current.is_blocked()


def test_supplier_list_does_not_call_a_finished_block_blocked(client, user_factory):
    from core.models import Role

    _blocked(blocked_until=timezone.localdate() - timedelta(days=1))
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    html = client.get("/manage/portfolio/suppliers/", {"status": "BLOCKED"}).content.decode()
    row = html.split("Blocked Ltd")[1].split("</tr>")[0]
    assert "Sanction period over" in row and ">Blocked<" not in row


def test_sanction_labels_cite_no_national_law():
    from governance.models import SupplierSanction

    assert [str(label) for label in SupplierSanction.labels[:4]] == [
        "Warning",
        "Fine",
        "Barred from bidding and contracting",
        "Declaration of unfitness",
    ]
    assert "Lei" not in SupplierSanction.__doc__ and "art." not in SupplierSanction.__doc__


def test_sanction_warning_keeps_its_own_translation():
    from django.utils import translation

    from governance.models import SupplierSanction

    with translation.override("pt-br"):
        assert str(SupplierSanction.WARNING.label) == "Advertência"


@pytest.mark.django_db
def test_tax_identifiers_compare_letters_of_any_script_but_not_punctuation():
    """A letter outside A-Z is part of the identifier: "ÄB12" is not "B12"."""
    from governance.models import Supplier
    from governance.models.contracts import tax_id_key

    stored = Supplier.objects.create(legal_name="Stored", tax_id="ÄB-12", tax_country="DE")
    Supplier.objects.create(legal_name="Other", tax_id="B12", tax_country="DE")
    assert tax_id_key("ÄB12") != tax_id_key("B12")
    assert list(Supplier.objects.same_tax_id("äb 12", "DE")) == [stored]
    assert list(Supplier.objects.same_tax_id("ÄB_12", "DE")) == [stored]
