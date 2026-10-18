"""Locks first, then re-read: writes see what a request committed while they waited for the locks.

SQLite cannot interleave two requests: ``commits_while_waiting_for_the_graph`` commits the other
request at the first task-graph lock request. The PostgreSQL tests check the lock order itself.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone

from core.models import GovernanceSettings
from governance import models as m
from governance.services.contracts import close_contract
from tests.support.client import refused_post
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry
from tests.support.contract_integrity import measured_contract as _measured_contract
from tests.support.lock_order import (
    GRAPH_LOCK,
    advisory,
    commits_while_waiting_for_the_graph,
    race_with_lock_holder,
    requested_in_order,
    row_lock,
)

contract_case = _contract_case
measured_contract = _measured_contract
pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]
TODAY = timezone.localdate()
TOPOLOGY_LOCK = 734_821_048
CLOSED_MESSAGE = "A closed contract is read-only; reopen it to make changes."


def _close(actor, contract):
    return lambda: close_contract(
        actor=actor,
        contract=m.Contract.objects.get(pk=contract.pk),
        reason="Done",
        objectives="Delivered",
        lessons_learned="Lessons",
    )


def _messages(response):
    from django.contrib.messages import get_messages

    return [str(message) for message in get_messages(response.wsgi_request)]


def _edit_data(contract):
    return {
        "number": contract.number,
        "year": contract.year,
        "object": "Edited subject",
        "supplier": contract.supplier_id,
        "unit": contract.unit_id,
        "status": contract.status,
        "phase": contract.phase,
        "renewal_decision": contract.renewal_decision,
    }


def _appropriation(unit, code="IT-01", amount="1000"):
    return m.BudgetAppropriation.objects.create(
        fiscal_year=TODAY.year, unit=unit, code=code, name="IT services", initial_amount=Decimal(amount)
    )


def _commitment(appropriation, amount="100", reference="NE-1"):
    return m.FinancialEntry.objects.create(
        supplier=m.Supplier.objects.get_or_create(legal_name="Direct supplier")[0],
        appropriation=appropriation,
        description="Subscription",
        entry_type="COMMITMENT",
        amount=Decimal(amount),
        reference=reference,
        occurred_on=TODAY,
        fiscal_year=TODAY.year,
    )


def _movement(appropriation, kind="SUPPLEMENT", amount="5", **values):
    return m.BudgetMovement.objects.create(
        appropriation=appropriation,
        kind=kind,
        amount=Decimal(amount),
        occurred_on=TODAY,
        reference=values.pop("reference", "M-1"),
        reason="Budget act",
        **values,
    )


def test_contract_edit_does_not_reopen_a_contract_closed_while_it_waited(client, contract_case):
    actor, _, contract = contract_case
    client.force_login(actor)
    with commits_while_waiting_for_the_graph(
        _close(actor, contract), "governance.management_views.contracts"
    ):
        response = client.post(reverse("management:contract-edit", args=[contract.pk]), _edit_data(contract))
    # The refusal also rolls back the close it simulated: its transaction stands for the other request.
    assert refused_post(response), response
    assert CLOSED_MESSAGE in _messages(response)


def test_contract_edit_keeps_the_term_an_addendum_set_while_it_waited(client, contract_case):
    actor, _, contract = contract_case
    end = TODAY + timedelta(days=700)

    def addendum():
        m.ContractInstrument.objects.create(
            contract=m.Contract.objects.get(pk=contract.pk),
            instrument_type="ADDENDUM",
            sequence=1,
            start_date=TODAY,
            end_date=end,
            value=Decimal("5000"),
        )

    client.force_login(actor)
    with commits_while_waiting_for_the_graph(addendum, "governance.management_views.contracts"):
        response = client.post(reverse("management:contract-edit", args=[contract.pk]), _edit_data(contract))
    assert response.status_code == 302
    contract.refresh_from_db()
    assert (contract.object, contract.current_end_date, contract.current_value) == (
        "Edited subject",
        end,
        Decimal("5000"),
    )


def test_instrument_page_refuses_a_contract_closed_while_it_waited(client, contract_case):
    actor, _, contract = contract_case
    client.force_login(actor)
    with commits_while_waiting_for_the_graph(
        _close(actor, contract), "governance.management_views.contracts"
    ):
        response = client.post(
            reverse("management:instrument-create", args=[contract.pk]),
            {"instrument_type": "ADDENDUM", "sequence": 1, "end_date": TODAY + timedelta(days=500)},
        )
    assert refused_post(response), response
    assert CLOSED_MESSAGE in _messages(response)
    assert not contract.instruments.filter(instrument_type="ADDENDUM").exists()


def test_instrument_api_refuses_a_contract_closed_while_it_waited(client, contract_case):
    actor, _, contract = contract_case
    client.force_login(actor)
    with commits_while_waiting_for_the_graph(_close(actor, contract), "governance.api"):
        response = client.post(
            "/api/v1/portfolio/contracts/instruments/",
            {"contract": str(contract.pk), "instrument_type": "ADDENDUM", "sequence": 1},
            content_type="application/json",
        )
    assert response.status_code == 400, response.content
    assert CLOSED_MESSAGE in response.content.decode()
    assert not contract.instruments.filter(instrument_type="ADDENDUM").exists()


def test_an_instrument_saved_with_a_stale_contract_leaves_it_closed(contract_case):
    actor, _, contract = contract_case
    stale = m.Contract.objects.get(pk=contract.pk)
    _close(actor, contract)()
    m.ContractInstrument.objects.create(
        contract=stale, instrument_type="ADDENDUM", sequence=1, end_date=TODAY + timedelta(days=500)
    )
    contract.refresh_from_db()
    assert (contract.status, contract.active, contract.phase) == ("CLOSED", False, "CLOSED")


def test_a_commitment_through_a_stale_contract_is_refused_after_its_close(contract_case):
    actor, _, contract = contract_case
    stale = m.Contract.objects.get(pk=contract.pk)
    _close(actor, contract)()
    with pytest.raises(ValidationError, match="A closed contract only takes"):
        financial_entry(stale, "COMMITMENT", "50", "NE-LATE")
    assert m.Contract.objects.get(pk=contract.pk).committed_amount == 0


def test_a_movement_checks_the_initial_amount_under_its_lock(unit):
    appropriation = _appropriation(unit)
    _commitment(appropriation, "400")
    stale = m.BudgetAppropriation.objects.get(pk=appropriation.pk)
    m.BudgetAppropriation.objects.filter(pk=appropriation.pk).update(initial_amount=Decimal("500"))
    with pytest.raises(ValidationError, match="cannot fall below what is committed"):
        _movement(stale, kind="REDUCTION", amount="600")
    fresh = m.BudgetAppropriation.objects.get(pk=appropriation.pk)
    assert fresh.authorized() >= fresh.committed()


@pytest.fixture
def requests(monkeypatch):
    events = []
    original = QuerySet.select_for_update

    def select_for_update(self, *args, **kwargs):
        events.append(f"row:{self.model._meta.model_name}")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "select_for_update", select_for_update)
    monkeypatch.setattr("work.project_services.lock_graph", lambda: events.append("graph"))
    return events


def test_budget_writes_request_the_graph_before_the_appropriation_rows(unit, requests):
    first, second = _appropriation(unit, "A-1"), _appropriation(unit, "A-2", "0")
    writes = {
        "movement": lambda: _movement(first, kind="TRANSFER", target=second),
        "edit": lambda: (setattr(first, "name", "Renamed"), first.save()),
    }
    for name, write in writes.items():
        requests.clear()
        write()
        rows = requests.index("row:budgetappropriation")
        assert "graph" in requests[:rows], (name, requests)


@pytest.mark.postgres
def test_budget_and_monetary_writes_request_the_graph_before_their_rows(unit):
    first = _appropriation(unit, "A-1")
    second = _appropriation(unit, "A-2", "0")
    settings = GovernanceSettings.load()

    def edit():
        first.name = "Renamed"
        first.save()

    def settings_edit():
        settings.organization_name = "Renamed organization"
        settings.save()

    def instrument():
        # A monetary model with no lock of its own: only TimeStampedUUIDModel.save orders it.
        supplier = m.Supplier.objects.create(legal_name="Instrument supplier")
        contract = m.Contract.objects.create(
            number="LOCK-1", year=2026, object="Service", supplier=supplier, unit=unit
        )
        with requested_in_order(
            advisory(GRAPH_LOCK), row_lock("governance_governancesettings"), "instrument: settings row"
        ):
            m.ContractInstrument.objects.create(contract=contract, instrument_type="ORIGINAL", sequence=0)

    for table, write in (
        ("governance_budgetappropriation", lambda: _movement(first, kind="TRANSFER", target=second)),
        ("governance_budgetappropriation", edit),
        ("governance_governancesettings", lambda: _appropriation(unit, "A-3")),
        ("governance_governancesettings", settings_edit),
    ):
        with requested_in_order(advisory(GRAPH_LOCK), row_lock(table), f"{table} row before the graph"):
            write()
    instrument()


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_movement_waits_for_a_commitment_on_the_same_appropriation(unit):
    appropriation = _appropriation(unit)
    race_with_lock_holder(
        lambda: _commitment(appropriation, "400"),
        lambda: _movement(m.BudgetAppropriation.objects.get(pk=appropriation.pk), "REDUCTION", "100"),
    )
    fresh = m.BudgetAppropriation.objects.get(pk=appropriation.pk)
    assert (fresh.authorized(), fresh.committed()) == (Decimal("900"), Decimal("400"))


def _nodes():
    return [
        m.TopologyNode.objects.create(kind=m.NodeKind.CI, label=label) for label in ("Server A", "Server B")
    ]


@pytest.mark.postgres
def test_a_topology_edge_takes_the_closure_lock_before_its_cycle_check():
    first, second = _nodes()
    reads = lambda sql, params: '"governance_topologyreachability"' in sql and sql.startswith("SELECT")  # noqa: E731
    with requested_in_order(advisory(TOPOLOGY_LOCK), reads, "cycle check before the closure lock"):
        m.TopologyEdge.objects.create(source=first, target=second, relation=m.RelationKind.HOSTED_ON)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_opposite_topology_edges_saved_together_cannot_form_a_cycle():
    first, second = _nodes()

    def opposite():
        with pytest.raises(ValidationError, match="cycle"):
            m.TopologyEdge.objects.create(source=second, target=first, relation=m.RelationKind.HOSTED_ON)

    race_with_lock_holder(
        lambda: m.TopologyEdge.objects.create(source=first, target=second, relation=m.RelationKind.HOSTED_ON),
        opposite,
    )
    assert m.TopologyEdge.objects.count() == 1


def test_a_monitoring_record_edit_does_not_revert_a_submit_committed_while_it_waited(
    client, measured_contract
):
    from tests.support.contract_integrity import month_period

    actor, contract, current, _ = measured_contract
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=actor,
        **month_period(current.period_start),
        summary="Draft",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT",
    )

    def submit():
        m.ContractPerformanceReview.objects.filter(pk=review.pk).update(state="REVIEW")

    client.force_login(actor)
    with commits_while_waiting_for_the_graph(submit, "governance.management_views.contracts"):
        response = client.post(
            reverse("management:contract-review-edit", args=[contract.pk, review.pk]),
            {
                "kind": "PERIODIC",
                **{key: value.isoformat() for key, value in month_period(current.period_start).items()},
                "summary": "Edited while it was submitted",
                "gross_amount": "1000",
                "recommendation": "ACCEPT",
                "measurements": [str(current.pk)],
            },
        )
    assert refused_post(response), response
    assert "Only editable monitoring records can be changed." in _messages(response)


def test_admin_save_refuses_a_contract_closed_while_it_waited(contract_case, rf):
    from django.contrib import admin
    from django.core.exceptions import PermissionDenied

    actor, _, contract = contract_case
    request = rf.post("/admin/")
    request.user = actor
    contract_admin = admin.site._registry[m.Contract]
    edited = m.Contract.objects.get(pk=contract.pk)
    edited.object = "Edited in the admin"

    with (
        commits_while_waiting_for_the_graph(_close(actor, contract), "governance.admin"),
        pytest.raises(PermissionDenied, match="A closed contract is read-only"),
    ):
        contract_admin.save_model(request, edited, None, True)


def test_admin_contract_save_keeps_the_term_an_addendum_set_while_it_waited(contract_case, rf):
    from django.contrib import admin

    actor, _, contract = contract_case
    end = TODAY + timedelta(days=700)

    def addendum():
        m.ContractInstrument.objects.create(
            contract=m.Contract.objects.get(pk=contract.pk),
            instrument_type="ADDENDUM",
            sequence=1,
            start_date=TODAY,
            end_date=end,
            value=Decimal("5000"),
        )

    request = rf.post("/admin/")
    request.user = actor
    edited = m.Contract.objects.get(pk=contract.pk)
    edited.object = "Edited in the admin"
    with commits_while_waiting_for_the_graph(addendum, "governance.admin"):
        admin.site._registry[m.Contract].save_model(request, edited, None, True)
    contract.refresh_from_db()
    assert (contract.object, contract.current_end_date, contract.current_value) == (
        "Edited in the admin",
        end,
        Decimal("5000"),
    )


def test_admin_contract_save_keeps_the_renewal_reset_an_extension_made_while_it_waited(contract_case, rf):
    """The renewal fields are editable in the admin, but one the user left alone comes from the committed row."""
    from types import SimpleNamespace

    from django.contrib import admin

    actor, _, contract = contract_case
    m.Contract.objects.filter(pk=contract.pk).update(renewal_decision="RENEW", renewal_started_at=TODAY)

    def extension():
        m.ContractInstrument.objects.create(
            contract=m.Contract.objects.get(pk=contract.pk),
            instrument_type="ADDENDUM",
            sequence=1,
            start_date=TODAY,
            end_date=TODAY + timedelta(days=700),
            value=Decimal("1000"),
        )

    request = rf.post("/admin/")
    request.user = actor
    edited = m.Contract.objects.get(pk=contract.pk)
    edited.object = "Edited in the admin"
    form = SimpleNamespace(
        fields=dict.fromkeys(["object", "renewal_decision", "renewal_started_at"]), changed_data=["object"]
    )
    with commits_while_waiting_for_the_graph(extension, "governance.admin"):
        admin.site._registry[m.Contract].save_model(request, edited, form, True)
    contract.refresh_from_db()
    assert (contract.object, contract.renewal_decision, contract.renewal_started_at) == (
        "Edited in the admin",
        "UNDECIDED",
        None,
    )


def test_admin_monitoring_record_save_does_not_revert_a_submit_committed_while_it_waited(
    measured_contract, rf
):
    from django.contrib import admin
    from django.core.exceptions import PermissionDenied

    from tests.support.contract_integrity import month_period

    actor, contract, current, _ = measured_contract
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=actor,
        **month_period(current.period_start),
        summary="Draft",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT",
    )

    def submit():
        m.ContractPerformanceReview.objects.filter(pk=review.pk).update(state="REVIEW")

    request = rf.post("/admin/")
    request.user = actor
    edited = m.ContractPerformanceReview.objects.get(pk=review.pk)
    edited.summary = "Edited while it was submitted"
    with (
        commits_while_waiting_for_the_graph(submit, "governance.admin"),
        pytest.raises(PermissionDenied, match="Only editable monitoring records can be changed."),
    ):
        admin.site._registry[m.ContractPerformanceReview].save_model(request, edited, None, True)
    review.refresh_from_db()
    assert (review.state, review.summary) == ("REVIEW", "Draft")


def test_admin_measurement_save_refuses_an_approval_committed_while_it_waited(measured_contract, rf):
    from django.contrib import admin
    from django.core.exceptions import PermissionDenied

    actor, _, current, _ = measured_contract
    m.IndicatorMeasurement.objects.filter(pk=current.pk).update(state="REVIEW")

    def approve():
        m.IndicatorMeasurement.objects.filter(pk=current.pk).update(state="APPROVED")

    request = rf.post("/admin/")
    request.user = actor
    edited = m.IndicatorMeasurement.objects.get(pk=current.pk)
    edited.actual_value = Decimal("95")
    with (
        commits_while_waiting_for_the_graph(approve, "governance.admin"),
        pytest.raises(PermissionDenied, match="Only editable measurements can be changed."),
    ):
        admin.site._registry[m.IndicatorMeasurement].save_model(request, edited, None, True)
    current.refresh_from_db()
    assert (current.state, current.actual_value) == ("APPROVED", Decimal("80"))
