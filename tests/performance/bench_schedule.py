"""Scheduling kernel benchmark; not collected by default.

Run: BENCH_LABEL=baseline uv run pytest tests/performance/bench_schedule.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Writes performance-results/schedule-<label>.json. BENCH_REPEAT (default 5) sets the
repetitions per measurement; ms is their median, with min/max alongside.
"""

import cProfile
import io
import json
import os
import pstats
import random
import statistics
import time
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection, transaction
from django.db.models import QuerySet
from django.utils import timezone

from tests.support.project_workspace import make_project_setup
from work.models import Task, TaskActivity, TaskDependency
from work.project_models import CalendarException
from work.project_services import apply_schedule, calculate_schedule, dependency_conflicts, simulate_schedule
from work.scheduling import SchedulePreviewRequired, review_mutation

pytestmark = pytest.mark.django_db

SIZES = (1000, 5000, 10000)
HUB_FAN_IN = 200
REPEAT = int(os.environ.get("BENCH_REPEAT", "5"))
# apply_schedule saves every changed task; these bound its cost on slow code.
APPLY_REPEAT = int(os.environ.get("BENCH_APPLY_REPEAT", REPEAT))
APPLY_MAX_SIZE = int(os.environ.get("BENCH_APPLY_MAX_SIZE", max(SIZES)))


# Seeding bypasses the audited per-row bulk_create; only the scheduling kernel is measured.


def _bulk(model, objs):
    return QuerySet(model).bulk_create(list(objs), batch_size=500)


RESULTS = Path(__file__).resolve().parents[2] / "performance-results"


def _timed_once(fn):
    # A counter instead of CaptureQueriesContext, whose log is capped at 9000 queries.
    count = 0

    def counter(execute, *args):
        nonlocal count
        count += 1
        return execute(*args)

    with connection.execute_wrapper(counter):
        started = time.perf_counter()
        result = fn()
        elapsed = time.perf_counter() - started
    return result, elapsed * 1000, count


def _timed(fn, repeat=REPEAT):
    """Median of ``repeat`` runs; a single run swings by up to 2x at 10k tasks."""
    samples = [_timed_once(fn) for _ in range(repeat)]
    times = [ms for _, ms, _ in samples]
    result, _, count = samples[-1]
    return result, {
        "ms": round(statistics.median(times), 1),
        "min": round(min(times), 1),
        "max": round(max(times), 1),
        "queries": count,
    }


def _rolled_back(fn):
    def run():
        with transaction.atomic():
            try:
                return fn()
            finally:
                transaction.set_rollback(True)

    return run


def _review(actor, project):
    try:
        return review_mutation(actor=actor, project=project, force=True)
    except SchedulePreviewRequired as exc:
        return exc.preview


def _seed(actor, project, size):
    rng = random.Random(42)
    parent = project.tasks.get(title="Entrega principal", structure_type="PACKAGE", parent__isnull=True)
    # Unassigned, so visibility runs the manager check instead of the assignee shortcut.
    role = actor.role_assignments.get().role
    start = project.planned_start
    _bulk(
        CalendarException,
        [
            CalendarException(project=project, date=start + timedelta(days=7 * i + 2), label=f"H{i}")
            for i in range(60)
        ],
    )
    tasks = _bulk(
        Task,
        [
            Task(
                project=project,
                parent=parent,
                title=f"Bench {i}",
                status="TODO",
                scheduling_mode="AUTO",
                working_duration=rng.randint(1, 20),
                start_date=start,
                due_date=start,
                position=i,
                required_role=role,
            )
            for i in range(size)
        ],
    )
    deps, seen = [], set()
    for i in range(1, size):
        for _ in range(rng.choice((1, 1, 2))):
            j = rng.randrange(max(0, i - 100), i)
            kind = rng.choice(("FS", "FS", "FS", "SS", "FF", "SF"))
            if (j, i, kind) not in seen:
                seen.add((j, i, kind))
                deps.append(
                    TaskDependency(
                        predecessor=tasks[j],
                        successor=tasks[i],
                        dependency_type=kind,
                        lag=rng.randint(-2, 3),
                        created_by=actor,
                    )
                )
    _bulk(TaskDependency, deps)
    # Every real task has at least its creation event, which the schedule reads.
    _bulk(
        TaskActivity,
        [TaskActivity(task=task, actor=actor, event_type="CREATED", metadata={}) for task in tasks],
    )
    if connection.vendor == "postgresql":
        # Production tables have planner statistics; freshly bulk-loaded ones do not.
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
    return tasks, len(deps)


def _seed_hub(actor, project):
    closed = timezone.now() - timedelta(days=5)
    done = _bulk(
        Task,
        [
            Task(project=project, title=f"Done {i}", status="DONE", closed_at=closed)
            for i in range(HUB_FAN_IN)
        ],
    )
    [hub] = _bulk(Task, [Task(project=project, title="Hub", status="TODO", assignee=actor)])
    _bulk(
        TaskDependency,
        [
            TaskDependency(predecessor=item, successor=hub, dependency_type="FS", created_by=actor)
            for item in done
        ],
    )
    return hub


def _profile(fn):
    profiler = cProfile.Profile()
    profiler.runcall(fn)
    out = io.StringIO()
    pstats.Stats(profiler, stream=out).sort_stats("tottime").print_stats(10)
    return [line for line in out.getvalue().splitlines() if line.strip()][-11:]


@pytest.mark.parametrize("size", SIZES)
def test_schedule_benchmark(size, user_factory):
    actor, project = make_project_setup(user_factory)
    tasks, dep_count = _seed(actor, project, size)
    first = tasks[0]
    changes = {
        str(first.pk): {
            "start": project.planned_start + timedelta(days=3),
            "end": project.planned_start + timedelta(days=9),
        }
    }
    # Normalise to a valid working-day change for the project calendar.
    from work.project_services import WorkCalendar

    cal = WorkCalendar(project)
    change_start = cal.next_working(changes[str(first.pk)]["start"])
    changes[str(first.pk)] = {"start": change_start, "end": cal.add(change_start, 4)}

    simulated, simulate = _timed(lambda: simulate_schedule(actor=actor, project=project, changes=changes))

    loaded = {
        str(t.pk): t
        for t in Task.objects.filter(project=project).select_related("project").prefetch_related("activities")
    }
    deps = list(TaskDependency.objects.filter(predecessor_id__in=loaded, successor_id__in=loaded))
    projects = [loaded[str(first.pk)].project]
    list(projects[0].calendar_exceptions.all())

    def kernel():
        return calculate_schedule(projects=projects, tasks=loaded, dependencies=deps, changes=changes)

    kernel_result, kernel_stats = _timed(kernel)
    assert kernel_result[0] == simulated["changes"]

    apply = None
    if size <= APPLY_MAX_SIZE:
        applied, apply = _timed(
            _rolled_back(lambda: apply_schedule(actor=actor, project=project, token=simulated["token"])),
            APPLY_REPEAT,
        )
        assert applied["changes"] == simulated["changes"]
    reviewed, review = _timed(lambda: _review(actor, project))
    assert reviewed["changes"]

    hub = _seed_hub(actor, project)
    _, conflicts = _timed(lambda: dependency_conflicts(hub))

    record = {
        "size": size,
        "dependencies": dep_count,
        "changed_tasks": len(simulated["changes"]),
        "repeat": REPEAT,
        "simulate_schedule": simulate,
        "apply_schedule": apply,
        "review_mutation": review,
        "calculate_schedule": kernel_stats,
        "kernel_share_of_simulate": round(kernel_stats["ms"] / simulate["ms"], 3),
        "dependency_conflicts": {"fan_in": HUB_FAN_IN, **conflicts},
        "profile_top10_tottime": _profile(kernel),
    }
    label = os.environ.get("BENCH_LABEL", "adhoc")
    path = RESULTS / f"schedule-{label}.json"
    data = json.loads(path.read_text()) if path.exists() else {"label": label, "runs": []}
    data["runs"] = [run for run in data["runs"] if run["size"] != size] + [record]
    data["runs"].sort(key=lambda run: run["size"])
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(json.dumps({k: v for k, v in record.items() if k != "profile_top10_tottime"}))
