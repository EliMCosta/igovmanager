import traceback
from contextlib import contextmanager
from pathlib import Path

import pytest
from django.db import connection

from core.models import TASK_GRAPH_LOCK as GRAPH_LOCK

ACCESS_LOCK = 734_821_049
AUDIT_LOCK = 734_821_047
RELEASE_LOCK = 734_821_060
ARCHITECTURE_LOCK = 734_821_061
# Canonical order: access -> architecture -> graph -> {release, audit, ...}.
ORDERED = (ACCESS_LOCK, ARCHITECTURE_LOCK, GRAPH_LOCK)


@contextmanager
def _held_when(matches, key: int, what: str):
    held = []

    def check(execute, sql, params, many, context):
        if matches(sql, params):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() "
                    "AND locktype = 'advisory' AND classid = 0 AND objid = %s AND granted)",
                    [key],
                )
                held.append(cursor.fetchone()[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(check):
        yield
    assert held and all(held), f"{what} before advisory lock {key}: {held}"


def advisory_lock_before_rows(table: str, key: int):
    """Fail unless advisory lock ``key`` is already held whenever a row of ``table`` is locked."""
    return _held_when(
        lambda sql, params: f'"{table}"' in sql and ("FOR UPDATE" in sql or sql.startswith("UPDATE")),
        key,
        f"{table} row locked",
    )


def advisory(key: int):
    """Matches a request of advisory lock ``key``."""
    return lambda sql, params: "pg_advisory_xact_lock" in sql and list(params or ()) == [key]


def row_lock(table: str):
    """Matches a lock of a ``table`` row (SELECT ... FOR UPDATE or UPDATE)."""
    return lambda sql, params: f'"{table}"' in sql and ("FOR UPDATE" in sql or sql.startswith("UPDATE"))


@contextmanager
def requested_in_order(first, then, what: str):
    """Fail unless, inside the block, a statement matching ``first`` ran before each one matching
    ``then``. It compares requests, not held locks, so it holds inside the test-wide transaction,
    where the locks the setup took are still held."""
    seen, order = [False], []

    def check(execute, sql, params, many, context):
        if first(sql, params):
            seen[0] = True
        elif then(sql, params):
            order.append(seen[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(check):
        yield
    assert order and all(order), f"{what}: {order}"


def graph_before_audit():
    """Fail unless the task-graph lock is already held whenever the audit-trail lock is requested."""
    return _held_when(
        lambda sql, params: "pg_advisory_xact_lock" in sql and list(params or ()) == [AUDIT_LOCK],
        GRAPH_LOCK,
        "audit lock requested",
    )


def architecture_before_graph():
    """Fail unless the architecture lock is already held whenever the task-graph lock is requested."""
    return _held_when(
        lambda sql, params: "pg_advisory_xact_lock" in sql and list(params or ()) == [GRAPH_LOCK],
        ARCHITECTURE_LOCK,
        "graph lock requested",
    )


@contextmanager
def canonical_lock_order():
    """Fail if a lock earlier in ORDERED waits behind a later one, or audit/release lack the graph.

    Watches this thread's connection and every connection opened meanwhile (worker threads).
    Inside the test-wide transaction, locks of independent calls would pile up, so there only
    those taken since the outermost application atomic block opened count as held.
    """
    from django.db import DEFAULT_DB_ALIAS, connections
    from django.db.backends.signals import connection_created

    root = f"{Path(__file__).resolve().parents[2]}/"
    main = connections[DEFAULT_DB_ALIAS]
    base = len(main.atomic_blocks)
    watched = [main]
    taken = {}
    violations = []

    def held_keys(conn):
        if conn is main and base:
            scope = conn.savepoint_ids[base - 1] if len(conn.atomic_blocks) > base else None
            return taken.setdefault(scope, set()) if scope else None
        if not conn.in_atomic_block:
            return None  # Autocommit: the lock ends with its statement.
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT objid FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory' "
                "AND classid = 0 AND objsubid = 1 AND granted AND objid::bigint = ANY(%s::bigint[])",
                [[*ORDERED, AUDIT_LOCK, RELEASE_LOCK]],
            )
            return {row[0] for row in cursor.fetchall()}

    def check(execute, sql, params, many, context):
        values = params if isinstance(params, list | tuple) else ()
        key = values[0] if "pg_advisory_xact_lock" in sql and len(values) == 1 else None
        conn = context["connection"]
        held = held_keys(conn) if key in (*ORDERED, AUDIT_LOCK, RELEASE_LOCK) else None
        if held is not None:
            later = set(ORDERED[ORDERED.index(key) + 1 :]) if key in ORDERED else set()
            if key not in held and (held & later or (key not in ORDERED and GRAPH_LOCK not in held)):
                where = [
                    f"{frame.filename.removeprefix(root)}:{frame.lineno}"
                    for frame in traceback.extract_stack()[:-1]
                    if frame.filename.startswith(root) and "/.venv/" not in frame.filename
                ]
                violations.append(f"lock {key} requested while holding {sorted(held)} at {where[-6:]}")
            if conn is main and base:
                held.add(key)
        return execute(sql, params, many, context)

    def watch(sender, connection, **kwargs):
        if check not in connection.execute_wrappers:
            connection.execute_wrappers.append(check)
            watched.append(connection)

    main.execute_wrappers.append(check)
    connection_created.connect(watch)
    try:
        yield
    finally:
        connection_created.disconnect(watch)
        for conn in watched:
            if check in conn.execute_wrappers:
                conn.execute_wrappers.remove(check)
    assert not violations, f"Advisory locks out of canonical order: {violations}"


def race_with_lock_holder(hold, contender, holder_then=lambda: None):
    """Run contender while another transaction holds the locks hold() takes.

    The holder commits (after holder_then) only once contender waits for the audit or graph
    lock, so a contender that took a lock out of order deadlocks with the holder's next writes.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Advisory locks are PostgreSQL-only.")
    held = Event()

    def run(work):
        close_old_connections()
        try:
            work()
            return "ok"
        finally:
            close_old_connections()

    def holder():
        with transaction.atomic():
            hold()
            held.set()
            deadline = time.monotonic() + 10
            with connection.cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                        " AND classid = 0 AND objid IN (%s, %s) AND objsubid = 1",
                        [AUDIT_LOCK, GRAPH_LOCK],
                    )
                    if cursor.fetchone():
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("The contender never waited for the audit or graph lock.")
            holder_then()

    def waiting_contender():
        assert held.wait(10)
        with transaction.atomic():
            contender()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(run, holder), executor.submit(run, waiting_contender)]
        assert [result.result(timeout=30) for result in results] == ["ok", "ok"]


@contextmanager
def commits_while_waiting_for_the_graph(action, *modules):
    """Run ``action`` at the first task-graph lock request in the block, as if another request
    committed it while this one waited for the lock (SQLite cannot interleave two requests).

    ``modules`` are those that import ``lock_graph`` by name; ``work.project_services`` is always patched.
    """
    from contextlib import ExitStack
    from unittest import mock

    from work import project_services

    original, pending = project_services.lock_graph, [action]

    def lock_graph():
        if pending:
            pending.pop()()
        original()

    with ExitStack() as stack:
        for module in ("work.project_services", *modules):
            stack.enter_context(mock.patch(f"{module}.lock_graph", lock_graph, create=True))
        yield
    assert not pending, "The block never requested the task-graph lock."


def wait_for_database_lock(pid, future):
    import time

    from django.db import connection

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not future.done():
        with connection.cursor() as cursor:
            cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid])
            if cursor.fetchone()[0]:
                return
        time.sleep(0.01)
    raise AssertionError("Expected an actual PostgreSQL lock wait")
