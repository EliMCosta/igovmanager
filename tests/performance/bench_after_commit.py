"""Task reconciliation after contract imports; not collected by default.

Run: uv run pytest tests/performance/bench_after_commit.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Measures queries and wall time of a contract CSV import and a ledger CSV import, with the
reconciliation they queue (on-commit callbacks) included.
"""

import os
import time
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.utils import timezone

from core.models import OrganizationUnit, Role
from governance import models as m
from governance.services import finance_imports
from governance.services.imports import confirm_import, stage_csv

pytestmark = pytest.mark.django_db

CONTRACT_ROWS = int(os.environ.get("BENCH_CONTRACT_ROWS", "200"))
LEDGER_ROWS = int(os.environ.get("BENCH_LEDGER_ROWS", "1000"))
LEDGER_CONTRACTS = 50


def _measure(label, fn, capture):
    count = 0

    def counter(execute, *args):
        nonlocal count
        count += 1
        return execute(*args)

    with connection.execute_wrapper(counter):
        started = time.perf_counter()
        with capture(execute=True):
            fn()
        elapsed = (time.perf_counter() - started) * 1000
    print(f"BENCH {label}: {elapsed:.0f} ms, {count} queries")


def test_import_reconciliation(unit, user_factory, django_capture_on_commit_callbacks, settings):
    # The import deadlines and the ledger row cap would stop a large measured import.
    settings.IMPORT_MAX_SECONDS = settings.LEDGER_IMPORT_MAX_SECONDS = 3600
    settings.MAX_IMPORT_ROWS = settings.LEDGER_IMPORT_MAX_ROWS = 100_000
    OrganizationUnit.objects.get_or_create(code="TIC", defaults={"name": "TIC"})
    managers = [user_factory(role=Role.CONTRACT_MANAGER, unit=unit) for _ in range(10)]
    importer = managers[0]
    today = timezone.localdate()

    header = (
        "number;year;supplier_name;tax_id;tax_country;object;unit;manager;inspector;start_date;end_date;value"
    )
    lines = [
        f"B{i};{today.year};Supplier {i % 20};;;Object {i};TIC;Manager {i};Inspector {i};"
        f"{today - timedelta(days=200)};{today + timedelta(days=100)};1000.00"
        for i in range(CONTRACT_ROWS)
    ]
    content = "\n".join([header, *lines]).encode()
    batch = stage_csv(content, "bench.csv", importer)
    assert batch.status == "VALIDATED", batch.rows.filter(status="INVALID").first()
    _measure(
        f"contract import {CONTRACT_ROWS} rows",
        lambda: confirm_import(batch),
        django_capture_on_commit_callbacks,
    )

    supplier = m.Supplier.objects.create(legal_name="Ledger supplier")
    contracts = []
    for i in range(LEDGER_CONTRACTS):
        contract = m.Contract.objects.create(
            number=f"L{i}", year=today.year, object="Ledger", supplier=supplier, unit=unit
        )
        m.ContractInstrument.objects.create(
            contract=contract,
            instrument_type="ORIGINAL",
            sequence=0,
            start_date=today.replace(month=1, day=1),
            end_date=today + timedelta(days=300),
            value=Decimal("1000000"),
        )
        m.ContractAssignment.objects.create(
            contract=contract, role="MANAGER", user=managers[i % 10], name=f"Mgr {i}"
        )
        contracts.append(contract)
    header = "entry_type;reference;occurred_on;amount;contract"
    lines = [
        f"COMMITMENT;NE-{i};{today.year}-01-10;10;{contracts[i % LEDGER_CONTRACTS].display_number}"
        for i in range(LEDGER_ROWS)
    ]
    content = "\n".join([header, *lines]).encode()
    with django_capture_on_commit_callbacks(execute=True):
        pass
    results = []
    _measure(
        f"ledger import {LEDGER_ROWS} rows",
        lambda: results.extend(finance_imports.import_entries(importer, content, commit=True)),
        django_capture_on_commit_callbacks,
    )
    errors = [r for r in results if r.get("error")]
    print(f"BENCH ledger errors: {len(errors)} {errors[:1]}; entries: {m.FinancialEntry.objects.count()}")
