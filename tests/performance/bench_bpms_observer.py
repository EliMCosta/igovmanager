"""Cost of the BPMS audit observer and of the engine's notice fan-out on PostgreSQL; not collected by default.

``governance.services.bpms_engine.observe`` runs inside every audited task write's transaction, under the
global advisory locks. Its budget: no query when the write raises no record event key, one on a CREATE (the
live EVENT start triggers) and two on an UPDATE that raises keys (those, then the waits through the partial
index ``bpms_sub_message``). Each trigger or wait it matches is enqueued as a job, at five statements.

Run: BENCH_LABEL=pg POSTGRES_TEST_DB=test_govtic_bench_bpms uv run pytest tests/performance/bench_bpms_observer.py
-k <test name> -n0 -s --ds=tests.settings.postgres --reuse-db (with the POSTGRES_* variables). One session
per database: a second one waits for the graph lock and the unit codes of the first, which it holds to its end.

``test_bpms_observer_benchmark`` writes performance-results/bpms-observer-<label>.json. BENCH_WRITES (default
50) writes make a run; BENCH_REPEAT (default 5) runs make a measurement, observer off and on interleaved, and
the median is reported. Every run is rolled back, so each starts from the same data. BENCH_TRIGGERS (default
10,100) are the numbers of live EVENT start triggers and BENCH_WAITS (default 0,1000,10000) those of active
EVENT waits on other records; empty, only the sizes without either are measured. BENCH_SEED=triggers adds the
triggers to the first deployment instead of adopting a process for each (an hour at 100). A checkout without
record events (``bpms_events``) is measured without triggers or waits, to compare with the base of the plan.

``test_bpms_fanout_benchmark`` times the engine jobs that fan notices out, a user task reaching an open pool
and an incident, for 1 to 60 recipients (BENCH_FANOUT), with ``notify`` real and as a no-op: the job while it
holds the graph lock (its handler, until it commits) and what it leaves for after its commit, apart:
performance-results/bpms-fanout-<label>.json.

``test_bpms_trigger_plan_at_scale`` shows how the plan of the trigger query changes as the table of triggers
grows (BENCH_SCALE, default 100,1000,5000,20000): performance-results/bpms-scale-<label>.json.
"""

import json
import os
import re
import statistics
import time
import uuid
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from django.db import connection, transaction

from core.models import AuditEvent
from governance.services import bpms_engine
from tests.performance.bench_schedule import REPEAT, RESULTS, _bulk
from tests.support.bpm import actors, another, process  # noqa: F401
from tests.support.project_workspace import project_setup, task_for  # noqa: F401
from work.models import Task
from work.services import transition_task, update_task

try:  # the base of the plan has no record events
    from governance.services import bpms_events
except ImportError:
    bpms_events = None

pytestmark = pytest.mark.django_db

WRITES = int(os.environ.get("BENCH_WRITES", "50"))
TRIGGERS = tuple(int(size) for size in os.environ.get("BENCH_TRIGGERS", "10,100").split(",") if size)
WAITS = tuple(int(size) for size in os.environ.get("BENCH_WAITS", "0,1000,10000").split(",") if size)
FANOUT = tuple(int(size) for size in os.environ.get("BENCH_FANOUT", "1,10,50,60").split(",") if size)
SCALE = tuple(int(size) for size in os.environ.get("BENCH_SCALE", "100,1000,5000,20000").split(",") if size)
NEVER = "state:status:CANCELLED"  # no write here raises it: a trigger of it is read but never matches
KINDS = ("trigger_read", "wait_read", "job", "enqueue")
REAL_OBSERVE = bpms_engine.observe
SAMPLES = {}  # (workload, kind) -> (sql, params) of the last statement of that kind the observer ran


class Probe:
    """What the observer does inside the writes being timed."""

    workload = ""

    def reset(self):
        self.total = 0  # every statement of the run
        self.inside = False
        self.current = Counter()
        self.calls = []  # per observe call: (record type and action, statements by kind, ms)
        self.query_ms = Counter()  # ms in the observer's statements, by kind


probe = Probe()


def _kind(sql):
    if "governance_processstarttrigger" in sql:
        return "trigger_read"
    if "governance_processsubscription" in sql:
        return "wait_read"
    if sql.startswith('INSERT INTO "core_backgroundjob"'):
        return "job"
    return "enqueue"  # the lookup before a job and the savepoint around its insert


def _count(execute, sql, params, many, context):
    probe.total += 1
    if not probe.inside:
        return execute(sql, params, many, context)
    kind = _kind(sql)
    probe.current[kind] += 1
    SAMPLES[probe.workload, kind] = (sql, params)
    started = time.perf_counter()
    try:
        return execute(sql, params, many, context)
    finally:
        probe.query_ms[kind] += (time.perf_counter() - started) * 1000


def _observe(event):
    """The engine's own observe, timed, with the statements it runs counted by kind."""
    probe.current, probe.inside = Counter(), True
    started = time.perf_counter()
    try:
        return REAL_OBSERVE(event)
    finally:
        probe.inside = False
        probe.calls.append(
            (f"{event.object_type} {event.action}", probe.current, (time.perf_counter() - started) * 1000)
        )


def _run(write, items, *, observed):
    """``write`` over ``items`` in a savepoint that is rolled back; only the writes are timed. Off, the audit
    observer of governance skips the BPMS part, as it does for any other type of record."""
    probe.reset()
    patched = (
        patch.object(bpms_engine, "observe", _observe)
        if observed
        else patch.object(bpms_engine, "TRIGGER_EVENTS", frozenset())
    )
    with transaction.atomic(), patched, connection.execute_wrapper(_count):
        started = time.perf_counter()
        for number, item in enumerate(items):
            write(item, number)
        elapsed = (time.perf_counter() - started) * 1000
        transaction.set_rollback(True)
    sums = Counter()
    for _action, counts, _ms in probe.calls:
        sums.update(counts)
    n = len(items)
    return {
        "ms": elapsed / n,
        "queries": probe.total / n,
        "calls": len(probe.calls) / n,
        "observe_ms": sum(ms for *_, ms in probe.calls) / n,
        **{kind: sums[kind] / n for kind in KINDS},
        **{f"{kind}_ms": probe.query_ms[kind] / n for kind in KINDS},
        # reads (triggers and waits) of each observe call, by record type and action: what the budget limits
        "shape": Counter(f"{kind}:{c['trigger_read'] + c['wait_read']}" for kind, c, _ms in probe.calls),
    }


def _median(runs, key):
    return statistics.median(run[key] for run in runs)


def _measure(rows, workload, writer, write, items, **meta):
    """Observer off and on, interleaved so that drift hits both; the median of REPEAT runs after a warm-up."""
    probe.workload = workload
    load, began = os.getloadavg()[0], time.strftime("%H:%M:%S")
    for observed in (False, True):
        _run(write, items(), observed=observed)
    runs = {False: [], True: []}
    for repeat in range(REPEAT):
        for observed in (False, True) if repeat % 2 == 0 else (True, False):
            runs[observed].append(_run(write, items(), observed=observed))
    off, on = runs[False], runs[True]
    row = {
        "workload": workload,
        "writer": writer,
        **meta,
        "off_ms": round(_median(off, "ms"), 2),
        "on_ms": round(_median(on, "ms"), 2),
        "delta_ms": round(statistics.median(a["ms"] - b["ms"] for a, b in zip(on, off, strict=True)), 2),
        "spread_ms": [round(min(r["ms"] for r in off + on), 1), round(max(r["ms"] for r in off + on), 1)],
        "observe_ms": round(_median(on, "observe_ms"), 3),
        "observe_ms_min": round(min(r["observe_ms"] for r in on), 3),
        "queries_off": round(_median(off, "queries"), 1),
        "queries_on": round(_median(on, "queries"), 1),
        "calls": round(_median(on, "calls"), 2),
        **{kind: round(_median(on, kind), 2) for kind in KINDS},
        **{f"{kind}_ms": round(_median(on, f"{kind}_ms"), 3) for kind in KINDS},
        "shape": dict(on[-1]["shape"]),
        "load": [round(load, 2), round(os.getloadavg()[0], 2)],
        "at": [began, time.strftime("%H:%M:%S")],
    }
    rows.append(row)
    print(json.dumps(row), flush=True)
    return row


def _processes(users, root, count, event):
    """Brings the triggers that start on a task event up to ``count``, a process with a deployment in force
    each. With BENCH_SEED=triggers only the first is a process: the others are triggers of its deployment,
    which takes seconds, not an hour at 100, and leaves the data as small as it was."""
    from governance import models as m
    from tests.support.bpms import adopt, record_event

    events = m.ProcessStartTrigger.objects.filter(kind="event")
    for number in range(events.count(), count):
        if os.environ.get("BENCH_SEED") == "triggers" and number:
            first = events.first()
            m.ProcessStartTrigger.objects.create(
                deployment=first.deployment,
                element_id=f"SE-{number:04d}",
                kind="event",
                object_type="work.task",
                message_name=event,
            )
            continue
        owner = root if number == 0 else another(root, f"E{number:03d}")
        adopt(users, owner, record_event("work.task", event))
    live = bpms_engine.live_triggers().filter(kind="event", object_type="work.task")
    assert live.count() == count


def _analyze(*tables):
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE " + ", ".join(tables))


def _waits(pks):
    """Active EVENT waits: three on each written task (its status change wakes them) now, and a function
    that adds waits on records nobody writes, the largest share on the very state the writes raise."""
    from governance import models as m

    deployment = m.ProcessDeployment.objects.first()
    instance = m.ProcessInstance.objects.create(
        deployment=deployment, process=deployment.process, unit=deployment.process.unit
    )
    token = m.ProcessToken.objects.create(
        instance=instance, element_id="IC-0001", state="WAITING", wait="EVENT"
    )

    def wait(name, record):
        return m.ProcessSubscription(
            instance=instance,
            token=token,
            element_id="IC-0001",
            kind="EVENT",
            message_name=name,
            correlation=f"work.task:{record}",
        )

    states = ("state:status:IN_PROGRESS",) * 4 + ("state:status:DONE", "state:status:BLOCKED", "received")
    _bulk(m.ProcessSubscription, [wait("state:status:IN_PROGRESS", pk) for pk in pks for _ in range(3)])
    return lambda more: _bulk(
        m.ProcessSubscription, [wait(states[number % len(states)], uuid.uuid4()) for number in range(more)]
    )


def _explain(sql, params, *, seqscan=True):
    with connection.cursor() as cursor:
        if not seqscan:
            cursor.execute("SET enable_seqscan = off")
        try:
            for _ in range(3):  # the last, with warm caches
                cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
                plan = [line for (line,) in cursor.fetchall()]
            return plan
        finally:
            cursor.execute("RESET enable_seqscan")


def _alone(events, calls=100, batches=5):
    """The engine's observe called alone on audited events, outside the write: the median µs and the
    statements per call (a savepoint is rolled back, should a call enqueue)."""
    found = {}
    for name, event in events.items():
        statements, times = [0], []

        def count(execute, sql, params, many, context, statements=statements):
            statements[0] += 1
            return execute(sql, params, many, context)

        with transaction.atomic(), connection.execute_wrapper(count):
            for _ in range(batches):
                started = time.perf_counter()
                for _ in range(calls):
                    REAL_OBSERVE(event)
                times.append((time.perf_counter() - started) * 1e6 / calls)
            transaction.set_rollback(True)
        found[name] = {
            "us": round(statistics.median(times), 2),
            "statements": statements[0] / (calls * batches),
        }
    return found


def _save(rows, **more):
    RESULTS.mkdir(exist_ok=True)
    label = os.environ.get("BENCH_LABEL", "adhoc")
    record = {
        "writes": WRITES,
        "repeat": REPEAT,
        "vendor": connection.vendor,
        "record_events": bpms_events is not None,
        "rows": rows,
        **more,
    }
    (RESULTS / f"bpms-observer-{label}.json").write_text(json.dumps(record, indent=1) + "\n")


def test_bpms_observer_benchmark(project_setup, actors, process):  # noqa: F811
    """Task writes that raise no key, a creation and a status change, with the observer off and on, for
    growing numbers of live triggers and waits; then the plans of its two queries at the largest size."""
    actor, project = project_setup
    rows = []
    pks = [task_for(actor, project, f"Bench {number}").pk for number in range(WRITES)]
    main = project.tasks.get(title="Main delivery", structure_type="PACKAGE", parent__isnull=True)

    def tasks():  # fresh instances: the earlier runs were rolled back
        return list(Task.objects.filter(pk__in=pks))

    def creations():
        return range(WRITES)

    def rename(task, number):
        task.title = f"Renamed {number}"
        task.save()

    def edit(task, number):
        update_task(actor=actor, task=task, title=f"Edited {number}")

    def start(task, number):
        task.status = "IN_PROGRESS"
        task.save()

    def transition(task, number):
        transition_task(actor=actor, task=task, target_status="IN_PROGRESS", justification="Benchmark")

    def create(_item, number):
        task_for(actor, project, f"Created {number}")

    def insert(_item, number):
        Task.objects.create(
            project=project, parent=main, unit=project.unit, assignee=actor, title=f"Inserted {number}"
        )

    def no_key(triggers, matching=None):
        for writer, write in (("plain save", rename), ("update_task", edit)):
            _measure(
                rows, "no key raised", writer, write, tasks, triggers=triggers, matching=matching, waits=0
            )
        _save(rows)

    def creating(triggers, matching=None):
        for writer, write in (("plain save", insert), ("create_task", create)):
            _measure(rows, "CREATE", writer, write, creations, triggers=triggers, matching=matching, waits=0)
        _save(rows)

    def changing(triggers, waits, own=0):
        for writer, write in (("plain save", start), ("transition_task", transition)):
            _measure(
                rows, "UPDATE raising keys", writer, write, tasks, triggers=triggers, waits=waits, own=own
            )
        _save(rows)

    def alone():
        """Audited events of a task nobody waits for, to call observe on: its creation, a title edit (no key)
        and a status change."""
        fresh = Task.objects.get(pk=task_for(actor, project, "Alone").pk)
        events = {
            "CREATE": AuditEvent.objects.get(
                object_type="work.task", object_id=str(fresh.pk), action="CREATE"
            )
        }
        for name, change in (
            ("UPDATE, no key", {"title": "Alone, renamed"}),
            ("UPDATE, keys", {"status": "IN_PROGRESS"}),
        ):
            for field, value in change.items():
                setattr(fresh, field, value)
            fresh.save()
            events[name] = AuditEvent.objects.filter(object_type="work.task", object_id=str(fresh.pk)).latest(
                "id"
            )
        return _alone(events)

    no_key(0)
    creating(0)
    changing(0, 0)
    if bpms_events is None or not TRIGGERS:  # nothing to seed: the sizes of the base of the plan
        _save(rows, alone=alone())
        return
    from governance import models as m

    def match(event):
        m.ProcessStartTrigger.objects.filter(kind="event").update(message_name=event)

    for count in TRIGGERS:
        _processes(actors, process, count, NEVER)  # created without a match: no job per delivery task
        _analyze("governance_processstarttrigger", "governance_processdeployment", "governance_itprocess")
        creating(count, matching=False)
        match("created")
        creating(count, matching=True)
        if count == max(TRIGGERS):
            no_key(count, matching=True)  # every trigger would match a creation, none matches a title edit
        match(NEVER)
    add, total = _waits(pks), 0
    for waits in WAITS:
        add(waits - total)
        total = waits
        _analyze("governance_processsubscription")
        changing(max(TRIGGERS), waits, own=3)
    plans = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname, pg_relation_size(oid), reltuples::bigint FROM pg_class WHERE relname IN "
            "('governance_processsubscription', 'bpms_sub_message', 'governance_processstarttrigger', "
            "'bpms_trigger_kind_type')"
        )
        plans["sizes"] = {name: {"bytes": size, "rows": count} for name, size, count in cursor.fetchall()}
    sql, params = SAMPLES["CREATE", "trigger_read"]
    for state, event in (("matching", "created"), ("not matching", NEVER)):
        match(event)
        plans[f"trigger query, triggers {state}"] = {
            "params": [str(p) for p in params],
            "plan": _explain(sql, params),
        }
        plans[f"trigger query, triggers {state}, seqscan off"] = {
            "plan": _explain(sql, params, seqscan=False)
        }
    sql, params = SAMPLES["UPDATE raising keys", "wait_read"]
    plans["wait query"] = {"params": [str(p) for p in params], "plan": _explain(sql, params)}
    plans["wait query, seqscan off"] = {"plan": _explain(sql, params, seqscan=False)}
    nobody = tuple(f"work.task:{uuid.uuid4()}" if str(p).startswith("work.task:") else p for p in params)
    plans["wait query, no waits on the record"] = {"plan": _explain(sql, nobody)}
    found = alone()
    _save(rows, plans=plans, alone=found)
    print(json.dumps(plans["sizes"]), json.dumps(found))
    for name, found in plans.items():
        if "plan" in found:
            print(f"== {name}", *found["plan"], sep="\n")


class Tally:
    """What an engine job does while it holds the graph lock and after its commit, and the parts of it that
    fan out."""

    def reset(self):
        self.timed = False
        self.phase = ""
        self.section = ""
        self.capture = None
        self.statements = Counter()  # "job": every statement of the timed job; the rest by phase, section
        self.ms = Counter()
        self.calls = Counter()


tally = Tally()
NOTICE_SQL = {}  # workload -> the statements of its first notice


def _tally(execute, sql, params, many, context):
    if tally.timed:
        tally.statements["job"] += 1
        if tally.phase:
            tally.statements[tally.phase] += 1
        if tally.section:
            tally.statements[tally.section] += 1
        if tally.capture is not None:
            tally.capture.append(sql[:100])
    return execute(sql, params, many, context)


def _section(name, real, workload):
    """``real`` timed and counted as a part of the job: who gets the notices ("resolve"), or a notice."""

    def timed(*args, **kwargs):
        tally.section = name
        if name == "notify" and workload not in NOTICE_SQL:
            tally.capture = NOTICE_SQL[workload] = []
        started = time.perf_counter()
        try:
            return real(*args, **kwargs)
        finally:
            tally.ms[name] += (time.perf_counter() - started) * 1000
            tally.calls[name] += 1
            tally.section, tally.capture = "", None

    return timed


def _phase(name, real):
    """``real`` timed as a phase of the job: "locked", its handler, which holds the graph lock until it
    commits, or "after", a callback it leaves for after its commit (``run_jobs`` runs it as the worker)."""

    def timed(*args, **kwargs):
        tally.phase = name
        started = time.perf_counter()
        try:
            return real(*args, **kwargs)
        finally:
            tally.ms[name] += (time.perf_counter() - started) * 1000
            tally.phase = ""

    return timed


def _fan(workload, resolver, start, *, notices):
    """``start`` (an instance, outside the timer) and its engine job, timed, in a savepoint that is rolled
    back. Without ``notices``, notify is a no-op."""
    tally.reset()
    from core.jobs import handlers, load_handlers
    from tests.support.bpms import run_jobs

    load_handlers()
    real_notify, real_resolver = bpms_engine.notify, getattr(bpms_engine, resolver)
    real_on_commit = transaction.on_commit
    patches = (
        patch.object(bpms_engine, resolver, _section("resolve", real_resolver, workload)),
        patch.object(
            bpms_engine,
            "notify",
            _section("notify", real_notify, workload) if notices else lambda *args, **kwargs: None,
        ),
        patch.dict(handlers, {"bpms.signal": _phase("locked", handlers["bpms.signal"])}),
        patch.object(
            transaction,
            "on_commit",
            lambda func, using=None, robust=False: real_on_commit(_phase("after", func), using, robust),
        ),
    )
    with transaction.atomic(), ExitStack() as stack:
        start()
        for patched in patches:
            stack.enter_context(patched)
        stack.enter_context(connection.execute_wrapper(_tally))
        tally.timed = True
        started = time.perf_counter()
        jobs = run_jobs()
        elapsed = (time.perf_counter() - started) * 1000
        tally.timed = False
        transaction.set_rollback(True)
    return {
        "job_ms": elapsed,  # run_jobs(): the handler, what it left for after its commit and the job's row
        "locked_ms": tally.ms["locked"],
        "after_ms": tally.ms["after"],
        "jobs": len(jobs),
        "statements": tally.statements["job"],
        "locked_statements": tally.statements["locked"],
        "after_statements": tally.statements["after"],
        "resolve_ms": tally.ms["resolve"],
        "resolve_statements": tally.statements["resolve"],
        "notify_ms": tally.ms["notify"],
        "notify_statements": tally.statements["notify"],
        "notices": tally.calls["notify"],
    }


def _measure_fan(rows, workload, resolver, start, **meta):
    """Notices real and no-op, interleaved; the median of REPEAT runs after a warm-up of each."""
    load, began = os.getloadavg()[0], time.strftime("%H:%M:%S")
    for notices in (False, True):
        _fan(workload, resolver, start, notices=notices)
    runs = {False: [], True: []}
    for repeat in range(REPEAT):
        for notices in (False, True) if repeat % 2 == 0 else (True, False):
            runs[notices].append(_fan(workload, resolver, start, notices=notices))
    noop, real = runs[False], runs[True]
    job = _median(real, "job_ms")
    paired = statistics.median(a["job_ms"] - b["job_ms"] for a, b in zip(real, noop, strict=True))
    notices = _median(real, "notices")
    row = {
        "workload": workload,
        **meta,
        "notices": notices,
        "jobs": _median(real, "jobs"),
        "job_ms": round(job, 2),
        "job_ms_min": round(min(r["job_ms"] for r in real), 2),
        "job_ms_no_notices": round(_median(noop, "job_ms"), 2),
        # The handler holds the graph lock until it commits; what it leaves for after its commit does not.
        "locked_ms": round(_median(real, "locked_ms"), 2),
        "locked_ms_no_notices": round(_median(noop, "locked_ms"), 2),
        "after_commit_ms": round(_median(real, "after_ms"), 2),
        "spread_ms": [
            round(min(r["job_ms"] for r in real + noop), 1),
            round(max(r["job_ms"] for r in real + noop), 1),
        ],
        "notices_ms": round(paired, 2),  # the job with notify, less the job without it
        "notices_share": round(paired / job, 3),
        "notify_ms_inside": round(_median(real, "notify_ms"), 2),  # the notify calls, timed one by one
        "ms_per_notice": round(_median(real, "notify_ms") / notices, 2) if notices else 0,
        "resolve_ms": round(_median(real, "resolve_ms"), 2),
        "queries": _median(real, "statements"),
        "queries_no_notices": _median(noop, "statements"),
        "queries_locked": _median(real, "locked_statements"),
        "queries_after_commit": _median(real, "after_statements"),
        "queries_per_notice": round((_median(real, "statements") - _median(noop, "statements")) / notices, 1)
        if notices
        else 0,
        "resolve_queries": _median(real, "resolve_statements"),
        "load": [round(load, 2), round(os.getloadavg()[0], 2)],
        "at": [began, time.strftime("%H:%M:%S")],
    }
    rows.append(row)
    print(json.dumps(row), flush=True)
    return row


def _save_fan(rows, **more):
    RESULTS.mkdir(exist_ok=True)
    label = os.environ.get("BENCH_LABEL", "adhoc")
    record = {"repeat": REPEAT, "vendor": connection.vendor, "rows": rows, **more}
    (RESULTS / f"bpms-fanout-{label}.json").write_text(json.dumps(record, indent=1) + "\n")


def test_bpms_fanout_benchmark(actors, process, user_factory, other_unit):  # noqa: F811
    """The engine job that sends up to 50 notices, for a pool task and for an incident: its time and
    statements while it holds the graph lock and after its commit, and the share of the notices."""
    if bpms_events is None:
        pytest.skip("the base of the plan has no notice fan-out")
    from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, RoleAssignment
    from tests.support.bpmn import chain, definitions, element, flow
    from tests.support.bpms import adopt
    from work.models import TaskPoolPolicy

    owner = actors[0]
    rows = []

    def person(role, unit):
        user = user_factory(role=None)
        RoleAssignment.objects.create(user=user, role=role, unit=unit)

    def grow(count, have, role, unit):
        for _ in range(count - have):
            person(role, unit)

    # A user task of a role whose pool is open, in a team below the process unit.
    pool = AccessRole.objects.create(code="POOL", name="Pool")
    pool.capabilities.add(  # takes tasks on and carries them out, as approval wants of a task's role
        *Capability.objects.filter(
            code__in=["management.tasks.read", "management.tasks.assign", "management.tasks.execute"]
        )
    )
    team = OrganizationUnit.objects.create(code="TEAM", name="Team", parent=process.unit)
    TaskPoolPolicy.objects.create(unit=team, required_role=pool, self_claim_enabled=True, configured_by=owner)
    task = element(
        "userTask", "UT-0363", govtic__performer=f"role:{pool.id}", govtic__unit=str(team.pk), name="Triage"
    )
    adopt(actors, process, definitions(chain(("startEvent", "SE-0361"), task, ("endEvent", "EE-0368"))))
    have = 0
    for members in FANOUT:
        grow(members, have, pool, team)
        have = members
        _measure_fan(
            rows,
            "pool task",
            "_performers",
            lambda: bpms_engine.start(owner, process, business_key="CASE-9"),
            members=members,
            expected=min(members, bpms_engine.MAX_RECIPIENTS),
        )
        _save_fan(rows)
    # An exclusive gateway with no path that holds: the instance is held by an incident, told to the owner
    # and to whoever executes processes in the process unit.
    stuck = another(process, "INC")
    operate = AccessRole.objects.create(code="OPERATE", name="Operate")
    operate.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.processes.read", "portfolio.processes.execute"])
    )
    adopt(
        actors,
        stuck,
        definitions(
            element("startEvent", "SE-0371")
            + element("exclusiveGateway", "GX-0372")
            + element("endEvent", "EE-0373")
            + element("endEvent", "EE-0374")
            + flow("SF-0375", "SE-0371", "GX-0372")
            + flow("SF-0376", "GX-0372", "EE-0373", "amount &gt; 10")
            + flow("SF-0377", "GX-0372", "EE-0374", "amount &lt; 0")
        ),
    )
    # The owner is the only executor but for the operators added: the manager and the global managers that
    # the adoptions bring are moved out of the unit.
    others = bpms_engine.eligible_users(
        {process.unit_id}, capability=CapabilityCode.PROCESSES_MANAGE, action="execute"
    ).exclude(pk=owner.pk)
    RoleAssignment.objects.filter(user__in=others).update(unit=other_unit)
    have = 0
    for executors in FANOUT:
        grow(executors - 1, have, operate, process.unit)
        have = max(have, executors - 1)
        _measure_fan(
            rows,
            "incident",
            "_operators",
            lambda: bpms_engine.start(owner, stuck, variables={"amount": 6}),
            executors=executors,
            expected=min(executors, bpms_engine.MAX_RECIPIENTS),
        )
        _save_fan(rows)
    _save_fan(rows, notice_sql=NOTICE_SQL)


def test_bpms_trigger_plan_at_scale(actors, process):  # noqa: F811
    """The plan of the trigger query as the table of triggers grows: the planner scans a table of a few pages,
    and takes ``bpms_trigger_kind_type`` once the record events of tasks are a small share of it. Most triggers
    are of other kinds, as they are in production; 1% are record events of tasks that match a creation."""
    if bpms_events is None:
        pytest.skip("the base of the plan has no record events")
    from governance import models as m
    from tests.support.bpms import adopt, record_event

    deployment = adopt(actors, process, record_event("work.task", NEVER))
    keys = ["created", "state:status:TODO", "received", "state:priority:NORMAL"]
    queryset = bpms_engine.live_triggers().filter(
        kind="event", object_type="work.task", message_name__in=keys
    )
    sql, params = queryset.query.sql_with_params()
    kinds = (
        ("event", "work.task", "created"),
        ("event", "governance.contract", "created"),
        ("message", "", "go"),
    )

    def trigger(number):  # every 100th a record event of tasks, the others of another type or kind
        kind, object_type, name = kinds[0 if number % 100 == 0 else 1 + number % 2]
        return m.ProcessStartTrigger(
            deployment=deployment,
            element_id=f"SE-{number}",
            kind=kind,
            object_type=object_type,
            message_name=name,
        )

    plans, total = {}, m.ProcessStartTrigger.objects.count()
    for size in SCALE:
        _bulk(m.ProcessStartTrigger, [trigger(number) for number in range(total, size)])
        total = max(total, size)
        _analyze("governance_processstarttrigger")
        plan = _explain(sql, params)
        scan = next(line for line in plan if re.search(r"Scan .*on governance_processstarttrigger", line))
        plans[size] = {"triggers": total, "scan": scan.strip(), "execution": plan[-1], "plan": plan}
        print(size, scan.strip(), plan[-1], flush=True)
    RESULTS.mkdir(exist_ok=True)
    label = os.environ.get("BENCH_LABEL", "adhoc")
    (RESULTS / f"bpms-scale-{label}.json").write_text(json.dumps(plans, indent=1) + "\n")
