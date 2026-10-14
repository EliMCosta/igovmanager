"""Cost of observing manual task transitions (task-execution); not collected by default.

Run: BENCH_LABEL=pg uv run pytest tests/performance/bench_task_observation.py -n0 -s --ds=tests.settings.postgres
(with the POSTGRES_* variables). Each task goes TODO → IN_PROGRESS → DONE, with and without task writes observed.
"""

import json
import os

import pytest

from governance.services import process_execution as monitoring
from tests.performance.bench_schedule import RESULTS, _timed_once
from tests.support.project_workspace import project_setup, task_for  # noqa: F401
from work.services import transition_task

pytestmark = pytest.mark.django_db

TASKS = int(os.environ.get("BENCH_TASKS", "50"))
TASK_WRITES = {("work.task", action) for action in ("CREATE", "UPDATE", "DELETE")}


def _run(actor, tasks):
    for task in tasks:
        for status in ("IN_PROGRESS", "DONE"):
            task = transition_task(actor=actor, task=task, target_status=status, justification="Benchmark")


def test_task_observation_benchmark(project_setup, monkeypatch):  # noqa: F811
    actor, project = project_setup
    modes = (("not observed", monitoring.OBSERVED - TASK_WRITES), ("observed", monitoring.OBSERVED))
    # Created up front: the delivery package closes once all its tasks are done.
    batches = {
        label: [task_for(actor, project, f"{label} {index}") for index in range(TASKS)] for label, _ in modes
    }
    task_for(actor, project, "Still open")
    runs = []
    for label, observed in modes:
        monkeypatch.setattr(monitoring, "OBSERVED", observed)
        tasks = batches[label]
        _run(actor, tasks[:2])  # warm-up
        _result, ms, queries = _timed_once(lambda tasks=tasks[2:]: _run(actor, tasks))
        transitions = 2 * (TASKS - 2)
        runs.append(
            {
                "mode": label,
                "ms_per_transition": round(ms / transitions, 2),
                "queries_per_transition": round(queries / transitions, 1),
            }
        )
        print(json.dumps(runs[-1]))
    RESULTS.mkdir(exist_ok=True)
    label = os.environ.get("BENCH_LABEL", "adhoc")
    (RESULTS / f"task-observation-{label}.json").write_text(
        json.dumps({"tasks": TASKS, "runs": runs}, indent=1) + "\n"
    )
