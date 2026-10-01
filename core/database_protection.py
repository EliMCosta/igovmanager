"""Keep record-identifier triggers in place after schema changes.

SQLite rebuilds a table on most field changes and drops its triggers; new tables start without one.
Migrations that add tables or alter fields finish with ``ensure_identity_triggers`` and start with
``ensure_identity_triggers(reverse=True)`` to restore protection after reversing their schema changes.
"""

from django.db import migrations


def _install_missing(apps, schema_editor):
    connection = schema_editor.connection
    postgresql = connection.vendor == "postgresql"
    quote = schema_editor.quote_name
    with connection.cursor() as cursor:
        if postgresql:
            cursor.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE t.tgname = 'govtic_identity_immutable' AND NOT t.tgisinternal"
            )
        else:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_identity_immutable'"
            )
        protected = {row[0] for row in cursor.fetchall()}
        # Backward plans render state in full-plan order, so it may hold models whose tables are already gone.
        existing = set(connection.introspection.table_names(cursor))
    for model in apps.get_models(include_auto_created=True):
        table = model._meta.db_table
        if not model._meta.managed or model._meta.proxy or table in protected or table not in existing:
            continue
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        if postgresql:
            condition = " OR ".join(f"NEW.{quote(col)} IS DISTINCT FROM OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        else:
            condition = " OR ".join(f"NEW.{quote(col)} IS NOT OLD.{quote(col)}" for col in columns)
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_identity_immutable')} BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )


def ensure_identity_triggers(*, reverse=False):
    if reverse:
        return migrations.RunPython(migrations.RunPython.noop, _install_missing)
    return migrations.RunPython(_install_missing, migrations.RunPython.noop)
