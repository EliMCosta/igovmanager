from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance.models import (
    Contract,
    ContractInstrument,
    InstitutionalPage,
    InstrumentType,
    PublicationState,
    Supplier,
)
from governance.services.publication import approve, prepare_draft, submit_for_review


@pytest.fixture
def contract(unit):
    supplier = Supplier.objects.create(legal_name="Empresa Pública", cnpj="11222333000181")
    contract = Contract.objects.create(
        number="42",
        year=2026,
        object="Operação de infraestrutura",
        supplier=supplier,
        unit=unit,
        procurement_process="SEI-RESTRITO-123",
        payment_process="SEI-PAGAMENTO-456",
        notes="SEGREDO INTERNO",
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        start_date=timezone.localdate(),
        end_date=timezone.localdate() + timedelta(days=180),
        value=Decimal("1000.00"),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.django_db
def test_editor_cannot_approve_own_draft_and_snapshot_is_whitelisted(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    RoleAssignment.objects.create(user=editor, role=Role.PUBLISHER, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor)
    with pytest.raises(ValidationError):
        approve(publication, editor)
    snapshot = approve(publication, publisher)
    assert set(snapshot.payload) == {
        "number",
        "object",
        "supplier",
        "supplier_cnpj",
        "start_date",
        "end_date",
        "current_value",
        "status",
        "renewal_state",
    }
    assert "SEI-RESTRITO" not in str(snapshot.payload)
    with pytest.raises(ValidationError):
        snapshot.delete()


@pytest.mark.django_db
def test_old_snapshot_remains_public_while_new_draft_is_reviewed(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor)
    approve(publication, publisher)
    url = publication.get_absolute_url()
    original = client.get(url)
    assert original.status_code == 200
    assert b"SEI-RESTRITO" not in original.content
    contract.object = "Objeto operacional alterado"
    contract.save()
    publication = prepare_draft(contract, editor)
    publication.refresh_from_db()
    assert publication.state == PublicationState.DRAFT
    still_public = client.get(url)
    assert b"Objeto operacional alterado" not in still_public.content
    assert still_public["Cache-Control"].startswith("public")
    client.force_login(editor)
    private = client.get(url)
    assert private["Cache-Control"] == "private, no-store"


@pytest.mark.django_db
def test_public_contract_csv_contains_only_snapshot_data(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor)
    approve(publication, publisher)
    response = client.get(reverse("public:contracts-csv"))
    text = response.content.decode("utf-8-sig")
    assert response.status_code == 200
    assert "42/2026" in text
    assert "SEI-RESTRITO" not in text
    assert "SEGREDO INTERNO" not in text


@pytest.mark.django_db
def test_institutional_page_uses_same_approval_flow(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(
        title="Estrutura de governança",
        slug="estrutura",
        summary="Como as decisões são tomadas.",
        body="Conteúdo institucional aprovado.",
    )
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor)
    approve(publication, publisher)
    response = client.get("/governanca/estrutura/")
    assert response.status_code == 200
    assert "Conteúdo institucional aprovado" in response.content.decode()


@pytest.mark.django_db
def test_publisher_from_another_unit_cannot_approve(contract, unit, other_unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    wrong_publisher = user_factory(role=Role.PUBLISHER, unit=other_unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor)
    with pytest.raises(PermissionDenied):
        approve(publication, wrong_publisher)
