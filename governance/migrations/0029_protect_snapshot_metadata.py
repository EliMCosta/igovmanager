from importlib import import_module

from django.db import migrations


def protect_metadata(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("""
        CREATE OR REPLACE FUNCTION govtic_protect_published_snapshot()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'published snapshots are append-only';
            END IF;
            IF (to_jsonb(NEW) - 'withdrawn_at') IS DISTINCT FROM
               (to_jsonb(OLD) - 'withdrawn_at') THEN
                RAISE EXCEPTION 'published snapshot contents are immutable';
            END IF;
            RETURN NEW;
        END;
        $$
    """)


def restore_previous_protection(apps, schema_editor):
    previous = import_module("governance.migrations.0005_protect_published_snapshots")
    previous.unprotect_snapshots(apps, schema_editor)
    previous.protect_snapshots(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("governance", "0028_ictplanrevision_no_budget_reason_and_more")]
    operations = [migrations.RunPython(protect_metadata, restore_previous_protection)]
