"""Keep record-identifier triggers in place after schema changes.

SQLite rebuilds a table on most field changes and drops its triggers; new tables start without one.
Migrations that add tables or alter fields finish with ``ensure_identity_triggers`` and start with
``ensure_identity_triggers(reverse=True)`` to restore protection after reversing their schema changes.
Both also restore the ledger guards once their migration is applied.
"""

from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder

# Append-only ledgers: table -> columns a recorded row may still change. Corrections are new rows.
# Changing this list, or adding a column to a guarded model, needs a migration that runs
# ``drop_ledger_guards`` then ``install_ledger_guards``: installed guards are kept as they are.
LEDGER_TABLES = {
    "governance_financialentry": ("description", "reference", "process_reference", "notes", "updated_at"),
    "governance_acquisitionsupplyterms": (),
    "governance_acquisitioncontractceiling": (),
    "governance_acquisitionoperation": (),
    "governance_acquisitionconsumption": (),
    "governance_acquisitionacceptance": (),
}
LEDGER_MIGRATION = ("core", "0003_database_protection")
LEDGER_MESSAGE = "Ledger record is immutable; record a reversal or correction"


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
    if LEDGER_MIGRATION in MigrationRecorder(connection).applied_migrations():
        install_ledger_guards(apps, schema_editor)


def install_ledger_guards(apps, schema_editor):
    """Refuse changes to recorded ledger values, and on PostgreSQL removals too.

    SQLite (the test database) keeps deletes: its flush empties tables with DELETE, PostgreSQL's with TRUNCATE.
    A later migration that must rewrite ledger values runs ``drop_ledger_guards`` first; its identity step
    restores them. Two schema changes also fail while a guard is installed, so drop it first for them: a
    SQLite RemoveField of a guarded column (the trigger references it), and a PostgreSQL null to NOT NULL
    AlterField (its UPDATE filling NULL rows is refused).
    """
    connection = schema_editor.connection
    postgresql = connection.vendor == "postgresql"
    quote = schema_editor.quote_name
    with connection.cursor() as cursor:
        if postgresql:
            cursor.execute(
                "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE t.tgname = 'govtic_ledger_guard'"
            )
        else:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_ledger_immutable'"
            )
        guarded = {row[0] for row in cursor.fetchall()}
        existing = set(connection.introspection.table_names(cursor))
    if postgresql:
        # Whole-row comparison: no trigger depends on a column, and new columns are ledger values.
        schema_editor.execute(f"""CREATE OR REPLACE FUNCTION govtic_ledger_guard() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE editable text[] := COALESCE(TG_ARGV, '{{}}');
            BEGIN
                IF TG_OP = 'DELETE' OR (to_jsonb(NEW) - editable) IS DISTINCT FROM (to_jsonb(OLD) - editable) THEN
                    RAISE EXCEPTION '{LEDGER_MESSAGE}' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END; $$""")
    for model in apps.get_models():
        table = model._meta.db_table
        if table not in LEDGER_TABLES or table in guarded or table not in existing:
            continue
        editable = LEDGER_TABLES[table]
        if postgresql:
            schema_editor.execute(
                f"CREATE TRIGGER govtic_ledger_guard BEFORE UPDATE OR DELETE ON {quote(table)} FOR EACH ROW "
                f"EXECUTE FUNCTION govtic_ledger_guard({', '.join(repr(column) for column in editable)})"
            )
        else:
            condition = " OR ".join(
                f"NEW.{quote(field.column)} IS NOT OLD.{quote(field.column)}"
                for field in model._meta.concrete_fields
                if field.column not in editable
            )
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_ledger_immutable')} BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN {condition} BEGIN SELECT RAISE(ABORT, '{LEDGER_MESSAGE}'); END"
            )


def drop_ledger_guards(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("DROP FUNCTION IF EXISTS govtic_ledger_guard() CASCADE")
        return
    for table in LEDGER_TABLES:
        schema_editor.execute(
            f"DROP TRIGGER IF EXISTS {schema_editor.quote_name(table + '_ledger_immutable')}"
        )


def ensure_identity_triggers(*, reverse=False):
    if reverse:
        return migrations.RunPython(migrations.RunPython.noop, _install_missing)
    return migrations.RunPython(_install_missing, migrations.RunPython.noop)


def ensure_semver_guard(table: str, *scope: str, relationship: str = ""):
    """Restore the version triggers of core 0003 on a table SQLite rebuilt; PostgreSQL keeps its own.

    ``relationship`` is the table's SEMVER_RELATIONSHIPS condition, when it has one.
    """

    def install(apps, schema_editor):
        if schema_editor.connection.vendor != "sqlite":
            return
        quote = schema_editor.quote_name
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = %s", [table])
            present = {row[0] for row in cursor.fetchall()}
        name = f"{table}_semver_immutable"
        if name not in present:
            condition = " OR ".join(f"NEW.{quote(col)} IS NOT OLD.{quote(col)}" for col in ("semver", *scope))
            schema_editor.execute(
                f"CREATE TRIGGER {quote(name)} BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} "
                "BEGIN SELECT RAISE(ABORT, 'Version identity is immutable'); END"
            )
        for operation in ("INSERT", "UPDATE") if relationship else ():
            name = f"{table}_semver_relationship{operation.lower()}"
            if name not in present:
                schema_editor.execute(
                    f"CREATE TRIGGER {quote(name)} BEFORE {operation} ON {quote(table)} "
                    f"FOR EACH ROW WHEN {relationship} "
                    "BEGIN SELECT RAISE(ABORT, 'Inconsistent semantic version relationship'); END"
                )

    return migrations.RunPython(install, migrations.RunPython.noop)
