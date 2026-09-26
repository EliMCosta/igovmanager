"""Cost of one responsibility-source save against the owner's open item count; not collected by default.

Run: uv run pytest tests/performance/bench_reconcile.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Prints the median of BENCH_REPEAT (default 5) saves per size.
"""

import os
import statistics
import time
from datetime import timedelta

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.utils import timezone

from core.models import Role
from governance.models import GovernanceRisk, ReferenceValueKind, RiskResponse
from tests.support.governance_oversight import reference
from work.reconciliation import reconcile_responsibilities

pytestmark = pytest.mark.django_db

SIZES = (10, 100, 500, 2000)
REPEAT = int(os.environ.get("BENCH_REPEAT", "5"))


def _risk(unit, owner, code):
    return GovernanceRisk(
        code=code,
        title=f"Risco {code}",
        description="Benchmark",
        category=reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL"),
        unit=unit,
        owner=owner,
        probability=5,
        impact=5,
        residual_probability=5,
        residual_impact=5,
        response=RiskResponse.MITIGATE,
        treatment_plan="Tratar.",
        next_review=timezone.localdate() - timedelta(days=1),
    )


def test_single_save_cost_by_open_items(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    created = 0
    for size in SIZES:
        # Seeding bypasses signals; one reconcile then creates the tasks.
        QuerySet(GovernanceRisk).bulk_create(
            [_risk(unit, owner, f"B-{index}") for index in range(created, size)], batch_size=500
        )
        created = size
        reconcile_responsibilities({owner.pk})
        risk = GovernanceRisk.objects.filter(owner=owner).first()
        samples, queries = [], 0
        for attempt in range(REPEAT):
            count = 0

            def counter(execute, *args):
                nonlocal count
                count += 1
                return execute(*args)

            risk.title = f"Risco revisado {attempt}"
            with connection.execute_wrapper(counter):
                started = time.perf_counter()
                risk.save()
                samples.append((time.perf_counter() - started) * 1000)
            queries = count
        print(f"open={size:>5} save_ms={statistics.median(samples):8.1f} queries={queries}")
