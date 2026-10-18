"""Budget and finance hot paths against ledger size; not collected by default.

Run: uv run pytest tests/performance/bench_finance.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Prints the median of BENCH_REPEAT (default 5) runs of: finance.alerts, accrual_rows, cash_rows and
carried_over, the management dashboard, and the contract and direct entry forms, per number of contracts
with HISTORY years of entries.
"""

import os
import statistics
import time
from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.services import finance
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case

pytestmark = pytest.mark.django_db

SIZES = tuple(int(size) for size in os.environ.get("BENCH_SIZES", "20,100,400").split(","))
REPEAT = int(os.environ.get("BENCH_REPEAT", "5"))
HISTORY = 5
APPROPRIATIONS = 40
ITEMS = 60
YEAR = timezone.localdate().year


def _measure(run):
    """Services run as in a request or job: under organization_locale, which reads the settings once."""
    from core.localization import organization_locale

    samples, queries = [], 0
    for _ in range(REPEAT):
        count = 0

        def counter(execute, *args):
            nonlocal count
            count += 1
            return execute(*args)

        with connection.execute_wrapper(counter):
            started = time.perf_counter()
            with organization_locale():
                run()
            samples.append((time.perf_counter() - started) * 1000)
        queries = count
    return statistics.median(samples), queries


def _get(client, url):
    assert client.get(url).status_code == 200


def _ledger(contract, appropriation, item, start):
    """HISTORY years of one commitment and monthly obligations and payments; the last two months unpaid."""
    entries = []
    for year in range(YEAR - HISTORY + 1, YEAR + 1):
        common = {"contract": contract, "fiscal_year": year, "appropriation": appropriation}
        if year == YEAR:
            common["budget_item"] = item
        entries.append(
            m.FinancialEntry(
                **common,
                entry_type="COMMITMENT",
                amount=Decimal("12000"),
                reference=f"NE-{start}-{year}",
                occurred_on=date(year, 1, 2),
            )
        )
        for month in range(1, 13):
            when = date(year, month, 10)
            entries.append(
                m.FinancialEntry(
                    **common,
                    entry_type="SETTLEMENT",
                    amount=Decimal("1000"),
                    reference=f"NL-{start}-{year}-{month}",
                    occurred_on=when,
                    accrual_period=when.replace(day=1),
                )
            )
            if month < 11:
                entries.append(
                    m.FinancialEntry(
                        **common,
                        entry_type="PAYMENT",
                        amount=Decimal("1000"),
                        reference=f"OB-{start}-{year}-{month}",
                        occurred_on=when,
                    )
                )
    return entries


def test_finance_cost_by_ledger_size(planning_case, unit, user_factory, client):
    *_, revision, _action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    seed = revision.planningbudgetitems.get()
    m.PlanningBudgetItem.objects.filter(pk=seed.pk).update(fiscal_year=YEAR)
    appropriations = QuerySet(m.BudgetAppropriation).bulk_create(
        [
            m.BudgetAppropriation(
                fiscal_year=YEAR,
                unit=unit,
                code=f"IT-{index:02}",
                name="IT services",
                initial_amount=Decimal("10000000"),
            )
            for index in range(APPROPRIATIONS)
        ]
    )
    seed.pk, seed.fiscal_year = None, YEAR
    items = []
    for index in range(ITEMS):
        clone = m.PlanningBudgetItem(
            **{
                field.attname: getattr(seed, field.attname)
                for field in m.PlanningBudgetItem._meta.concrete_fields
                if not field.primary_key
            }
        )
        clone.category, clone.appropriation = f"Line {index}", appropriations[index % APPROPRIATIONS]
        clone.planned_amount = Decimal("10000000")
        items.append(clone)
    items = QuerySet(m.PlanningBudgetItem).bulk_create(items)
    manager = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)
    supplier = m.Supplier.objects.create(legal_name="Bench supplier")
    created = 0
    for size in SIZES:
        for index in range(created, size):
            contract = m.Contract.objects.create(
                number=f"B-{index}", year=YEAR, object="Service", supplier=supplier, unit=unit
            )
            m.ContractInstrument.objects.create(
                contract=contract,
                instrument_type="ORIGINAL",
                sequence=0,
                start_date=date(YEAR - HISTORY + 1, 1, 1),
                end_date=date(YEAR + 1, 12, 31),
                value=Decimal("72000"),
            )
            QuerySet(m.FinancialEntry).bulk_create(
                _ledger(contract, appropriations[index % APPROPRIATIONS], items[index % ITEMS], index),
                batch_size=1000,
            )
        created = size
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("ANALYZE")
        contract = m.Contract.objects.get(number="B-0")
        results = {
            "alerts": _measure(lambda user=manager: finance.alerts(type(user).objects.get(pk=user.pk), YEAR)),
            "accrual_rows": _measure(
                lambda user=manager: finance.accrual_rows(type(user).objects.get(pk=user.pk), YEAR)
            ),
            "cash_rows": _measure(
                lambda user=manager: finance.cash_rows(type(user).objects.get(pk=user.pk), YEAR)
            ),
            "carried_over": _measure(
                lambda user=manager: finance.carried_over(type(user).objects.get(pk=user.pk), YEAR)
            ),
            "dashboard": _measure(lambda: _get(client, reverse("management:management-overview"))),
            "contract_form": _measure(
                lambda pk=contract.pk: _get(client, reverse("management:financial-create", args=[pk]))
            ),
            "direct_form": _measure(lambda: _get(client, reverse("management:finance-entry-create"))),
        }
        entries = m.FinancialEntry.objects.count()
        for name, (ms, queries) in results.items():
            print(f"contracts={size:>4} entries={entries:>6} {name:<13} ms={ms:8.1f} queries={queries}")
