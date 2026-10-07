from contextlib import contextmanager

from django.db import connection

AUDIT_LOCK = 734_821_047
GRAPH_LOCK = 734_821_057


@contextmanager
def advisory_lock_before_rows(table: str, key: int):
    """Fail unless advisory lock ``key`` is already held whenever a row of ``table`` is locked."""
    held = []

    def check(execute, sql, params, many, context):
        if f'"{table}"' in sql and ("FOR UPDATE" in sql or sql.startswith("UPDATE")):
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
    assert held and all(held), f"{table} row locked before advisory lock {key}: {held}"
