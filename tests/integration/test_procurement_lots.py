from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.forms.models import model_to_dict
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, Role, RoleAssignment
from governance import models as m
from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as items
from governance.services import planning_tactical
from governance.services import planning_value as value
from tests.support.acquisitions import private_media as _private_media
from tests.support.acquisitions import publish_rows, row
from tests.support.planning_value import english_messages as _english_messages
from tests.support.planning_value import investment, lot, procurement
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
private_media = _private_media
english_messages = _english_messages

pytestmark = pytest.mark.django_db
DAY = date(2026, 9, 16)


@pytest.fixture
def allocated(planning_case):
    manager, *_, action = planning_case
    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "lots", "name": "Lots", "nature": "GOODS"}
    )
    desk = publish_rows(manager, catalog, [row()]).acquisitioncatalogitem_set.get()
    planned = items.save_item(
        manager,
        AcquisitionItem(),
        {
            "action": action,
            "original_item": desk,
            "reference_date": DAY,
            "unit": "unit",
            "minimum_state": "NONE",
            "maximum_state": "DEFINED",
            "maximum_quantity": Decimal("10"),
        },
    )
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    return manager, record, record.lots.get(), planned, desk


def lot_item(actor, parent, desk, *sources, unit="unit"):
    return items.save_item(
        actor,
        AcquisitionItem(),
        {"lot": parent, "original_item": desk, "reference_date": DAY, "unit": unit, "sources": list(sources)},
    )


def test_lot_items_consolidate_planned_quantities(allocated, user_factory):
    manager, record, first, planned, desk = allocated
    item = lot_item(manager, first, desk, (planned, Decimal("6")))
    assert item.maximum_quantity == 6 and item.sources.get().source == planned
    second = lot(manager, record, 2)
    with pytest.raises(ValidationError, match="exceed the planned maximum"):
        lot_item(manager, second, desk, (planned, Decimal("5")))
    with pytest.raises(ValidationError, match="same current classification and unit"):
        lot_item(manager, second, desk, (planned, Decimal("1")), unit="box")
    with pytest.raises(ValidationError, match="at least one planned item"):
        lot_item(manager, second, desk)
    with pytest.raises((PermissionDenied, ObjectDoesNotExist)):
        lot_item(user_factory(role=None), second, desk, (planned, Decimal("1")))
    with pytest.raises(ValidationError, match="same current classification and unit"):
        items.save_item(manager, item, {"unit": "box"})
    m.ProcurementLot.objects.filter(pk=first.pk).update(state="FAILED")
    assert lot_item(manager, second, desk, (planned, Decimal("5"))).maximum_quantity == 5
    value.save_record(manager, record, {"state": "SELECTION"})
    with pytest.raises(ValidationError, match="before supplier selection"):
        items.save_item(manager, item, {"description": "Changed after publication"})


def test_lot_item_form_lists_allocated_planned_items(allocated, client):
    manager, _, first, planned, desk = allocated
    client.force_login(manager)
    url = reverse("management:acquisition-item-edit") + f"?lot={first.pk}&select={desk.pk}"
    response = client.get(url)
    assert response.status_code == 200 and [c.pk for c in response.context["candidates"]] == [planned.pk]
    response = client.post(
        url,
        {
            "reference_date": "2026-09-16",
            "unit": "unit",
            "minimum_state": "NONE",
            "amount_state": "NONE",
            f"source_{planned.pk}": "4",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    created = first.acquisition_items.get()
    assert created.maximum_quantity == 4
    detail = client.get(reverse("management:acquisition-item-detail", args=[created.pk]))
    assert detail.status_code == 200
    lot_items = reverse("management:acquisition-items") + f"?lot={first.pk}"
    assert detail.context["list_url"] == lot_items
    listing = client.get(lot_items)
    assert listing.status_code == 200
    lot_url = reverse("management:planning-value-detail", args=["lots", first.pk])
    assert listing.context["parent_url"] == lot_url
    # The lot page and the lot form lead back to the procurement they belong to.
    procurement_url = reverse("management:planning-value-detail", args=["procurements", first.procurement_id])
    assert client.get(lot_url).context["back_url"] == procurement_url
    create_lot = (
        reverse("management:planning-value-create", args=["lots"]) + f"?procurement={first.procurement_id}"
    )
    assert client.get(create_lot).context["cancel_url"] == procurement_url
    assert client.get(f"/api/v1/portfolio/acquisition-items/{created.pk}/").json()["lot"] == str(first.pk)


@pytest.mark.parametrize("manual", [False, True])
def test_lot_items_remain_editable_after_catalog_publication(allocated, client, manual):
    manager, _, first, planned, desk = allocated
    item = lot_item(manager, first, desk, (planned, Decimal("4")))
    version = publish_rows(
        manager, desk.version.catalog, [row(name="Revised desk" if manual else "Desk", group="02")]
    )
    current = version.acquisitioncatalogitem_set.get()
    if manual:
        with pytest.raises(ValidationError, match="same current classification"):
            items.save_item(manager, item, {"sources": [(planned, Decimal("5"))]})
        items.resolve(manager, version, [planned.pk, item.pk], current, "Equivalent replacement")
    assert all(record.current_item == current for record in items.attach_current([planned, item]))

    client.force_login(manager)
    url = reverse("management:acquisition-item-edit", args=[item.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert [(c.pk, c.consolidated) for c in response.context["candidates"]] == [(planned.pk, Decimal("4"))]
    response = client.post(
        url,
        {
            "reference_date": DAY,
            "unit": "unit",
            "minimum_state": "NONE",
            "amount_state": "NONE",
            f"source_{planned.pk}": "5",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    item.refresh_from_db()
    assert item.maximum_quantity == item.sources.get().quantity == 5
    assert item.original_item_id == desk.pk

    response = client.patch(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/",
        {"sources": [{"source": str(planned.pk), "quantity": "6"}]},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    item.refresh_from_db()
    assert item.maximum_quantity == item.sources.get().quantity == 6
    assert item.original_item_id == desk.pk


def contract(unit, number):
    supplier, _ = m.Supplier.objects.get_or_create(
        tax_id="11222333000181", defaults={"legal_name": "Supplier", "tax_country": "BR"}
    )
    return m.Contract.objects.create(number=number, year=2026, object="Lots", supplier=supplier, unit=unit)


def test_awarded_contract_keeps_its_unit_and_supplier(allocated, unit, other_unit):
    _, _, first, *_ = allocated
    resulting = contract(unit, "frozen")
    other = m.Supplier.objects.create(legal_name="Another supplier")
    resulting.unit = other_unit
    resulting.full_clean()  # no lot yet
    resulting.unit = unit
    m.ProcurementLot.objects.filter(pk=first.pk).update(state="AWARDED", contract=resulting)
    resulting.unit = other_unit
    with pytest.raises(ValidationError, match="Move or close the linked records"):
        resulting.full_clean()
    resulting.unit, resulting.supplier = unit, other
    with pytest.raises(ValidationError, match="supplier cannot change"):
        resulting.full_clean()


@pytest.mark.parametrize("signed", [False, True])
def test_awarded_contract_can_be_completed_and_reopened_in_form(allocated, unit, client, signed):
    manager, _, first, *_ = allocated
    resulting = contract(unit, "phase")
    m.ProcurementLot.objects.filter(pk=first.pk).update(state="AWARDED", contract=resulting)
    if signed:
        m.ContractInstrument.objects.create(
            contract=resulting,
            instrument_type="ORIGINAL",
            signed_at=DAY,
            start_date=DAY,
            end_date=DAY + timedelta(days=365),
        )
    resulting.recalculate()
    derived = "EXECUTION" if signed else "PROCUREMENT"
    assert resulting.phase == derived
    RoleAssignment.objects.create(user=manager, role_id=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(manager)
    url = reverse("management:contract-edit", args=[resulting.pk])
    response = client.get(url)
    phase = response.context["form"].fields["phase"]
    assert not phase.disabled
    # Closing is an explicit action now (see below), not a plain field edit.
    assert {code for code, _ in phase.choices} == {derived}

    form_data = {name: val if val is not None else "" for name, val in model_to_dict(resulting).items()}
    response = client.post(url, {**form_data, "status": "CLOSED", "phase": "CLOSED"})
    assert response.status_code == 200
    assert "status" in response.context["form"].errors
    resulting.refresh_from_db()
    assert resulting.status != "CLOSED"

    response = client.post(url, {**form_data, "phase": "PLANNING"})
    assert response.status_code == 200 and "phase" in response.context["form"].errors
    resulting.refresh_from_db()
    assert resulting.phase == derived

    close_url = reverse("management:contract-close", args=[resulting.pk])
    response = client.post(
        close_url,
        {"reason": "Contract fulfilled", "final_objectives": "Delivered.", "final_lessons_learned": "None."},
    )
    assert response.status_code == 302
    resulting.refresh_from_db()
    assert (resulting.status, resulting.active, resulting.phase) == ("CLOSED", False, "CLOSED")
    resulting.recalculate()
    assert resulting.phase == "CLOSED"

    reopen_url = reverse("management:contract-reopen", args=[resulting.pk])
    response = client.post(reopen_url, {"reason": "Reopened for correction"})
    assert response.status_code == 302
    resulting.refresh_from_db()
    assert (resulting.status, resulting.active) == ("NORMAL", True)
    resulting.recalculate()
    assert resulting.phase == derived


def test_awarded_lots_create_contract_items_and_sync_phases(allocated, unit, client):
    manager, record, first, planned, desk = allocated
    second, third = lot(manager, record, 2), lot(manager, record, 3)
    sources = [
        lot_item(manager, parent, desk, (planned, qty))
        for parent, qty in ((first, 4), (second, 3), (third, 3))
    ]
    scope = AcquisitionItem.objects.all()
    assert set(execution.portfolio(scope, "procuring")) == {planned, *sources}
    stages = {row["stage"]: row["count"] for row in execution.totals(scope)}
    assert stages == {"Planned": 1, "In procurement": 3}
    shared, other = contract(unit, "1"), contract(unit, "2")
    role = AccessRole.objects.create(code="LOT_CONTRACTS", name="Lot contracts")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=role)
    with pytest.raises(ValidationError, match="during supplier selection"):
        value.award_lot(manager, first, shared, "Early")
    value.save_record(manager, record, {"state": "SELECTION"})
    assert AuditEvent.objects.filter(
        action="WORKFLOW_UPDATE", object_id=str(record.pk), metadata={"from": "PLANNED", "to": "SELECTION"}
    ).exists()
    with pytest.raises(ValidationError, match="cannot be in the future"):
        value.award_lot(manager, first, shared, "Best bid", timezone.localdate() + timedelta(days=1))
    client.force_login(manager)
    command = reverse("management:planning-lot-command", args=[first.pk, "award"])
    assert client.get(command).status_code == 200
    response = client.post(command, {"contract": shared.pk, "reason": "Best bid"})
    assert response.status_code == 302, response.context["form"].errors
    value.award_lot(manager, second, shared, "Best bid")
    response = client.post(
        f"/api/v1/management/planning/value/lots/{third.pk}/award/",
        {"contract": other.pk, "reason": "Best bid"},
    )
    assert response.status_code == 200, response.content
    record.refresh_from_db()
    assert record.state == "CONTRACTED"
    assert record.selection_started_on == record.contracted_on == timezone.localdate()
    assert record.preparation_started_on is None and record.cycle_days() == 0
    today = timezone.localdate()
    period = SimpleNamespace(
        plan_revision=SimpleNamespace(plan=SimpleNamespace(cycle=m.PlanningCycle.objects.get())),
        period_start=today,
        period_end=today,
    )
    commitment = SimpleNamespace(indicator=SimpleNamespace(system_source="PROCUREMENT_CYCLE_DAYS"))
    assert planning_tactical.suggested_measurement(commitment, period, user=manager)["actual_value"] == 0
    m.AcquisitionItem.objects.filter(pk=planned.pk).update(expense_nature="4.4.90.52")
    awarded_item = shared.acquisition_items.get(planned_item=sources[0])
    assert planning_tactical._expense_nature(awarded_item) == "4.4.90.52"
    assert set(shared.acquisition_items.values_list("planned_item", flat=True)) == {
        sources[0].pk,
        sources[1].pk,
    }
    assert other.acquisition_items.get().planned_item == sources[2]
    shared.refresh_from_db()
    assert shared.phase == "PROCUREMENT"
    m.ContractInstrument.objects.create(
        contract=shared,
        instrument_type="ORIGINAL",
        start_date=DAY,
        end_date=DAY + timedelta(days=365),
        signed_at=DAY,
    )
    shared.refresh_from_db()
    assert shared.phase == "EXECUTION"
    signed = shared.instruments.get()
    awarded = shared.acquisition_items.get(planned_item=sources[0])
    command = {"request_key": uuid4(), "effective_on": DAY, "reason": "Signed", "instrument": signed}
    execution.contract_ceiling(manager, awarded, {**command, "amount_state": "NONE"})
    terms = {"unit": "unit", "minimum_state": "NONE", "maximum_state": "DEFINED", "amount_state": "NONE"}
    execution.supply_terms(
        manager, awarded, {**command, "request_key": uuid4(), **terms, "maximum_quantity": 4}
    )
    assert execution.coverage(manager, planned) == {
        "count": 1,
        "maximum": None,
        "unit": "unit",
        "partial": False,
        "not_comparable": True,
    }
    assert execution.portfolio(scope).get(pk=planned.pk).covered
    page = client.get(reverse("management:contract-detail", args=[shared.pk]))
    assert list(page.context["procurement_lots"]) == [first, second]
    RoleAssignment.objects.filter(user=manager, role=role).delete()
    page = client.get(reverse("management:planning-value-detail", args=["procurements", record.pk]))
    assert [lot.visible_contract for lot in page.context["lots"]] == [None, None, None]
    assert reverse("management:contract-detail", args=[shared.pk]) not in page.content.decode()


def test_lots_without_award_keep_supplier_selection(allocated, client):
    manager, record, first, *_ = allocated
    second = lot(manager, record, 2)
    with pytest.raises(ValidationError, match="supplier selection can end"):
        value.close_lot(manager, first, "FAILED", "No valid bids")
    value.save_record(manager, record, {"state": "SELECTION"})
    # A republished notice goes back to preparation while no lot has an outcome; never further back.
    with pytest.raises(ValidationError, match="moves forward only"):
        value.save_record(manager, record, {"state": "PLANNED"})
    value.save_record(manager, record, {"state": "PREPARATION"})
    value.save_record(manager, record, {"state": "SELECTION"})
    value.close_lot(manager, first, "FAILED", "No valid bids")
    with pytest.raises(ValidationError, match="already has an outcome"):
        value.save_record(manager, record, {"state": "PREPARATION"})
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-lot-command", args=[second.pk, "close"]),
        {"state": "DESERTED", "reason": "No bids"},
    )
    assert response.status_code == 302
    record.refresh_from_db()
    assert record.state == "SELECTION"
    page = client.get(reverse("management:planning-value-detail", args=["procurements", record.pk]))
    assert page.context["lots_unawarded"]
    form = client.get(reverse("management:planning-value-edit", args=["procurements", record.pk]))
    assert [value for value, _ in form.context["form"].fields["state"].choices] == [
        "PREPARATION",
        "SELECTION",
        "CANCELLED",
    ]
    # The demand says so too: its procurement waits on a decision, not on bidders.
    page = client.get(reverse("management:planning-value-detail", args=["needs", record.demand_id]))
    assert any("without an award" in str(item) for item in page.context["next_action"]["pending"])
    with pytest.raises(ValidationError, match="history"):
        value.close_lot(manager, first, "CANCELLED", "Again")


def test_contract_created_from_a_lot_returns_to_the_award_preselected(allocated, unit, other_unit, client):
    manager, record, first, *_ = allocated
    role = AccessRole.objects.create(code="LOT_CONTRACTS_2", name="Lot contracts")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=role)
    value.save_record(manager, record, {"state": "SELECTION"})
    elsewhere = contract(other_unit, "elsewhere")
    client.force_login(manager)
    command = reverse("management:planning-lot-command", args=[first.pk, "award"])

    page = client.get(command)
    choices = {str(pk) for pk, _label in page.context["form"].fields["contract"].choices if pk}
    assert str(elsewhere.pk) not in choices
    create_url = f"{reverse('management:contract-create')}?lot={first.pk}"
    assert create_url in page.content.decode()

    form = client.get(create_url).context["form"]
    assert form.initial["unit"] == record.demand.unit_id
    assert first.title in form.initial["object"]
    assert client.get(f"{reverse('management:contract-create')}?lot=not-a-uuid").status_code == 200

    supplier = m.Supplier.objects.create(legal_name="Winner", tax_id="11444777000161", tax_country="BR")
    response = client.post(
        create_url,
        {
            "number": "77",
            "year": "2026",
            "supplier": supplier.pk,
            "object": form.initial["object"],
            "unit": record.demand.unit_id,
            "status": "NORMAL",
            "phase": form.initial.get("phase") or "PLANNING",
        },
    )
    created = m.Contract.objects.get(number="77")
    assert response.status_code == 302
    assert response["Location"].startswith(f"{command}?contract={created.pk}")
    award = client.get(f"{command}?contract={created.pk}")
    assert str(award.context["form"].initial["contract"]) == str(created.pk)
    assert create_url not in award.content.decode()  # A second contract would duplicate the award.
    assert client.get(f"{command}?contract=bogus").status_code == 200


def test_award_units_include_subordinates_and_bind_the_service(allocated, unit, other_unit, client):
    from core.models import OrganizationUnit

    manager, record, first, *_ = allocated
    role = AccessRole.objects.create(code="LOT_CONTRACTS_3", name="Lot contracts")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=role)
    value.save_record(manager, record, {"state": "SELECTION"})
    child = OrganizationUnit.objects.create(code="TIC-SUB", name="Sub", parent=record.demand.unit)
    below, elsewhere = contract(child, "below"), contract(other_unit, "elsewhere")
    assert set(value.award_contracts(manager, first)) >= {below}
    assert elsewhere not in set(value.award_contracts(manager, first))
    with pytest.raises(ValidationError):
        value.award_lot(manager, first, elsewhere, "Best bid")

    client.force_login(manager)
    long_reference = "X" * 150
    m.PlanningProcurement.objects.filter(pk=record.pk).update(pca_reference=long_reference)
    create_url = f"{reverse('management:contract-create')}?lot={first.pk}"
    form = client.get(create_url).context["form"]
    assert "procurement_process" not in form.initial
    supplier = m.Supplier.objects.create(legal_name="Other", tax_id="11444777000161", tax_country="BR")
    response = client.post(
        create_url,
        {
            "number": "88",
            "year": "2026",
            "supplier": supplier.pk,
            "object": "Elsewhere",
            "unit": other_unit.pk,
            "status": "NORMAL",
            "phase": "PLANNING",
        },
    )
    created = m.Contract.objects.get(number="88")
    assert response["Location"].startswith(reverse("management:contract-detail", args=[created.pk]))


def test_procurement_page_mentions_allocations_outside_access(allocated, client, user_factory):
    _, record, *_ = allocated
    reader = user_factory(role=Role.GOVERNANCE_MANAGER)  # Not on the cycle team: assessments stay hidden.
    client.force_login(reader)
    response = client.get(reverse("management:planning-value-detail", args=["procurements", record.pk]))
    assert response.status_code == 200
    assert not response.context["allocations"] and response.context["hidden_allocations"] == 1
    assert (
        "1 approved allocation belongs to a technical assessment outside your access."
        in response.content.decode()
    )


def test_contracts_area_awards_a_lot_without_planning_access(allocated, unit, client, user_factory):
    manager, record, first, planned, desk = allocated
    lot_item(manager, first, desk, (planned, Decimal("4")))
    value.save_record(manager, record, {"state": "SELECTION"})
    clerk = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)  # No planning capability.
    client.force_login(clerk)
    command = reverse("management:planning-lot-command", args=[first.pk, "award"])
    assert command in client.get(reverse("management:contract-list")).content.decode()
    page = client.get(command)
    assert page.status_code == 200
    assert page.context["form"].initial["awarded_on"] == timezone.localdate()
    # Without planning read, the trail leads back through the contracts area.
    crumbs = [crumb.get("url") for crumb in page.context["management_navigation"]["breadcrumbs"]]
    assert reverse("management:contract-list") in crumbs
    assert reverse("management:planning-list") not in crumbs
    created = client.post(
        reverse("management:contract-create") + f"?lot={first.pk}",
        {
            "number": "77",
            "year": "2026",
            "supplier": contract(unit, "seed").supplier_id,
            "unit": unit.pk,
            "object": "Lots",
            "status": "NORMAL",
            "phase": "PROCUREMENT",
            "renewal_decision": "UNDECIDED",
        },
    )
    assert created.status_code == 302 and created.url.startswith(command), created
    new = m.Contract.objects.get(number="77")
    response = client.post(command, {"contract": new.pk, "reason": "Best bid"})
    assert response.status_code == 302
    assert response.url.startswith(reverse("management:contract-detail", args=[new.pk]))
    first.refresh_from_db()
    assert first.state == "AWARDED" and new.acquisition_items.count() == 1
    assert first.title in client.get(response.url).content.decode()  # Listed on its contract.
    # Another unit's contracts area does not see the procurement's lots.
    client.force_login(
        user_factory(
            role=Role.CONTRACT_MANAGER, unit=m.OrganizationUnit.objects.create(code="OTHER", name="Other")
        )
    )
    assert client.get(command).status_code == 404


def test_awardable_lot_items_follow_lead_and_participating_demand_units(
    allocated, other_unit, client, user_factory
):
    from tests.support.planning_value import demand

    manager, record, first, planned, desk = allocated
    item = lot_item(manager, first, desk, (planned, Decimal("4")))
    value.save_record(manager, record, {"state": "SELECTION"})
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    url = reverse("management:acquisition-items")

    lead = client.get(url, {"scope_unit": record.demand.unit_id, "scope_mode": "own"})
    assert item in lead.context["page"]
    params = {"scope_unit": other_unit.pk, "scope_mode": "own"}
    unrelated = client.get(url, params)
    assert item not in unrelated.context["page"]
    assert not unrelated.context["totals"]

    record.participating_demands.add(demand(manager, other_unit))
    shared = client.get(url, params)
    assert list(shared.context["page"]).count(item) == 1


def test_allocation_form_proposes_the_authorizing_assessment_and_scope(planning_case, client):
    manager, *_, need, _, action = planning_case
    _, assessment, *_ = investment(planning_case)
    record = value.save_record(
        manager,
        m.PlanningProcurement(),
        {
            "demand": need.inventory_item,
            "title": "Form allocation",
            "fiscal_year": action.planned_start.year,
            "pca_reference": "PCA-FORM",
            "dfd_url": "https://example.org/dfd",
            "external_url": "https://example.org/procurement",
        },
    )
    client.force_login(manager)
    url = reverse("management:planning-allocation-create", args=[record.pk])
    form = client.get(url).context["form"]
    budget_item = action.budget_items.get(fiscal_year=record.fiscal_year)
    assert form.initial["assessment"] == assessment.pk and form.initial["budget_item"] == budget_item.pk
    assert list(form.fields["assessment"].queryset) == [assessment]  # Only those of the procurement's needs.
    # Not the shared texts of the planning cycle's "scope" or a financial entry's "amount".
    assert "cycle" not in str(form.fields["scope"].description) and not form.fields["amount"].description
    response = client.post(
        url, {"assessment": assessment.pk, "budget_item": budget_item.pk, "amount": "1000"}
    )
    assert response.status_code == 302, response.context["form"].errors
    assert (
        record.allocations.get().scope == assessment.procurement_scope
    )  # Blank scope takes the approved one.


def test_contracts_area_does_not_see_lots_of_a_restricted_demand(allocated, unit, client, user_factory):
    manager, record, first, planned, desk = allocated
    item = lot_item(manager, first, desk, (planned, Decimal("4")))
    value.save_record(manager, record, {"state": "SELECTION"})
    m.PlanningDemand.objects.filter(pk=record.demand_id).update(visibility="RESTRICTED")
    clerk = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)  # No planning capability.
    assert not value.awardable_lots(clerk).filter(pk=first.pk).exists()
    assert not items.scoped_items(clerk).filter(pk=item.pk).exists()
    client.force_login(clerk)
    assert record.title not in client.get(reverse("management:contract-list")).content.decode()
    assert client.get(reverse("management:planning-lot-command", args=[first.pk, "award"])).status_code == 404
    prefill = client.get(f"{reverse('management:contract-create')}?lot={first.pk}")
    assert not prefill.context["form"].initial.get("object")
    assert not prefill.context["form"].initial.get("document_url")
    # Whoever sees the restricted demand keeps awarding its lots.
    RoleAssignment.objects.create(user=manager, role=Role.CONTRACT_MANAGER, unit=unit)
    assert value.awardable_lots(manager).filter(pk=first.pk).exists()


def test_contracts_area_awards_a_lot_through_the_api_without_planning_access(
    allocated, unit, client, user_factory
):
    manager, record, first, *_ = allocated
    value.save_record(manager, record, {"state": "SELECTION"})
    target = contract(unit, "API-1")
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))  # No planning capability.
    assert client.get("/api/v1/management/planning/value/lots/").json()["count"] == 0
    response = client.post(
        f"/api/v1/management/planning/value/lots/{first.pk}/award/",
        {"contract": str(target.pk), "reason": "Best bid"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    first.refresh_from_db()
    assert first.state == "AWARDED" and first.contract_id == target.pk


def all_capabilities(user):
    role = AccessRole.objects.create(code=f"ALL_{uuid4().hex[:8]}", name="All capabilities")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)


def in_selection(planning_case):
    """A procurement with one open lot (no items) under supplier selection; the manager may do anything."""
    manager, *_ = planning_case
    all_capabilities(manager)
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    value.save_record(manager, record, {"state": "SELECTION"})
    return manager, record


@pytest.mark.parametrize("state", ["SATISFIED", "WITHDRAWN"])
def test_a_demand_is_withdrawn_only_after_its_procurement_and_cancelling_stays_open(planning_case, state):
    manager, record = in_selection(planning_case)
    with pytest.raises(ValidationError, match="Conclude or cancel the procurement"):
        value.transition_demand(manager, record.demand, "WITHDRAWN", "No longer needed")
    # Demands closed before this rule: cancelling remains the safe way out, editing does not.
    m.PlanningDemand.objects.filter(pk=record.demand_id).update(state=state)
    with pytest.raises(ValidationError, match="Reopen the demand"):
        value.save_record(manager, record, {"title": "Renamed"})
    value.close_lot(manager, record.lots.get(), "DESERTED", "No bids")
    assert value.save_record(manager, record, {"state": "CANCELLED"}).state == "CANCELLED"
    # Only the move into CANCELLED is let through, not a later edit that keeps it cancelled.
    with pytest.raises(ValidationError, match="Preserve concluded procurement|Reopen the demand"):
        value.save_record(manager, record, {"state": "CANCELLED", "title": "Renamed"})
    # Concluded, the procurement no longer holds the demand.
    m.PlanningDemand.objects.filter(pk=record.demand_id).update(state="OPEN")
    assert (
        value.transition_demand(manager, record.demand, "WITHDRAWN", "No longer needed").state == "WITHDRAWN"
    )


def test_a_participating_demand_is_withdrawn_only_after_the_procurement(planning_case, unit):
    from tests.support.planning_value import demand

    manager, record = in_selection(planning_case)
    participant = demand(manager, unit)
    record.participating_demands.add(participant)
    with pytest.raises(ValidationError, match="Conclude or cancel the procurement"):
        value.transition_demand(manager, participant, "WITHDRAWN", "No longer needed")
    value.save_record(manager, record, {"state": "CANCELLED"})
    assert value.transition_demand(manager, participant, "WITHDRAWN", "No longer needed").state == "WITHDRAWN"


@pytest.mark.parametrize("disabled", ["acquisition-items", "acquisition-catalogs"])
def test_a_lot_without_items_is_awarded_without_the_acquisition_modules(planning_case, unit, disabled):
    from core.models import ModuleConfiguration

    manager, record = in_selection(planning_case)
    first = record.lots.get()
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": [disabled]})
    value.award_lot(manager, first, contract(unit, "OFF"), "Best bid")
    first.refresh_from_db()
    assert first.state == "AWARDED"


def test_a_lot_without_items_is_awarded_by_a_contracts_role_without_catalog_access(
    planning_case, unit, user_factory
):
    from core.access_control import granular_codes_for_capability
    from core.models import CapabilityCode

    _, record = in_selection(planning_case)
    first = record.lots.get()
    clerk = user_factory(role=None)
    role = AccessRole.objects.create(code="CONTRACTS_ONLY", name="Contracts only")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=set(granular_codes_for_capability(CapabilityCode.CONTRACTS_MANAGE))
        )
    )
    RoleAssignment.objects.create(user=clerk, role=role, unit=unit)
    value.award_lot(clerk, first, contract(unit, "ONLY"), "Best bid")
    first.refresh_from_db()
    assert first.state == "AWARDED"


def test_a_lot_with_items_names_the_disabled_acquisition_items_module(allocated, unit):
    from core.models import ModuleConfiguration

    manager, record, first, planned, desk = allocated
    lot_item(manager, first, desk, (planned, Decimal("4")))
    value.save_record(manager, record, {"state": "SELECTION"})
    all_capabilities(manager)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["acquisition-items"]})
    with pytest.raises(PermissionDenied, match="Acquisition items are disabled."):
        value.award_lot(manager, first, contract(unit, "ITEMS"), "Best bid")
    first.refresh_from_db()
    assert first.state == "OPEN"


def test_a_cancelled_procurement_frees_its_plan_item_for_a_new_registration(planning_case):
    from django.utils import translation

    manager, *_, need, _, action = planning_case
    _, record = in_selection(planning_case)
    values = {
        "demand": need.inventory_item,
        "title": "Second attempt",
        "fiscal_year": record.fiscal_year,
        "pca_reference": record.pca_reference,
        "dfd_url": "https://example.org/dfd",
        "external_url": "https://example.org/procurement",
    }
    duplicate = "This demand already has a procurement for this plan item and fiscal year."
    with pytest.raises(ValidationError, match=duplicate):
        value.save_record(manager, m.PlanningProcurement(), values)
    with translation.override("pt-br"), pytest.raises(ValidationError) as refused:
        value.save_record(manager, m.PlanningProcurement(), values)
    assert (
        duplicate not in refused.value.messages[0] and "Planning procurement" not in refused.value.messages[0]
    )
    value.close_lot(manager, record.lots.get(), "DESERTED", "No bids")
    value.save_record(manager, record, {"state": "CANCELLED"})
    again = value.save_record(manager, m.PlanningProcurement(), values)
    assert again.pca_reference == record.pca_reference and again.state == "PLANNED"


def test_an_award_cannot_precede_supplier_selection(planning_case, unit):
    manager, record = in_selection(planning_case)
    first = record.lots.get()
    selection = timezone.localdate() - timedelta(days=5)
    m.PlanningProcurement.objects.filter(pk=record.pk).update(selection_started_on=selection)
    with pytest.raises(ValidationError, match="cannot precede supplier selection"):
        value.award_lot(manager, first, contract(unit, "OLD"), "Best bid", selection - timedelta(days=1))
    value.award_lot(manager, first, contract(unit, "ON"), "Best bid", selection)
    record.refresh_from_db()
    assert record.contracted_on == selection


def test_the_cycle_starts_at_registration_after_a_return_to_preparation(planning_case, unit):
    manager, record = in_selection(planning_case)  # PLANNED -> SELECTION: no preparation date
    m.PlanningProcurement.objects.filter(pk=record.pk).update(
        created_at=timezone.now() - timedelta(days=60),
        selection_started_on=timezone.localdate() - timedelta(days=45),
    )
    value.save_record(manager, record, {"state": "PREPARATION"})  # republished notice
    value.save_record(manager, record, {"state": "SELECTION"})
    value.award_lot(manager, record.lots.get(), contract(unit, "PH1"), "Best bid")
    record.refresh_from_db()
    assert record.preparation_started_on == timezone.localdate()
    assert record.cycle_days() == 60


def test_the_award_does_not_ask_for_documents_made_mandatory_later(planning_case, unit, user_factory):
    from core.models import GovernanceSettings

    _, record = in_selection(planning_case)
    first = record.lots.get()
    GovernanceSettings.load()
    GovernanceSettings.objects.update(require_procurement_documents=True)
    m.PlanningProcurement.objects.filter(pk=record.pk).update(dfd_url="", etp_url="", tr_url="")
    clerk = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)  # contracts area, no planning access
    value.award_lot(clerk, first, contract(unit, "DOCS"), "Best bid")
    record.refresh_from_db()
    assert record.state == "CONTRACTED"


def test_the_award_is_offered_only_with_a_contract_to_pick(planning_case, unit, client, user_factory):
    _, record = in_selection(planning_case)
    first = record.lots.get()
    target = contract(unit, "PLAN-ONLY")
    planner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)  # no contract rights
    client.force_login(planner)
    detail = reverse("management:planning-value-detail", args=["lots", first.pk])
    assert not client.get(detail).context["can_award"]
    with pytest.raises(PermissionDenied):
        value.award_lot(planner, first, target, "Best bid")
    RoleAssignment.objects.create(user=planner, role=Role.CONTRACT_MANAGER, unit=unit)
    assert client.get(detail).context["can_award"]


@pytest.mark.parametrize("disabled", ["planning-cycles", "planning-demands"])
def test_contract_creation_ignores_a_lot_whose_award_page_is_disabled(
    planning_case, unit, client, user_factory, disabled
):
    from core.models import ModuleConfiguration

    _, record = in_selection(planning_case)
    first = record.lots.get()
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": [disabled]})
    assert "Lots awaiting award" not in client.get(reverse("management:contract-list")).content.decode()
    create = f"{reverse('management:contract-create')}?lot={first.pk}"
    assert "Prefilled from lot" not in client.get(create).content.decode()
    posted = client.post(
        create,
        {
            "number": "OFF-1",
            "year": "2026",
            "supplier": contract(unit, "seed").supplier_id,
            "unit": unit.pk,
            "object": "Lots",
            "status": "NORMAL",
            "phase": "PROCUREMENT",
            "renewal_decision": "UNDECIDED",
        },
    )
    created = m.Contract.objects.get(number="OFF-1")
    assert posted.status_code == 302
    assert posted.url.startswith(reverse("management:contract-detail", args=[created.pk]))


def test_supplier_selection_needs_a_lot_that_is_not_cancelled(planning_case):
    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    value.close_lot(manager, record.lots.get(), "CANCELLED", "Scope dropped")  # allowed while planned
    with pytest.raises(ValidationError, match="Register at least one lot"):
        value.save_record(manager, record, {"state": "SELECTION"})
    lot(manager, record, 2)
    assert value.save_record(manager, record, {"state": "SELECTION"}).state == "SELECTION"


def test_the_cycle_days_suggestion_does_not_depend_on_the_reader(planning_case, unit, user_factory):
    manager, *_, need, _, action = planning_case
    today = timezone.localdate()
    secret_demand = m.PlanningDemand.objects.create(
        unit=unit,
        owner=manager,
        requester=manager,
        title="Sensitive need",
        category="SERVICE",
        description="d",
        justification="j",
        expected_outcome="o",
        visibility="RESTRICTED",
    )
    for number, (demand, days) in enumerate(((need.inventory_item, 10), (secret_demand, 90)), 1):
        row = m.PlanningProcurement.objects.create(
            demand=demand,
            title=f"Procurement {number}",
            fiscal_year=today.year,
            pca_reference=f"C-{number}",
            external_url="https://example.org/p",
            dfd_url="https://example.org/dfd",
        )
        m.PlanningProcurement.objects.filter(pk=row.pk).update(
            state="CONTRACTED", preparation_started_on=today - timedelta(days=days), contracted_on=today
        )
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    commitment = SimpleNamespace(indicator=SimpleNamespace(system_source="PROCUREMENT_CYCLE_DAYS"))
    period = SimpleNamespace(
        plan_revision=SimpleNamespace(plan=SimpleNamespace(cycle=m.PlanningCycle.objects.get())),
        period_start=today,
        period_end=today,
    )
    for restricted, expected in ((True, 50), (False, 10)):
        values = {
            planning_tactical.suggested_measurement(commitment, period, user=reader, restricted=restricted)[
                "actual_value"
            ]
            for reader in (manager, colleague)
        }
        assert values == {expected}


def test_the_annual_review_points_cloned_action_items_at_the_cloned_need_items(planning_case):
    from governance.services.planning import clone_annual_cycle

    manager, _, cycle, _, need, revision, action = planning_case
    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "annual", "name": "Annual", "nature": "GOODS"}
    )
    desk = publish_rows(manager, catalog, [row()]).acquisitioncatalogitem_set.get()
    # Seed the historical need item as if recorded while the need was still in collection.
    n1 = AcquisitionItem.objects.bulk_create(
        [
            AcquisitionItem(
                need=need,
                original_item=desk,
                reference_date=DAY,
                unit="unit",
                minimum_state="NONE",
                maximum_state="DEFINED",
                maximum_quantity=Decimal("10"),
            )
        ]
    )[0]
    a1 = items.save_item(
        manager,
        AcquisitionItem(),
        {"action": action, "source_item": n1, "original_item": desk, "reference_date": DAY},
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    foundation, [cloned, *_] = clone_annual_cycle(cycle, manager)
    n2 = AcquisitionItem.objects.get(need__campaign__foundation=foundation)
    a2 = AcquisitionItem.objects.get(action__plan_revision=cloned, predecessor=a1)
    assert n2.predecessor == n1 and a2.source_item == n2
    assert a2.action.needs.filter(pk=n2.need_id).exists()
    scope = items.scoped_items(manager)
    # While the old plan is in force, the old need keeps its item, even beside a rejected copy.
    assert n1 in execution.portfolio(scope.filter(need=need), "", scope=scope)
    m.ICTPlanRevision.objects.filter(pk=cloned.pk).update(state="DISCARDED")
    m.PlanningNeed.objects.filter(pk=n2.need_id).update(state="REJECTED")
    assert n1 in execution.portfolio(scope.filter(need=need), "", scope=scope)
    m.PlanningNeed.objects.filter(pk=n2.need_id).update(state="ACCEPTED")
    # Once the new plan is in force, the quantities count once: the old need item is represented by its copy.
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=cloned.pk).update(state="APPROVED")
    stages = [
        (str(row["stage"]), row["count"])
        for row in execution.totals(execution.portfolio(scope, "", scope=scope))
        if str(row["stage"]) in ("In planning", "Planned")
    ]
    assert stages == [("Planned", 1)]
    assert n1 not in execution.portfolio(scope.filter(need=need), "", scope=scope)
    assert not execution.portfolio(scope, "planning", scope=scope).exists()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("NaN", "Supply a positive quantity for each planned item."),
        ("Infinity", "Supply a positive quantity for each planned item."),
        ("1e40", "Ensure that there are no more than 24 digits in total."),
        ("1000000000000000000000", "Ensure that there are no more than 18 digits before the decimal point."),
        ("0.00000000001", "Ensure that there are no more than 6 decimal places."),
    ],
)
def test_a_lot_item_form_refuses_a_quantity_that_is_not_a_number(allocated, client, raw, message):
    manager, _, first, planned, desk = allocated
    AcquisitionItem.objects.filter(pk=planned.pk).update(maximum_state="NONE", maximum_quantity=None)
    client.force_login(manager)
    url = reverse("management:acquisition-item-edit") + f"?lot={first.pk}&select={desk.pk}"
    response = client.post(
        url,
        {
            "reference_date": "2026-09-16",
            "unit": "unit",
            "minimum_state": "NONE",
            "amount_state": "NONE",
            f"source_{planned.pk}": raw,
        },
    )
    assert response.status_code == 200
    assert list(response.context["form"].non_field_errors()) == [message]
    assert not first.acquisition_items.exists()


def test_a_lot_item_refuses_the_same_planned_item_twice(allocated, client):
    manager, _, first, planned, desk = allocated
    client.force_login(manager)
    response = client.post(
        "/api/v1/portfolio/acquisition-items/",
        {
            "lot": str(first.pk),
            "original_item": str(desk.pk),
            "reference_date": "2026-09-16",
            "unit": "unit",
            "minimum_state": "NONE",
            "amount_state": "NONE",
            "sources": [
                {"source": str(planned.pk), "quantity": "2"},
                {"source": str(planned.pk), "quantity": "3"},
            ],
        },
        content_type="application/json",
    )
    assert response.status_code == 400 and "only once" in response.content.decode()
    assert not first.acquisition_items.exists()


def test_a_lot_item_edit_lists_its_sources_beyond_the_candidate_cap(allocated, client):
    manager, _, first, planned, desk = allocated
    item = lot_item(manager, first, desk, (planned, Decimal("4")))
    AcquisitionItem.objects.bulk_create(
        AcquisitionItem(
            action=planned.action,
            original_item=desk,
            reference_date=DAY + timedelta(days=n + 1),
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("1"),
        )
        for n in range(200)
    )
    client.force_login(manager)
    url = reverse("management:acquisition-item-edit", args=[item.pk])
    candidates = client.get(url).context["candidates"]
    assert planned.pk in [c.pk for c in candidates]
    assert next(c for c in candidates if c.pk == planned.pk).consolidated == Decimal("4")
    response = client.post(
        url,
        {
            "reference_date": "2026-09-16",
            "unit": "unit",
            "minimum_state": "NONE",
            "amount_state": "NONE",
            "description": "edited",
            f"source_{planned.pk}": "4",
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    assert item.sources.get().source == planned


def test_a_lot_item_whose_current_classification_is_inactive_blocks_the_award(allocated, unit):
    from tests.support.acquisitions import import_rows

    manager, record, first, planned, desk = allocated
    lot_item(manager, first, desk, (planned, Decimal("4")))
    value.save_record(manager, record, {"state": "SELECTION"})
    all_capabilities(manager)
    version = import_rows(manager, desk.version.catalog, [row(active="false")])
    items.publish(manager, version)
    items.reconcile(version.pk)

    with pytest.raises(ValidationError, match="Resolve the current classification of every lot item"):
        value.award_lot(manager, first, contract(unit, "INACTIVE"), "Best bid")
    first.refresh_from_db()
    assert first.state == "OPEN"


def test_api_refuses_to_move_or_change_the_supplier_of_an_awarded_contract(
    allocated, unit, other_unit, client, user_factory
):
    _, _, first, *_ = allocated
    resulting = contract(unit, "api-frozen")
    other = m.Supplier.objects.create(legal_name="Another supplier")
    m.ProcurementLot.objects.filter(pk=first.pk).update(state="AWARDED", contract=resulting)
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    url = f"/api/v1/portfolio/contracts/{resulting.pk}/"

    moved = client.patch(url, {"unit": str(other_unit.pk)}, content_type="application/json")
    switched = client.patch(url, {"supplier": str(other.pk)}, content_type="application/json")

    assert moved.status_code == switched.status_code == 400
    resulting.refresh_from_db()
    assert resulting.unit_id == unit.pk and resulting.supplier_id != other.pk
