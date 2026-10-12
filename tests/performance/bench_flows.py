"""Configurable flow engine benchmark; not collected by default.

Run: BENCH_LABEL=pg uv run pytest tests/performance/bench_flows.py -n0 -s --ds=tests.settings.postgres
(with the POSTGRES_* variables). Writes performance-results/flows-<label>.json.
BENCH_FLOW_SIZES (default "100,1000") sets the number of running flows.
"""

import json
import os
import time
from datetime import date
from pathlib import Path

import pytest
from django.db import connection
from django.db.models import QuerySet

from core.models import Role
from governance.models import Contract, Supplier
from work import flows
from work.flow_models import FlowRun, FlowTemplate, FlowTemplateStep

pytestmark = pytest.mark.django_db

SIZES = tuple(int(size) for size in os.environ.get("BENCH_FLOW_SIZES", "100,1000").split(","))
STEPS = 11
MONDAY = date(2026, 10, 5)
RESULTS = Path(__file__).resolve().parents[2] / "performance-results"


def _timed(fn):
    count = 0

    def counter(execute, *args):
        nonlocal count
        count += 1
        return execute(*args)

    with connection.execute_wrapper(counter):
        started = time.perf_counter()
        result = fn()
        elapsed = time.perf_counter() - started
    return {"ms": round(elapsed * 1000, 1), "queries": count, "result": result}


def test_flow_engine_scaling(unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    flows.save_template(
        FlowTemplate(flow_type="contract-renewal", name="Bench", safety_margin_days=5, is_default=True),
        [
            {"instance": FlowTemplateStep(position=i, title=f"Step {i}", duration_days=3, assignee=manager)}
            for i in range(1, STEPS + 1)
        ],
    )
    supplier = Supplier.objects.create(legal_name="Bench S.A.", tax_id="11222333000181", tax_country="BR")
    report = {"steps": STEPS, "sizes": {}}
    created = 0
    for size in SIZES:
        # Seeding contracts bypasses the audited bulk_create; flows start through the real service.
        QuerySet(Contract).bulk_create(
            [
                Contract(
                    number=str(created + i),
                    year=2026,
                    object="Bench",
                    supplier=supplier,
                    unit=unit,
                    current_end_date=date(2027, 3, 1),
                    renewal_decision="RENEW",
                )
                for i in range(size - created)
            ],
            batch_size=500,
        )
        contracts = list(
            Contract.objects.exclude(
                pk__in=list(FlowRun.objects.values_list("subject_id", flat=True))
            ).order_by("pk")[: size - created]
        )
        started = time.perf_counter()
        for contract in contracts:
            flows.start_run(actor=manager, flow_type_code="contract-renewal", subject=contract, today=MONDAY)
        start_ms = (time.perf_counter() - started) * 1000
        created = size
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
        FlowRun.objects.update(projected_on=None)
        steady = _timed(lambda: flows.project_all(today=MONDAY))
        FlowRun.objects.update(projected_on=None)
        shifted = _timed(lambda: flows.project_all(today=date(2026, 10, 6)))
        report["sizes"][size] = {
            "start_run_ms_per_flow": round(start_ms / max(len(contracts), 1), 1),
            "project_all_unchanged": steady,
            "project_all_all_shifted": shifted,
        }
        print(size, json.dumps(report["sizes"][size]))
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"flows-{os.environ.get('BENCH_LABEL', 'local')}.json").write_text(
        json.dumps(report, indent=2)
    )
