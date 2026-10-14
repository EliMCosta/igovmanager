"""Execution monitoring cost over observed executions; not collected by default.

Run: BENCH_LABEL=pg uv run pytest tests/performance/bench_process_execution.py -n0 -s --ds=tests.settings.postgres
(with the POSTGRES_* variables). Writes performance-results/process-execution-<label>.json.
BENCH_EXECUTIONS (default 10000) sets how many executions are seeded, three stays each.
"""

import json
import os
import random
from datetime import timedelta

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import (
    ActivityOccurrence,
    ExecutionCoverage,
    ExecutionState,
    ProcessExecution,
)
from governance.services import process_execution as monitoring
from tests.performance.bench_overview import _tree
from tests.performance.bench_schedule import REPEAT, RESULTS, _bulk, _timed

pytestmark = pytest.mark.django_db

EXECUTIONS = int(os.environ.get("BENCH_EXECUTIONS", "10000"))
KEY = "guiding-documents"
# BENCH_SPREAD=1 spreads the executions over every workflow observed through executions (the panel's load).
SPREAD = os.environ.get("BENCH_SPREAD") == "1"


def _seed(leaves):
    """Two years of executions in the leaves: most completed, some running, cancelled or partial."""
    generator = random.Random(7)
    keys = (
        [key for key, item in monitoring.BY_PROCESS.items() if not getattr(item, "volume", False)]
        if SPREAD
        else [KEY]
    )
    definitions = {key: monitoring.definition_for(key) for key in keys}
    now = timezone.now()
    executions, occurrences = [], []
    for index in range(EXECUTIONS):
        started = now - timedelta(days=generator.uniform(1, 730))
        draw = generator.random()
        state = (
            ExecutionState.RUNNING
            if draw < 0.1
            else ExecutionState.CANCELLED
            if draw < 0.15
            else ExecutionState.COMPLETED
        )
        partial = generator.random() < 0.05
        prepare = timedelta(days=generator.uniform(0.5, 20))
        review = timedelta(days=generator.uniform(0.5, 15))
        ended = min(started + prepare + review, now) if state != ExecutionState.RUNNING else None
        key = keys[index % len(keys)]
        execution = ProcessExecution(
            definition=definitions[key],
            process_key=key,
            subject_type=monitoring.BY_PROCESS[key].subject_type,
            subject_id=str(index),
            subject_label=f"BENCH-{index}",
            unit=leaves[index % len(leaves)],
            state=state,
            outcome="APPROVED" if state == ExecutionState.COMPLETED else "",
            started_at=None if partial else started,
            ended_at=ended,
            first_event_at=started,
            last_event_at=ended or started + prepare,
            coverage=ExecutionCoverage.PARTIAL if partial else ExecutionCoverage.FULL,
            rework_count=int(generator.random() < 0.2),
        )
        executions.append(execution)
        occurrences.append(
            ActivityOccurrence(
                execution=execution,
                activity="prepare",
                attempt=1,
                entered_at=started,
                exited_at=started + prepare,
            )
        )
        occurrences.append(
            ActivityOccurrence(
                execution=execution,
                activity="review",
                attempt=1,
                entered_at=started + prepare,
                exited_at=ended,
            )
        )
    _bulk(ProcessExecution, executions)
    _bulk(ActivityOccurrence, occurrences)


def test_process_execution_benchmark(client, user_factory):
    root, directorates, leaves = _tree()
    actors = {
        "global": user_factory(role=Role.GOVERNANCE_MANAGER, unit=None),
        "directorate": user_factory(role=Role.GOVERNANCE_MANAGER, unit=directorates[0]),
    }
    _seed(leaves)
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
    today = timezone.localdate()
    start, end = today - timedelta(days=89), today
    runs = []
    for actor_name, actor in actors.items():
        print(
            json.dumps({"actor": actor_name, "readable_workflows": len(monitoring.readable_processes(actor))})
        )
        queryset = monitoring.executions(actor, KEY)
        calls = {
            "summary": lambda queryset=queryset: monitoring.summary(queryset, start, end),
            "stays": lambda queryset=queryset: monitoring.stays(queryset, start, end),
            "monthly_series": lambda queryset=queryset: monitoring.monthly_series(queryset),
        }
        for name, fn in calls.items():
            fn()
            _result, stats = _timed(fn)
            runs.append({"actor": actor_name, "call": name, **stats})
            print(json.dumps(runs[-1]))
        client.force_login(actor)
        for name, url in (
            ("overview page", reverse("management:process-monitoring")),
            ("process page", reverse("management:process-monitoring-detail", args=[KEY])),
            ("execution list", reverse("management:process-execution-list", args=[KEY])),
            (
                "drill-down list",
                reverse("management:process-execution-list", args=[KEY]) + "?measure=CYCLE_MEDIAN",
            ),
        ):
            assert client.get(url).status_code == 200  # warm-up: templates and lazy imports
            response, stats = _timed(lambda url=url: client.get(url))
            assert response.status_code == 200
            runs.append({"actor": actor_name, "call": name, **stats})
            print(json.dumps(runs[-1]))
    label = os.environ.get("BENCH_LABEL", "adhoc")
    record = {
        "label": label,
        "vendor": connection.vendor,
        "executions": EXECUTIONS,
        "units": 1 + len(directorates) + len(leaves),
        "repeat": REPEAT,
        "runs": runs,
    }
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"process-execution-{label}.json").write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n"
    )
