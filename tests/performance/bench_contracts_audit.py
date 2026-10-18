"""Contracts-audit hot paths (W3-12); not collected by default.

Run: uv run pytest tests/performance/bench_contracts_audit.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Prints the median wall time of BENCH_REPEAT (default 5) runs and the queries of the last one.
"""

import os
import statistics
import time
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection
from django.utils import timezone

from core.models import Role
from governance import models as m
from tests.support.acquisitions import actor, catalog, private_media, publish_rows, row  # noqa: F401
from tests.support.contract_integrity import contract_case  # noqa: F401
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case

pytestmark = pytest.mark.django_db

REPEAT = int(os.environ.get("BENCH_REPEAT", "5"))


def _measure(label, run, repeat=REPEAT):
    samples, queries = [], 0
    for _ in range(repeat):
        count = 0

        def counter(execute, *args):
            nonlocal count
            count += 1
            return execute(*args)

        with connection.execute_wrapper(counter):
            started = time.perf_counter()
            run()
            samples.append((time.perf_counter() - started) * 1000)
        queries = count
    print(f"BENCH {label}: {statistics.median(samples):.1f} ms, {queries} queries", flush=True)


def _analyze():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.status_code
    return response


def _contracts(unit, count, *, days=60, prefix="C"):
    supplier = m.Supplier.objects.create(legal_name=f"Supplier {prefix}")
    contracts = []
    for index in range(count):
        contract = m.Contract.objects.create(
            number=f"{prefix}{index}", year=2026, object=f"Object {index}", supplier=supplier, unit=unit
        )
        m.Contract.objects.filter(pk=contract.pk).update(
            current_end_date=timezone.localdate() + timedelta(days=days + index), current_value=Decimal("10")
        )
        contracts.append(contract)
    return contracts


def test_contract_list_api_and_alerts(unit, user_factory, client):
    """S01-19, S09-13: contract list page (30 rows), contract API (50 rows), renewal alerts job."""
    from governance.services.contracts import schedule_renewal_alerts

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    designees = [user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit) for _ in range(3)]
    for contract in _contracts(unit, 60):
        for user in designees:
            m.ContractAssignment.objects.create(
                contract=contract, role="INSPECTOR", name=user.username, user=user
            )
    _analyze()
    client.force_login(manager)
    _measure("contract list page, 30 rows", lambda: _get(client, "/manage/portfolio/contracts/"))
    _measure("contract API list, 50 rows", lambda: _get(client, "/api/v1/portfolio/contracts/"))
    schedule_renewal_alerts()
    _measure("renewal alerts re-run, 60 contracts x 3 designees", schedule_renewal_alerts)


def test_appropriation_api_list(unit, user_factory, client):
    """S03-18: appropriation API list, 50 rows with movements and commitments."""
    year = timezone.localdate().year
    for index in range(50):
        appropriation = m.BudgetAppropriation.objects.create(
            fiscal_year=year, unit=unit, code=f"AP-{index:02}", name="IT", initial_amount=Decimal("1000")
        )
        m.FinancialEntry.objects.create(
            entry_type="COMMITMENT",
            appropriation=appropriation,
            supplier=m.Supplier.objects.get_or_create(legal_name="Direct")[0],
            amount=Decimal("10"),
            reference=f"NE-{index}",
            description="Expense",
            occurred_on=date(year, 1, 2),
            fiscal_year=year,
        )
    _analyze()
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    _measure(
        "appropriation API list, 50 rows", lambda: _get(client, "/api/v1/management/finance/appropriations/")
    )


def test_procurement_and_lot_lists(planning_case, client):
    """S06-14: procurement and lot list pages, 30 rows."""
    manager, *_, need, _, _action = planning_case
    made = m.PlanningProcurement.objects.bulk_create(
        [
            m.PlanningProcurement(
                demand=need.inventory_item,
                title=f"Bench procurement {index}",
                fiscal_year=2026,
                pca_reference=f"BENCH-{index}",
                external_url="https://example.org/p",
            )
            for index in range(40)
        ]
    )
    m.ProcurementLot.objects.bulk_create(
        [m.ProcurementLot(procurement=record, number=1, title=f"Lot of {record.title}") for record in made]
    )
    _analyze()
    client.force_login(manager)
    _measure(
        "procurement list page, 30 rows",
        lambda: _get(client, "/manage/management/planning/value/procurements/"),
    )
    _measure("lot list page, 30 rows", lambda: _get(client, "/manage/management/planning/value/lots/"))


@pytest.fixture
def acquisition_contract(actor, catalog, unit):  # noqa: F811
    from governance.acquisition_models import AcquisitionItem
    from governance.services import acquisition_execution as execution
    from governance.services import acquisitions as service

    day = date(2026, 1, 10)

    def command(**values):
        return {"request_key": uuid4(), "effective_on": day, "reason": "Documented decision", **values}

    contract = m.Contract.objects.create(
        number="AQ1",
        year=2026,
        object="Supplies",
        supplier=m.Supplier.objects.create(legal_name="S"),
        unit=unit,
    )
    instrument = m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        signed_at=date(2020, 1, 1),
        start_date=date(2020, 1, 1),
        end_date=date(2035, 12, 31),
    )
    version = publish_rows(actor, catalog, [row()])
    original = version.acquisitioncatalogitem_set.get()
    first = service.save_item(
        actor, AcquisitionItem(), {"contract": contract, "original_item": original, "reference_date": day}
    )
    execution.contract_ceiling(actor, first, command(instrument=instrument, amount_state="NONE"))
    return contract, instrument, original, command


def _supply(actor, item, instrument, command):  # noqa: F811
    from governance.services import acquisition_execution as execution

    execution.supply_terms(
        actor,
        item,
        command(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="NONE",
            amount_state="NONE",
        ),
    )


def test_acquisition_item_api_list(actor, acquisition_contract, client):  # noqa: F811
    """S07-15: acquisition items API list, 50 items."""
    from governance.acquisition_models import AcquisitionItem

    contract, instrument, original, command = acquisition_contract
    for _ in range(49):
        AcquisitionItem.objects.create(
            contract=contract, original_item=original, reference_date=date(2026, 1, 10)
        )
    for item in AcquisitionItem.objects.filter(contract=contract):
        _supply(actor, item, instrument, command)
    _analyze()
    client.force_login(actor)
    _measure(
        "acquisition item API list, 50 items", lambda: _get(client, "/api/v1/portfolio/acquisition-items/")
    )


@pytest.mark.parametrize("receipts", [600, 2400])
def test_validate_ledger(actor, acquisition_contract, receipts):  # noqa: F811
    """S07-05: validate_ledger, 10 items, one receipt a day."""
    from governance.acquisition_models import AcquisitionConsumption, AcquisitionItem
    from governance.services import acquisition_execution as execution

    contract, instrument, original, command = acquisition_contract
    for _ in range(9):
        AcquisitionItem.objects.create(
            contract=contract, original_item=original, reference_date=date(2026, 1, 10)
        )
    items = list(AcquisitionItem.objects.filter(contract=contract))
    for item in items:
        _supply(actor, item, instrument, command)
    AcquisitionConsumption.objects.bulk_create(
        [
            AcquisitionConsumption(
                item=items[index % len(items)],
                unit="unit",
                quantity=Decimal("1"),
                evidence="bulk",
                reason="bulk",
                effective_on=date(2026, 1, 10) + timedelta(days=index),
                request_key=uuid4(),
                created_by=actor,
            )
            for index in range(receipts)
        ]
    )
    _analyze()
    _measure(f"validate_ledger, {receipts} receipts x 10 items", lambda: execution.validate_ledger(contract))


def test_open_responsibilities_of_an_inspector(unit, user_factory):
    """S04-22: collect_open_responsibilities of an inspector designated on 40 contracts."""
    from governance.services.responsibilities import collect_open_responsibilities

    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    for contract in _contracts(unit, 40, days=400):
        m.ContractInstrument.objects.create(
            contract=contract,
            instrument_type="ORIGINAL",
            sequence=0,
            start_date=date(2025, 1, 1),
            end_date=date(2027, 12, 31),
            value=1000,
        )
        m.ContractAssignment.objects.create(
            contract=contract, role="INSPECTOR", user=inspector, name="Inspector"
        )
        m.ContractPerformanceReview.objects.bulk_create(
            [
                m.ContractPerformanceReview(
                    contract=contract,
                    prepared_by=inspector,
                    kind="PERIODIC",
                    period_start=date(2026, 1, 1) + timedelta(days=31 * month),
                    period_end=date(2026, 1, 31) + timedelta(days=31 * month),
                    summary="m",
                    gross_amount=Decimal("100"),
                    recommendation="ACCEPT",
                    state="APPROVED",
                )
                for month in range(3)
            ]
        )
    _analyze()
    _measure(
        "collect_open_responsibilities, 40 inspected contracts",
        lambda: collect_open_responsibilities(inspector),
    )


def test_plan_budget_checks(planning_case):
    """S08-11: committed_budget_issues and plan_issues, 40 budget items at revision depth 4."""
    from governance.services import planning
    from governance.services.planning_assurance import committed_budget_issues, plan_issues
    from tests.support.planning import _approve_plan, _decision

    manager, approver, _, _, _, revision, action = planning_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-BENCH-1"))
    previous = revision
    for _ in range(2):
        nxt = planning.create_plan_revision(revision.plan, manager)
        m.ICTPlanRevision.objects.filter(pk=previous.pk).update(state="SUPERSEDED")
        m.ICTPlanRevision.objects.filter(pk=nxt.pk).update(state="APPROVED")
        m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=nxt)
        previous = nxt
    draft = planning.create_plan_revision(revision.plan, manager)
    draft_action = draft.planningactions.get(code=action.code)
    m.PlanningBudgetItem.objects.bulk_create(
        [
            m.PlanningBudgetItem(
                plan_revision=draft,
                action=draft_action,
                fiscal_year=draft.start_date.year,
                category=f"Line {index}",
                expense_nature="3.3.90.40",
                planned_amount=Decimal("10"),
            )
            for index in range(39)
        ]
    )
    _analyze()
    _measure("committed_budget_issues, 40 items, depth 4", lambda: committed_budget_issues(draft))
    _measure("plan_issues, 40 items, depth 4", lambda: plan_issues(draft))


@pytest.fixture
def charged_plan(planning_case, contract_case):  # noqa: F811
    from tests.support.planning_workspace import charged as charged_fixture

    return charged_fixture.__wrapped__(planning_case, contract_case)


def test_execution_items_and_panel(charged_plan):
    """W3-9 carry-overs: contract_execution_items with 20 committed items after two revisions, the entry
    save that reads it, and the execution panel of the plan."""
    from django.db.models import QuerySet

    from governance.services import planning_workspace
    from governance.services.contracts import contract_execution_items
    from tests.support.contract_integrity import financial_entry
    from tests.support.planning_workspace import revise

    manager, _approver, revision, action, item, contract = charged_plan
    fields = {
        field.attname: getattr(item, field.attname)
        for field in m.PlanningBudgetItem._meta.concrete_fields
        if not field.primary_key
    }
    lines = QuerySet(m.PlanningBudgetItem).bulk_create(
        [m.PlanningBudgetItem(**{**fields, "category": f"Line {index}"}) for index in range(19)]
    )
    for index, line in enumerate([item, *lines]):
        financial_entry(
            contract, "COMMITMENT", "1000", f"NE-{index}", budget_item=line, fiscal_year=item.fiscal_year
        )
    current = revise(revise(revision, manager), manager)
    m.PlanningMonitoringPeriod.objects.filter(plan_revision=current).update(state="APPROVED")
    target = current.planningbudgetitems.get(category=item.category)
    _analyze()
    _measure(
        "contract_execution_items, 20 committed items, depth 3",
        lambda: list(contract_execution_items(contract, item.fiscal_year)),
    )
    counter = iter(range(10_000))
    _measure(
        "settlement save, 20 committed items, depth 3",
        lambda: financial_entry(
            contract,
            "SETTLEMENT",
            "1",
            f"NL-{next(counter)}",
            budget_item=target,
            fiscal_year=item.fiscal_year,
        ),
    )
    cycles = m.PlanningCycle.objects.filter(pk=revision.plan.cycle_id)
    _measure(
        "execution_panel, one plan, depth 3", lambda: planning_workspace.execution_panel(manager, cycles)
    )
