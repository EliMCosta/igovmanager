"""Database guards for the immutable calendar history and execution ownership."""

from django.db import migrations


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    with schema_editor.connection.cursor() as cursor:
        for table in ("work_routineschedule", "work_routineoccurrence"):
            name = f"{table}_history_immutable"
            if vendor == "sqlite":
                cursor.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, 'routine history is immutable'); END"
                )
            elif vendor == "postgresql":
                cursor.execute(
                    f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'routine history is immutable' USING ERRCODE = '23514'; END; $$"
                )
                cursor.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
                cursor.execute(
                    f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"
                )


def uninstall(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table in ("work_routineschedule", "work_routineoccurrence"):
            name = f"{table}_history_immutable"
            if schema_editor.connection.vendor == "sqlite":
                cursor.execute(f"DROP TRIGGER IF EXISTS {name}")
            elif schema_editor.connection.vendor == "postgresql":
                cursor.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
                cursor.execute(f"DROP FUNCTION IF EXISTS {name}()")


def protect_calendar_history():
    return migrations.RunPython(install, uninstall)
