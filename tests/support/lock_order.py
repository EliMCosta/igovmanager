from contextlib import contextmanager

from django.db import connection

AUDIT_LOCK = 734_821_047
GRAPH_LOCK = 734_821_057
ARCHITECTURE_LOCK = 734_821_061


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
