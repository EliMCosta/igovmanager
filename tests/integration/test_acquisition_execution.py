import re
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4  # runtime-only uses; never in parametrize (breaks xdist collection)

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import translation

from core.models import Role, RoleAssignment
from governance.acquisition_models import AcquisitionAcceptance, AcquisitionConsumption, AcquisitionItem
from governance.models import ContractInstrument
from governance.services import acquisition_execution as service
from governance.services import acquisitions as catalog_service
from tests.support.acquisitions import actor as actor_fixture
from tests.support.acquisitions import catalog as catalog_fixture
from tests.support.acquisitions import private_media as private_media_fixture
from tests.support.acquisitions import publish_rows, row

actor = actor_fixture
catalog = catalog_fixture
private_media = private_media_fixture
pytest_plugins = ["tests.support.contracts"]
pytestmark = pytest.mark.django_db
DAY = date(2026, 1, 10)


@pytest.fixture
def item(actor, catalog, contract):
    version = publish_rows(actor, catalog, [row()])
    return catalog_service.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": contract,
            "original_item": version.acquisitioncatalogitem_set.get(),
            "reference_date": DAY,
        },
    )


@pytest.fixture
def reviewer(user_factory, unit):
    return user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit, username="rita.reviewer")


@pytest.fixture
def manager(user_factory, unit):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=unit, username="marco.manager")


@pytest.fixture
def governance_manager(user_factory, unit):
    return user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="gina.governance")


@pytest.fixture
def instrument(contract):
    return ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        signed_at=date(2026, 1, 1),
        start_date=date(2026, 1, 1),
        end_date=date(2027, 12, 31),
    )


def command(**values):
    return {"request_key": uuid4(), "effective_on": DAY, "reason": "Documented decision", **values}


def formalize(actor, item, instrument, **overrides):
    service.contract_ceiling(actor, item, command(instrument=instrument, amount_state="NONE"))
    return service.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("10"),
            amount_state="NONE",
            **overrides,
        ),
    )


def receipt(actor, item, **values):
    return service.consume(actor, item, command(quantity=Decimal("2"), evidence="Acceptance 123", **values))


def test_unknown_bounds_and_no_inferred_consumption(actor, item, instrument):
    assert not AcquisitionConsumption.objects.exists()
    with pytest.raises(ValidationError):
        receipt(actor, item)
    formalize(actor, item, instrument)
    assert not AcquisitionConsumption.objects.exists()
    entry = receipt(actor, item)
    assert entry.quantity == 2
    assert service.summary(item)["available_quantity"] == "8.000000"
    assert not item.contract.financial_entries.exists()


def test_minimum_total_not_required_per_receipt(actor, item, instrument):
    service.contract_ceiling(actor, item, command(instrument=instrument, amount_state="NONE"))
    service.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="DEFINED",
            minimum_quantity=Decimal(8),
            maximum_state="DEFINED",
            maximum_quantity=Decimal(10),
            amount_state="NONE",
        ),
    )
    receipt(actor, item)
    assert service.summary(item)["minimum_unmet"]
    service.operate(actor, item, command(status="CLOSED", effective_on=date(2026, 1, 11)))
    assert service.state_at(item, date(2026, 1, 11)) == "CLOSED"


def test_quantity_caps_idempotency_and_reversal(actor, item, instrument):
    formalize(actor, item, instrument)
    values = command(quantity=Decimal(9), evidence="Acceptance")
    entry = service.consume(actor, item, values)
    assert service.consume(actor, item, values).pk == entry.pk
    with pytest.raises(ValidationError):
        service.consume(actor, item, {**values, "quantity": Decimal(1)})
    with pytest.raises(ValidationError):
        receipt(actor, item)
    reversal_values = command(effective_on=date(2026, 1, 12))
    rev = service.reverse(actor, item, entry, reversal_values)
    assert service.reverse(actor, item, entry, reversal_values).pk == rev.pk
    receipt(actor, item)
    assert item.consumptions.count() == 3
    with pytest.raises(ValidationError):
        entry.save()
    with pytest.raises(ValidationError):
        item.consumptions.update(quantity=0)


def _ledger_records(actor, manager, item, instrument):
    terms = formalize(actor, item, instrument)
    first = receipt(actor, item)
    acceptance = service.accept(manager, item, first, command(evidence="Acceptance term"))
    operation = service.operate(actor, item, command(status="SUSPENDED", effective_on=date(2026, 1, 11)))
    return [terms, item.contract.acquisition_ceilings.get(), operation, first, acceptance]


def test_the_database_keeps_confirmed_acquisition_records(actor, manager, item, instrument):
    for record in _ledger_records(actor, manager, item, instrument):
        rows = type(record)._base_manager.filter(pk=record.pk)
        for change in ({"reason": "Rewritten"}, {"updated_at": record.updated_at + timedelta(days=1)}):
            with pytest.raises(IntegrityError, match="Ledger record is immutable"), transaction.atomic():
                rows.update(**change)
    receipt_rows = AcquisitionConsumption._base_manager.filter(item=item)
    with pytest.raises(IntegrityError, match="Ledger record is immutable"), transaction.atomic():
        receipt_rows.update(quantity=9)
    assert receipt_rows.get().quantity == 2


@pytest.mark.postgres
def test_the_database_never_removes_confirmed_acquisition_records(actor, manager, item, instrument):
    for record in reversed(_ledger_records(actor, manager, item, instrument)):
        rows = type(record)._base_manager.filter(pk=record.pk)
        with pytest.raises(IntegrityError, match="Ledger record is immutable"), transaction.atomic():
            rows._raw_delete(rows.db)
        assert rows.exists()


def test_shared_ceiling_and_retroactive_limits(actor, item, instrument):
    formalize(actor, item, instrument)
    other = AcquisitionItem.objects.create(
        contract=item.contract, original_item=item.original_item, reference_date=DAY
    )
    service.supply_terms(
        actor,
        other,
        command(
            instrument=instrument,
            unit="hour",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="NONE",
        ),
    )
    service.contract_ceiling(
        actor,
        item,
        command(instrument=instrument, amount_state="DEFINED", maximum_amount=Decimal(100), currency="BRL"),
    )
    receipt(actor, item, amount=Decimal(70), currency="BRL")
    with pytest.raises(ValidationError):
        receipt(actor, other, amount=Decimal(40), currency="BRL")
    receipt(actor, other, amount=Decimal(30), currency="BRL")
    with pytest.raises(ValidationError):
        service.contract_ceiling(
            actor,
            item,
            command(
                instrument=instrument,
                amount_state="DEFINED",
                maximum_amount=Decimal(99),
                currency="BRL",
                effective_on=date(2026, 1, 11),
            ),
        )
    with pytest.raises(ValidationError):
        service.supply_terms(
            actor,
            item,
            command(
                instrument=instrument,
                unit="unit",
                minimum_state="NONE",
                maximum_state="DEFINED",
                maximum_quantity=Decimal(1),
                amount_state="NONE",
            ),
        )


def test_historical_operational_dates(actor, item, instrument):
    formalize(actor, item, instrument)
    service.operate(actor, item, command(status="SUSPENDED", effective_on=date(2026, 1, 11)))
    receipt(actor, item)
    with pytest.raises(ValidationError):
        receipt(actor, item, effective_on=date(2026, 1, 12))
    service.operate(actor, item, command(status="OPEN", effective_on=date(2026, 1, 13)))
    receipt(actor, item, effective_on=date(2026, 1, 13))
    receipt(actor, item, effective_on=date(2026, 1, 14))
    with pytest.raises(ValidationError):
        service.operate(actor, item, command(status="CANCELLED", effective_on=date(2026, 1, 13)))
    assert service.portfolio(catalog_service.scoped_items(actor), "consumed").filter(pk=item.pk).exists()
    assert service.portfolio(catalog_service.scoped_items(actor), "contracted").filter(pk=item.pk).exists()


def test_bounds_validation(item):
    from django.utils import translation

    from governance.acquisition_models import LimitState

    with translation.override("pt-br"):  # neutral for a quantity and a value (R5-FIN-04)
        assert str(LimitState.UNKNOWN.label) == "Sem informação"
    item.minimum_state, item.minimum_quantity = "DEFINED", Decimal(2)
    item.maximum_state, item.maximum_quantity = "DEFINED", Decimal(1)
    item.unit = "unit"
    with pytest.raises(ValidationError):
        item.full_clean()
    item.minimum_quantity = Decimal(0)
    item.full_clean()
    item.minimum_state = "NONE"
    with pytest.raises(ValidationError):
        item.full_clean()


def test_execution_api_and_pages(actor, item, instrument, client):
    client.force_login(actor)
    for url in (
        reverse("management:acquisition-items"),
        reverse("management:acquisition-item-detail", args=[item.pk]),
        reverse("management:acquisition-execution-command", args=[item.pk, "supply-terms"]),
    ):
        assert client.get(url).status_code == 200
    base = f"/api/v1/portfolio/acquisition-items/{item.pk}/"
    formalize(actor, item, instrument)
    result = client.post(
        base + "consumptions/",
        {**command(quantity="2", evidence="Receipt"), "effective_on": str(DAY)},
        content_type="application/json",
    )
    assert result.status_code == 201, result.content
    result = client.get(base + "execution-history/")
    assert result.status_code == 200 and result.json()["count"] == 1
    assert client.get(reverse("management:acquisition-item-detail", args=[item.pk])).status_code == 200
    # The list totals read money as the detail does, under the receipt's own name (R5-FIN-03).
    from core.localization import format_money

    page = client.get(reverse("management:acquisition-items"))
    (received,) = [row for row in page.context["totals"] if row["stage"] == "Received (provisional)"]
    html = page.content.decode()
    assert format_money(received["amount"], received["currency"]) in html
    assert 'class="ui-badge ui-tone-success">Received (provisional)</span>' in html


def test_consultation_does_not_authorize_consumption(actor, item, instrument):
    from core.models import AccessRole, Capability

    formalize(actor, item, instrument)
    AccessRole.objects.get(code="ACQUISITION_TEST").capabilities.remove(
        Capability.objects.get(code="management.acquisition-consumption.create")
    )
    with pytest.raises(PermissionDenied):
        receipt(actor, item)


def test_need_action_copy_approval_and_external_events(
    actor, catalog, unit, user_factory, contract, instrument, client
):
    from governance.models import ICTPlanKind, ICTPlanRevision, PlanningMode
    from governance.services.planning import _clone_plan_contents, plan_payload
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED), foundation, actor)
    objective, indicator = _strategic_content(revision, actor)
    action, _, _ = _tactical_content(revision, objective, need, actor)
    version = publish_rows(actor, catalog, [row()])
    from datetime import timedelta

    from django.utils import timezone as tz

    from governance.models import PlanningNeed, PlanningNeedCampaign

    campaign = need.campaign
    prev_campaign = (campaign.state, campaign.starts_on, campaign.ends_on)
    prev_need_state = need.state
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(
        state="OPEN",
        starts_on=tz.localdate() - timedelta(days=1),
        ends_on=tz.localdate() + timedelta(days=5),
    )
    PlanningNeed.objects.filter(pk=need.pk).update(state="DRAFT")
    source = AcquisitionItem.objects.create(
        need=need,
        original_item=version.acquisitioncatalogitem_set.get(),
        reference_date=DAY,
        unit="unit",
        minimum_state="NONE",
        maximum_state="DEFINED",
        maximum_quantity=Decimal("12.123456"),
        specification="Rugged laptop",
        estimated_unit_price=Decimal("5000.00"),
        currency="BRL",
    )
    PlanningNeed.objects.filter(pk=need.pk).update(state=prev_need_state)
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(
        state=prev_campaign[0], starts_on=prev_campaign[1], ends_on=prev_campaign[2]
    )
    planned = catalog_service.save_item(
        actor,
        AcquisitionItem(),
        {
            "action": action,
            "source_item": source,
            "original_item": source.original_item,
            "reference_date": DAY,
        },
    )
    assert planned.maximum_quantity == source.maximum_quantity
    assert (planned.specification, planned.estimated_unit_price) == ("Rugged laptop", Decimal("5000.00"))
    assert catalog_service.action_snapshot(action)[0]["qualification"]["specification"] == "Rugged laptop"
    qs = catalog_service.scoped_items(actor)
    assert service.portfolio(qs, "planning").filter(pk=planned.pk).exists()
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    assert not service.portfolio(qs, "planning").filter(pk=source.pk).exists()
    snapshot = plan_payload(revision)
    service.operate(actor, planned, command(status="CANCELLED"))
    assert plan_payload(revision) == snapshot
    assert service.portfolio(qs, "planned").filter(pk=planned.pk).exists()
    assert service.portfolio(qs, "cancelled").filter(pk=planned.pk).exists()
    next_revision = _revision(revision.plan, foundation, actor, predecessor=revision)
    _clone_plan_contents(revision, next_revision, need_by_key={(str(need.unit_id), need.code): need})
    copy = AcquisitionItem.objects.get(action__plan_revision=next_revision)
    assert copy.predecessor_id == planned.pk and copy.source_item_id == source.pk
    assert copy.maximum_quantity == planned.maximum_quantity
    assert copy.specification == planned.specification
    assert not copy.operations.exists()
    from governance.services.planning import _clone_foundation

    cloned_foundation = _clone_foundation(
        foundation, actor, campaign_starts_on=DAY, campaign_ends_on=date(2027, 1, 1)
    )
    cloned_source = AcquisitionItem.objects.get(need__campaign__foundation=cloned_foundation)
    assert cloned_source.predecessor_id == source.pk
    assert cloned_source.maximum_quantity == source.maximum_quantity
    assert service.portfolio(qs, "planned").filter(pk=planned.pk).exists()
    assert service.portfolio(qs, "planning").filter(pk=copy.pk).exists()
    outsider = user_factory(role=None)
    with pytest.raises(PermissionDenied):
        catalog_service.parent_for(outsider, "need", need.pk)

    contractual = catalog_service.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": contract,
            "planned_item": planned,
            "original_item": source.original_item,
            "reference_date": DAY,
        },
    )
    formalize(actor, contractual, instrument)
    for origin in (source, planned, copy, cloned_source):
        coverage = service.coverage(actor, origin)
        assert coverage["count"] == 1
        assert Decimal(coverage["maximum"]) == 10
        assert coverage["partial"]

    updated = publish_rows(actor, catalog, [row(name="Updated desk")])
    target = updated.acquisitioncatalogitem_set.get()
    from core.models import AccessRole, RoleAssignment

    # Catalog permissions alone must not confer membership in the planning team.
    RoleAssignment.objects.create(user=outsider, role=AccessRole.objects.get(code="ACQUISITION_TEST"))
    with pytest.raises(PermissionDenied):
        catalog_service.resolve(
            actor=outsider,
            version=updated,
            acquisition_ids=[source.pk],
            target=target,
            reason="Unauthorized decision",
        )
    before = catalog_service.action_snapshot(need)
    client.force_login(actor)
    result = client.post(
        f"/api/v1/portfolio/acquisition-catalogs/versions/{updated.pk}/resolve/",
        {
            "acquisitions": [str(source.pk), str(planned.pk)],
            "target": str(target.pk),
            "reason": "Confirmed replacement",
        },
        content_type="application/json",
    )
    assert result.status_code == 200, result.content
    assert len(result.json()) == 2
    assert source.compatibilities.get(version=updated).target_id == target.pk
    assert catalog_service.action_snapshot(need) == before
    # The renewal schedule is live contract data, kept out of the plan content hash.
    assert {**plan_payload(revision), "renewals": None} == {**snapshot, "renewals": None}


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_receipts_cannot_exceed_shared_ceiling(actor, item, instrument):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    formalize(actor, item, instrument)
    service.contract_ceiling(
        actor,
        item,
        command(instrument=instrument, amount_state="DEFINED", maximum_amount=Decimal(60), currency="BRL"),
    )
    other = AcquisitionItem.objects.create(
        contract=item.contract, original_item=item.original_item, reference_date=DAY
    )
    service.supply_terms(
        actor,
        other,
        command(
            instrument=instrument,
            unit="hour",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="NONE",
        ),
    )
    barrier = Barrier(2)

    def attempt(target):
        close_old_connections()
        barrier.wait(timeout=15)
        try:
            receipt(actor, target, amount=Decimal(40), currency="BRL")
            return "ok"
        except ValidationError:
            return "blocked"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [item, other]))
    assert sorted(results) == ["blocked", "ok"]
    assert AcquisitionConsumption.objects.filter(item__contract=item.contract).count() == 1


def test_future_limit_and_units_remain_valid(actor, item, instrument):
    formalize(actor, item, instrument)
    service.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal(1),
            amount_state="NONE",
            effective_on=date(2027, 1, 1),
        ),
    )
    with pytest.raises(ValidationError):
        receipt(actor, item)
    assert not item.consumptions.exists()


def test_currency_precision_and_preserved_instrument_snapshot(actor, item, instrument):
    service.contract_ceiling(actor, item, command(instrument=instrument, amount_state="NONE"))
    term = service.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="DEFINED",
            maximum_amount=Decimal("10.123"),
            currency="KWD",
        ),
    )
    receipt(actor, item, amount=Decimal("1.123"), currency="KWD")
    instrument.end_date = date(2026, 1, 2)
    instrument.save()
    receipt(actor, item, amount=Decimal("1.123"), currency="KWD")
    term.refresh_from_db()
    assert term.instrument_snapshot["end_date"] == "2027-12-31"
    with pytest.raises(ValidationError):
        receipt(actor, item, amount=Decimal("1.01"), currency="JPY")
    assert service.summary(item)["available_amount"] == "7.8770"
    assert service.summary(item)["amounts"] == {"KWD": "2.2460"}


@pytest.mark.parametrize("operation", ["supply-terms", "contract-ceiling"])
@pytest.mark.parametrize("instrument_value", ["", "invalid", "5f4e6c1e-2f7a-4a5e-9d0b-3c8a1e7f2b44"])
def test_invalid_instrument_stays_on_execution_form(actor, item, client, operation, instrument_value):
    client.force_login(actor)
    result = client.post(
        reverse("management:acquisition-execution-command", args=[item.pk, operation]),
        command(
            instrument=instrument_value,
            unit="unit",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="NONE",
        ),
    )
    assert result.status_code == 200
    assert "instrument" in result.context["form"].errors
    assert not item.supply_terms.exists()
    assert not item.contract.acquisition_ceilings.exists()


def test_closing_after_receipt_on_same_day_and_reversing(actor, item, instrument):
    formalize(actor, item, instrument)
    original = receipt(actor, item)
    service.operate(actor, item, command(status="CLOSED"))
    with pytest.raises(ValidationError):
        receipt(actor, item)
    service.reverse(actor, item, original, command())
    assert not service.portfolio(catalog_service.scoped_items(actor), "consumed").filter(pk=item.pk).exists()
    assert service.portfolio(catalog_service.scoped_items(actor), "closed").filter(pk=item.pk).exists()


def test_form_confirmation_key_is_initialized_and_missing_key_visible(actor, item, instrument):
    from governance.acquisition_forms import ContractCeilingForm
    from governance.acquisition_models import AcquisitionContractCeiling

    form = ContractCeilingForm(instance=AcquisitionContractCeiling(contract=item.contract))
    assert form["request_key"].value()
    form = ContractCeilingForm(
        data={
            "instrument": instrument.pk,
            "amount_state": "NONE",
            "effective_on": DAY,
            "reason": "No ceiling",
        },
        instance=AcquisitionContractCeiling(contract=item.contract),
    )
    assert not form.is_valid()
    assert form.non_field_errors()


def test_contract_items_keep_planned_qualification(actor, item):
    with pytest.raises(ValidationError):
        catalog_service.save_item(actor, item, {"specification": "Contract-only text"})
    with pytest.raises(ValidationError) as missing_currency:
        AcquisitionItem(
            contract=item.contract,
            original_item=item.original_item,
            reference_date=DAY,
            estimated_unit_price=Decimal("1.00"),
        ).full_clean()
    assert "currency" in missing_currency.value.message_dict


def test_definitive_acceptance_of_provisional_receipts(actor, manager, item, instrument, client):
    from core.models import AccessRole, Capability

    formalize(actor, item, instrument)
    first = receipt(actor, item)
    assert Decimal(service.summary(item)["pending_acceptance"]) == 2
    values = command(evidence="Acceptance term 1")
    acceptance = service.accept(manager, item, first, values)
    assert service.accept(manager, item, first, values) == acceptance
    with translation.override("en"), pytest.raises(ValidationError, match="already accepted"):
        service.accept(manager, item, first, command(evidence="Again"))
    scope = AcquisitionItem.objects.all()
    assert list(service.portfolio(scope, "accepted")) == [item]
    assert not service.portfolio(scope, "supplied").exists()
    with translation.override("en"), pytest.raises(ValidationError, match="separately"):
        receipt(actor, item, accept=True)
    second = service.consume(actor, item, command(quantity=Decimal("8"), evidence="Receipt 2"))
    service.accept(manager, item, second, command(evidence="Acceptance term 2"))
    assert second.acceptance.effective_on == DAY
    assert list(service.portfolio(scope, "supplied")) == [item]
    service.reverse(actor, item, first, command())
    assert Decimal(service.summary(item)["accepted_quantity"]) == 8
    with translation.override("en"), pytest.raises(ValidationError, match="standing receipt"):
        service.accept(manager, item, first.reversal, command(evidence="Reversal"))
    client.force_login(manager)
    detail = reverse("management:acquisition-item-detail", args=[item.pk])
    assert client.get(detail + "?history=acceptances").status_code == 200
    third = receipt(actor, item)
    result = client.post(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/acceptances/",
        {**command(evidence="Term 3"), "receipt": str(third.pk), "effective_on": str(DAY)},
        content_type="application/json",
    )
    assert result.status_code == 201, result.content
    AccessRole.objects.get(code="CONTRACT_MANAGER").capabilities.remove(
        Capability.objects.get(code="management.acquisition-consumption.approve")
    )
    with pytest.raises(PermissionDenied):
        service.accept(manager, item, third, command(evidence="Term 4"))


def test_contract_manager_formalizes_terms_and_operates(manager, item, instrument):
    formalize(manager, item, instrument)
    service.operate(manager, item, command(status="SUSPENDED", effective_on=date(2026, 1, 11)))
    assert service.state_at(item, date(2026, 1, 11)) == "SUSPENDED"


def test_reviewer_receives_and_manager_accepts_and_reverses(reviewer, manager, item, instrument):
    formalize(manager, item, instrument)
    entry = receipt(reviewer, item)
    assert entry.created_by == reviewer
    acceptance = service.accept(manager, item, entry, command(evidence="Acceptance term"))
    assert acceptance.created_by == manager
    assert Decimal(service.summary(item)["accepted_quantity"]) == 2
    service.reverse(manager, item, entry, command())
    assert Decimal(service.summary(item)["accepted_quantity"]) == 0


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_contract_item_commands_lock_the_task_graph_before_the_contract(reviewer, manager, item, instrument):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    # Editing the contract takes the graph lock in pre_save, then updates its row: same order here.
    with advisory_lock_before_rows("governance_contract", GRAPH_LOCK):
        formalize(manager, item, instrument)
        entry = receipt(reviewer, item)
        service.accept(manager, item, entry, command(evidence="Acceptance term"))
        service.reverse(manager, item, entry, command())
        service.operate(manager, item, command(status="SUSPENDED", effective_on=date(2026, 1, 11)))


def test_reviewer_is_limited_to_the_provisional_receipt(reviewer, actor, item, instrument):
    formalize(actor, item, instrument)
    entry = receipt(reviewer, item)
    bounds = {"unit": "unit", "minimum_state": "NONE", "maximum_state": "NONE", "amount_state": "NONE"}
    refused = (
        lambda: service.supply_terms(reviewer, item, command(instrument=instrument, **bounds)),
        lambda: service.contract_ceiling(reviewer, item, command(instrument=instrument, amount_state="NONE")),
        lambda: service.operate(reviewer, item, command(status="SUSPENDED")),
        lambda: service.reverse(reviewer, item, entry, command()),
        lambda: service.accept(reviewer, item, entry, command(evidence="Acceptance term")),
    )
    for attempt in refused:
        with pytest.raises(PermissionDenied):
            attempt()
    assert item.consumptions.count() == 1 and not item.supply_terms.filter(created_by=reviewer).exists()


def test_neither_the_contract_manager_nor_the_governance_manager_receives(
    manager, governance_manager, item, instrument
):
    formalize(manager, item, instrument)
    with pytest.raises(PermissionDenied):
        receipt(manager, item)
    # The governance manager has no contract scope, so the item is not even in its scope.
    with pytest.raises(AcquisitionItem.DoesNotExist):
        receipt(governance_manager, item)
    assert not AcquisitionConsumption.objects.exists()


def test_the_person_who_recorded_a_receipt_cannot_accept_it(actor, item, instrument):
    formalize(actor, item, instrument)
    entry = receipt(actor, item)
    with translation.override("en"), pytest.raises(ValidationError, match="Someone other than"):
        service.accept(actor, item, entry, command(evidence="Acceptance term"))
    assert not AcquisitionAcceptance.objects.exists()


def test_item_page_names_who_can_act(client, actor, manager, user_factory, unit, item):
    RoleAssignment.objects.filter(user=actor).delete()
    client.force_login(manager)
    url = reverse("management:acquisition-item-detail", args=[item.pk])

    def names(label):
        return (
            re.search(rf"<dt>{label}</dt>\s*<dd>([^<]*)</dd>", client.get(url).content.decode())
            .group(1)
            .strip()
        )

    assert names("Provisional receipt") == "No one yet"
    user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit, username="rita.reviewer")
    assert names("Provisional receipt") == "rita.reviewer"
    assert names("Supply conditions") == names("Definitive acceptance") == "marco.manager"


def test_each_role_sees_its_own_commands_on_the_item_page(client, actor, reviewer, manager, item, instrument):
    formalize(manager, item, instrument)
    theirs, own = receipt(reviewer, item), receipt(actor, item)
    detail = reverse("management:acquisition-item-detail", args=[item.pk])

    def command_url(operation):
        return reverse("management:acquisition-execution-command", args=[item.pk, operation])

    client.force_login(reviewer)
    page = client.get(f"{reverse('management:acquisition-items')}?contract={item.contract_id}")
    assert page.status_code == 200 and detail in page.content.decode()
    page = client.get(detail).content.decode()
    assert command_url("consumptions") in page
    assert not any(command_url(path) in page for path in ("supply-terms", "contract-ceiling", "operations"))
    assert "?receipt=" not in page and "?original=" not in page
    client.force_login(manager)
    page = client.get(detail).content.decode()
    assert command_url("supply-terms") in page and command_url("consumptions") not in page
    assert f"?receipt={theirs.pk}" in page and f"?receipt={own.pk}" in page
    client.force_login(actor)
    page = client.get(detail).content.decode()
    assert f"?receipt={theirs.pk}" in page and f"?receipt={own.pk}" not in page


def test_users_who_cannot_publish_are_told_who_does(client, actor, manager, contract):
    catalogs, items = (
        reverse("management:acquisition-catalog-list"),
        f"{reverse('management:acquisition-item-edit')}?contract={contract.pk}",
    )
    client.force_login(manager)
    for url in (catalogs, items):
        assert "Ask a governance manager to publish a catalog" in client.get(url).content.decode()
    client.force_login(actor)
    assert "Create a catalog and upload its first version" in client.get(catalogs).content.decode()
    assert "Publish a catalog version first" in client.get(items).content.decode()


def test_a_reader_of_contract_items_cannot_open_the_item_forms(client, reviewer, item):
    client.force_login(reviewer)
    create = f"{reverse('management:acquisition-item-edit')}?contract={item.contract_id}"
    edit = reverse("management:acquisition-item-edit", args=[item.pk])
    for url in (create, edit):
        assert client.get(url).status_code == 403


def test_a_reader_of_contract_items_cannot_change_them(client, reviewer, item):
    with pytest.raises(PermissionDenied):
        catalog_service.save_item(reviewer, item, {"description": "Changed by the reviewer"})
    client.force_login(reviewer)
    url = f"/api/v1/portfolio/acquisition-items/{item.pk}/"
    assert client.get(url).status_code == 200
    result = client.patch(url, {"description": "Changed by the reviewer"}, content_type="application/json")
    assert result.status_code == 403
    item.refresh_from_db()
    assert item.description != "Changed by the reviewer"


def test_api_receipt_cannot_also_accept(client, reviewer, actor, item, instrument):
    formalize(actor, item, instrument)
    client.force_login(reviewer)
    result = client.post(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/consumptions/",
        {**command(quantity="2", evidence="Receipt", accept=True), "effective_on": str(DAY)},
        content_type="application/json",
    )
    assert result.status_code == 400, result.content
    assert "separately" in result.content.decode()
    assert not AcquisitionConsumption.objects.exists()


def test_adding_an_item_confirms_it_and_explains_the_base_date(client, actor, catalog, contract):
    version = publish_rows(actor, catalog, [row()])
    selected = version.acquisitioncatalogitem_set.get()
    client.force_login(actor)
    url = f"{reverse('management:acquisition-item-edit')}?contract={contract.pk}&select={selected.pk}"
    page = client.get(url).content.decode()
    assert "Date the price and quantities refer to." in page
    # The search for a source acquisition is a labelled field, not a bare input.
    assert re.search(
        r'<label[^>]*for="planned-search"[^>]*>[^<]+</label>\s*<input[^>]*id="planned-search"', page
    )
    response = client.post(url, {"description": "Support hours", "reference_date": "2026-01-10"}, follow=True)
    assert response.status_code == 200
    assert "Item added." in response.content.decode()


def test_execution_history_names_its_author(actor, manager, item, instrument, client):
    formalize(actor, item, instrument)
    actor.first_name, actor.last_name = "Elena", "Contracts"
    actor.save()
    receipt(actor, item)
    client.force_login(manager)
    page = client.get(
        reverse("management:acquisition-item-detail", args=[item.pk]) + "?history=consumptions"
    ).content.decode()
    assert 'data-label="Author">Elena Contracts</td>' in page
    assert f'data-label="Author">{actor.username}</td>' not in page


def test_receipt_waits_for_the_contract_ceiling_and_names_who_declares_it(
    client, actor, reviewer, manager, item, instrument
):
    RoleAssignment.objects.filter(user=actor).delete()
    bounds = {"unit": "unit", "minimum_state": "NONE", "maximum_state": "NONE", "amount_state": "NONE"}
    service.supply_terms(manager, item, command(instrument=instrument, **bounds))
    detail = reverse("management:acquisition-item-detail", args=[item.pk])
    ceiling = reverse("management:acquisition-execution-command", args=[item.pk, "contract-ceiling"])
    receive = reverse("management:acquisition-execution-command", args=[item.pk, "consumptions"])
    client.force_login(reviewer)
    page = client.get(detail).content.decode()
    assert "Pending before receipt: declare the contract ceiling — marco.manager" in page
    assert ceiling not in page and receive not in page and "disabled" in page
    client.force_login(manager)
    page = client.get(detail).content.decode()
    assert re.search(rf'<a href="{ceiling}[^"]*">Pending before receipt: declare the contract ceiling', page)
    service.contract_ceiling(manager, item, command(instrument=instrument, amount_state="NONE"))
    client.force_login(reviewer)
    page = client.get(detail).content.decode()
    assert "Pending before receipt" not in page and receive in page


def test_currency_is_prefilled_and_hidden_while_the_installation_uses_one(client, manager, item, instrument):
    from core.models import GovernanceSettings

    GovernanceSettings.objects.update(currency="BRL")
    url = reverse("management:acquisition-execution-command", args=[item.pk, "contract-ceiling"])
    client.force_login(manager)
    form = client.get(url).context["form"]
    assert form["currency"].is_hidden and form["currency"].value() == "BRL"
    values = command(instrument=instrument.pk, amount_state="DEFINED", maximum_amount="1000.00")
    response = client.post(url, {**values, "effective_on": DAY.isoformat()}, follow=True)
    assert "Contract ceiling recorded." in response.content.decode()
    assert item.contract.acquisition_ceilings.get().currency == "BRL"
    AcquisitionItem.objects.filter(pk=item.pk).update(currency="USD")
    form = client.get(url).context["form"]
    assert not form["currency"].is_hidden and form["currency"].label == "Currency"


def test_a_receipt_asks_the_contract_manager_to_accept_it(reviewer, manager, item, instrument):
    from core.models import Notification, NotificationSeverity
    from governance.models import ContractAssignment
    from work.models import Task, TaskStatus

    ContractAssignment.objects.create(contract=item.contract, role="MANAGER", name="Marco", user=manager)
    formalize(manager, item, instrument)

    def task(entry):
        return Task.objects.get(source_snapshot__responsibility_key=f"contratos:{entry.pk}:accept")

    first = receipt(reviewer, item)
    opened = task(first)
    assert opened.assignee == manager and opened.status not in (TaskStatus.DONE, TaskStatus.CANCELLED)
    assert str(opened.title) == f"Accept receipt · {item.original_item.code} · {item.contract.display_number}"
    notice = Notification.objects.get(recipient=manager, dedup_key__startswith="contract-receipt:")
    assert notice.severity == NotificationSeverity.ACTION and notice.read_at is None
    service.accept(manager, item, first, command(evidence="Acceptance term"))
    assert task(first).status == TaskStatus.DONE
    notice.refresh_from_db()
    assert notice.read_at is not None
    second = receipt(reviewer, item)
    assert task(second).status not in (TaskStatus.DONE, TaskStatus.CANCELLED)
    service.reverse(manager, item, second, command())
    assert task(second).status == TaskStatus.DONE


def test_acceptance_form_shows_the_receipt_and_commands_confirm(client, reviewer, manager, item, instrument):
    formalize(manager, item, instrument)
    entry = receipt(reviewer, item, amount=None)
    url = reverse("management:acquisition-execution-command", args=[item.pk, "acceptances"])
    client.force_login(manager)
    page = client.get(f"{url}?receipt={entry.pk}")
    html = page.content.decode()
    assert "Provisional receipt of 01/10/2026 by rita.reviewer: 2 × unit. Evidence: Acceptance 123." in html
    assert page.context["form"]["effective_on"].label == "Acceptance date"
    response = client.post(
        f"{url}?receipt={entry.pk}",
        {**command(evidence="Term"), "effective_on": DAY.isoformat()},
        follow=True,
    )
    assert "Definitive acceptance recorded: 2 × unit." in response.content.decode()


@pytest.mark.locale("pt-br")
def test_the_item_page_and_receipt_form_say_what_each_record_is(client, reviewer, manager, item, instrument):
    detail = reverse("management:acquisition-item-detail", args=[item.pk])
    client.force_login(manager)
    html = client.get(detail).content.decode()
    # The ceiling is masculine in Portuguese; the classification names the item before its status.
    assert re.search(r"<dt>Teto compartilhado do contrato</dt>\s*<dd>Não informado</dd>", html)
    assert re.search(
        rf"<dt>Classificação atual</dt>\s*<dd>{re.escape(str(item.original_item))} · A versão original é a atual",
        html,
    )
    formalize(manager, item, instrument)
    # The receipt form says which item it is for and what it may still take (free-text units carry no plural).
    client.force_login(reviewer)
    form = client.get(reverse("management:acquisition-execution-command", args=[item.pk, "consumptions"]))
    assert f"Item de aquisição: {item.original_item.code} — {item.description}" in form.context["description"]
    assert "Quantidade disponível: 10 × unit" in form.context["description"]
    receipt(reviewer, item, amount=None)
    client.force_login(manager)
    page = client.get(detail)
    assert page.context["date_label"] == "Data do recebimento" and "2 × unit" in page.content.decode()
    assert client.get(detail, {"history": "acceptances"}).context["date_label"] == "Data do aceite"
    assert client.get(detail, {"history": "operations"}).context["date_label"] == "Data de vigência"


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_the_acceptance_task_opens_and_closes_in_the_canonical_lock_order(
    reviewer, manager, item, instrument
):
    from governance.models import ContractAssignment
    from work.models import Task, TaskStatus

    ContractAssignment.objects.create(contract=item.contract, role="MANAGER", name="Marco", user=manager)
    formalize(manager, item, instrument)
    entry = receipt(reviewer, item)
    service.accept(manager, item, entry, command(evidence="Acceptance term"))
    task = Task.objects.get(source_snapshot__responsibility_key=f"contratos:{entry.pk}:accept")
    assert task.assignee == manager and task.status == TaskStatus.DONE


def test_reversing_an_already_reversed_receipt_says_so(actor, item, instrument, client):
    formalize(actor, item, instrument)
    original = receipt(actor, item)
    service.reverse(actor, item, original, command())
    original = AcquisitionConsumption.objects.get(pk=original.pk)
    with pytest.raises(ValidationError, match="already reversed"):
        service.reverse(actor, item, original, command())
    client.force_login(actor)
    page = client.post(
        f"{reverse('management:acquisition-execution-command', args=[item.pk, 'reversals'])}?original={original.pk}",
        {"request_key": str(uuid4()), "effective_on": DAY.isoformat(), "reason": "Again"},
    )
    assert page.status_code == 200
    assert "already reversed" in page.content.decode()
    assert AcquisitionConsumption.objects.filter(reversal_of=original).count() == 1
    api = client.post(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/reversals/",
        {
            "request_key": str(uuid4()),
            "effective_on": DAY.isoformat(),
            "reason": "Again",
            "original": str(original.pk),
        },
        content_type="application/json",
    )
    assert api.status_code == 400


def test_an_acceptance_task_shared_by_two_managers_keeps_its_holder_across_syncs(
    reviewer, manager, item, instrument, user_factory, unit
):
    from governance.models import ContractAssignment
    from work.models import Task, TaskStatus
    from work.reconciliation import reconcile_responsibilities

    second = user_factory(role=Role.CONTRACT_MANAGER, unit=unit, username="zoe.manager")
    ContractAssignment.objects.create(contract=item.contract, role="MANAGER", name="Marco", user=manager)
    ContractAssignment.objects.create(contract=item.contract, role="MANAGER", name="Zoe", user=second)
    formalize(manager, item, instrument)
    key = f"contratos:{receipt(reviewer, item).pk}:accept"
    tasks = Task.objects.filter(source_snapshot__responsibility_key=key)
    holder = tasks.get().assignee
    other = second if holder == manager else manager
    tasks.update(status=TaskStatus.IN_PROGRESS, status_note="Waiting for the supplier's acceptance term")
    # Daily full runs and partial runs for either manager (a save of a designation) leave the task alone.
    for user_ids in (None, {other.pk}, None, {holder.pk}, {other.pk}):
        reconcile_responsibilities(user_ids)
        task = tasks.get()
        assert (task.assignee, task.status, task.status_note) == (
            holder,
            TaskStatus.IN_PROGRESS,
            "Waiting for the supplier's acceptance term",
        ), user_ids
        assert set(task.source_snapshot["participant_ids"]) == {manager.pk, second.pk}


def test_a_follower_holding_the_acceptance_task_gives_it_to_a_manager_once_leads_sync(
    reviewer, manager, item, instrument, user_factory, unit
):
    from governance.models import ContractAssignment
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    ContractAssignment.objects.create(contract=item.contract, role="MANAGER", name="Marco", user=manager)
    formalize(manager, item, instrument)
    key = f"contratos:{receipt(reviewer, item).pk}:accept"
    tasks = Task.objects.filter(source_snapshot__responsibility_key=key)
    # The task was built from a follower's row (no lead synced then): the follower holds it.
    follower = user_factory(role=None, username="fay.follower")
    task = tasks.get()
    snapshot = {
        **task.source_snapshot,
        "participant_ids": [manager.pk, follower.pk],
        "automatic_follower_ids": [follower.pk],
    }
    tasks.update(assignee=follower, source_snapshot=snapshot)

    reconcile_responsibilities({manager.pk})  # a partial run that does not sync the follower

    assert tasks.get().assignee == manager


def _close(actor, contract, on=None):
    from datetime import datetime, time
    from unittest import mock

    from django.utils import timezone

    from governance.services.contracts import close_contract

    moment = timezone.make_aware(datetime.combine(on, time(12))) if on else timezone.now()
    with mock.patch.object(timezone, "now", return_value=moment):
        return close_contract(
            actor=actor, contract=contract, reason="Delivered.", objectives="Done.", lessons_learned="None."
        )


def test_a_closed_contract_refuses_new_terms_ceilings_items_and_operations(
    client, actor, reviewer, manager, item, instrument
):
    formalize(manager, item, instrument)
    entry = receipt(reviewer, item)
    _close(manager, item.contract)
    bounds = {"unit": "unit", "minimum_state": "NONE", "maximum_state": "NONE", "amount_state": "NONE"}
    refused = (
        lambda: service.supply_terms(manager, item, command(instrument=instrument, **bounds)),
        lambda: service.contract_ceiling(manager, item, command(instrument=instrument, amount_state="NONE")),
        lambda: service.operate(manager, item, command(status="SUSPENDED")),
        lambda: catalog_service.save_item(
            actor,
            AcquisitionItem(),
            {"contract": item.contract, "original_item": item.original_item, "reference_date": DAY},
        ),
        lambda: catalog_service.save_item(actor, item, {"description": "Edited after closing"}),
    )
    with translation.override("en"):
        for attempt in refused:
            with pytest.raises(ValidationError, match="A closed contract is read-only"):
                attempt()
    assert item.supply_terms.count() == 1 and not item.operations.exists()
    assert AcquisitionItem.objects.filter(contract=item.contract).count() == 1
    # The ledger of what was already received keeps settling.
    service.accept(manager, item, entry, command(evidence="Acceptance term"))
    service.reverse(manager, item, entry, command())

    client.force_login(manager)
    page = client.get(f"{reverse('management:acquisition-items')}?contract={item.contract_id}")
    assert page.context["can_edit"] is False
    detail_url = reverse("management:acquisition-item-detail", args=[item.pk])
    response = client.get(detail_url)
    assert response.status_code == 200
    for path in ("supply-terms", "contract-ceiling", "operations"):
        assert (
            reverse("management:acquisition-execution-command", args=[item.pk, path])
            not in response.content.decode()
        )
    # A receipt the closing missed is still offered to the reviewer.
    client.force_login(reviewer)
    response = client.get(detail_url)
    assert response.status_code == 200
    assert reverse("management:acquisition-execution-command", args=[item.pk, "consumptions"]) in (
        response.content.decode()
    )


def test_a_closed_contract_takes_receipts_dated_up_to_its_closing_day(reviewer, manager, item, instrument):
    formalize(manager, item, instrument)
    _close(manager, item.contract, on=date(2026, 1, 20))
    assert receipt(reviewer, item, effective_on=date(2026, 1, 20)).quantity == 2
    with translation.override("en"), pytest.raises(ValidationError, match="closed on"):
        receipt(reviewer, item, effective_on=date(2026, 1, 21))
    assert item.consumptions.count() == 1


def test_a_contract_closed_today_takes_a_receipt_dated_today(reviewer, manager, item, instrument):
    from django.utils import timezone

    formalize(manager, item, instrument)
    _close(manager, item.contract)
    assert receipt(reviewer, item, effective_on=timezone.localdate()).quantity == 2


def test_a_closed_contract_without_its_closing_record_refuses_receipts(reviewer, manager, item, instrument):
    from governance.models import Contract

    formalize(manager, item, instrument)
    Contract.objects.filter(pk=item.contract_id).update(status="CLOSED", active=False)
    with translation.override("en"), pytest.raises(ValidationError, match="A closed contract is read-only"):
        receipt(reviewer, item, effective_on=date(2026, 1, 15))
    assert not item.consumptions.exists()


def test_item_list_takes_the_analysis_scope_of_its_parent(client, actor, item, unit, other_unit):
    # Acquisition items carry a unit of measure, not an organizational unit.
    client.force_login(actor)
    url = "/api/v1/portfolio/acquisition-items/"
    for params, expected in (
        ({"scope_unit": unit.pk}, [str(item.pk)]),
        ({"scope_unit": unit.pk, "scope_mode": "own"}, [str(item.pk)]),
        ({"scope_unit": other_unit.pk}, []),
    ):
        response = client.get(url, params)
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["results"]] == expected


@pytest.mark.locale("en")
def test_an_item_amount_limit_and_the_shared_ceiling_need_the_same_currency(actor, item, instrument):
    def terms(currency):
        return command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="DEFINED",
            maximum_amount=Decimal("500"),
            currency=currency,
        )

    def ceiling(currency):
        return command(
            instrument=instrument, amount_state="DEFINED", maximum_amount=Decimal("1000"), currency=currency
        )

    service.contract_ceiling(actor, item, ceiling("BRL"))
    with pytest.raises(ValidationError, match="same currency"):
        service.supply_terms(actor, item, terms("USD"))
    assert not item.supply_terms.exists()
    service.supply_terms(actor, item, terms("BRL"))
    with pytest.raises(ValidationError, match="same currency"):
        service.contract_ceiling(actor, item, ceiling("USD"))
    receipt(actor, item, amount=Decimal("10"), currency="BRL")


@pytest.mark.locale("en")
def test_a_unit_price_keeps_four_places_and_a_negative_amount_says_so(actor, item, instrument):
    priced = AcquisitionItem(
        contract=item.contract,
        original_item=item.original_item,
        reference_date=DAY,
        currency="BRL",
        estimated_unit_price=Decimal("0.0825"),
    )
    priced.full_clean()
    formalize(actor, item, instrument)
    with pytest.raises(ValidationError, match="cannot be negative"):
        receipt(actor, item, amount=Decimal("-1"), currency="BRL")
    with pytest.raises(ValidationError, match="invalid precision"):
        receipt(actor, item, amount=Decimal("1.005"), currency="BRL")
    with pytest.raises(ValidationError, match="cannot be negative"):
        service.contract_ceiling(
            actor,
            item,
            command(
                instrument=instrument, amount_state="DEFINED", maximum_amount=Decimal("-5"), currency="BRL"
            ),
        )


def _bulk_receipts(actor, item, start, count):
    AcquisitionConsumption.objects.bulk_create(
        [
            AcquisitionConsumption(
                item=item,
                unit="unit",
                quantity=Decimal("1"),
                evidence="Receipt",
                reason="Received",
                effective_on=DAY + timedelta(days=start + index),
                request_key=uuid4(),
                created_by=actor,
            )
            for index in range(count)
        ]
    )


def _queries(fn):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        fn()
    return len(queries)


def test_the_ledger_replay_reads_the_ledger_once_whatever_its_size(actor, item, instrument):
    """S07-05: one pass with running totals; terms and operations are read once."""
    formalize(actor, item, instrument)
    _bulk_receipts(actor, item, 0, 2)
    few = _queries(lambda: service.validate_ledger(item.contract))
    _bulk_receipts(actor, item, 2, 6)
    assert _queries(lambda: service.validate_ledger(item.contract)) == few
    _bulk_receipts(actor, item, 8, 3)
    with pytest.raises(ValidationError, match="exceeds the maximum quantity"):
        service.validate_ledger(item.contract)


def test_the_item_api_list_builds_the_scope_once_per_request(actor, item, instrument, client):
    """S07-15: one scoped_items per request and the page's classifications at once."""
    formalize(actor, item, instrument)
    client.force_login(actor)
    url = "/api/v1/portfolio/acquisition-items/"

    def listed():
        response = client.get(url)
        assert response.status_code == 200
        return response.json()["results"]

    few = _queries(listed)
    for _ in range(4):
        AcquisitionItem.objects.create(
            contract=item.contract, original_item=item.original_item, reference_date=DAY
        )
    many = _queries(listed)
    rows = listed()
    assert len(rows) == 5
    assert {row["current_classification"]["status"] for row in rows} == {"Original version is current"}
    assert (many - few) / 4 <= 8
