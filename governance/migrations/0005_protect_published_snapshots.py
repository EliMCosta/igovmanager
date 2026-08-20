from django.db import migrations


def protect_snapshots(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            CREATE OR REPLACE FUNCTION govtic_protect_published_snapshot()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'published snapshots are append-only';
                END IF;
                IF NEW.id IS DISTINCT FROM OLD.id
                   OR NEW.publication_id IS DISTINCT FROM OLD.publication_id
                   OR NEW.revision IS DISTINCT FROM OLD.revision
                   OR NEW.payload IS DISTINCT FROM OLD.payload
                   OR NEW.checksum IS DISTINCT FROM OLD.checksum
                   OR NEW.approved_by_id IS DISTINCT FROM OLD.approved_by_id
                   OR NEW.published_at IS DISTINCT FROM OLD.published_at THEN
                    RAISE EXCEPTION 'published snapshot contents are immutable';
                END IF;
                RETURN NEW;
            END;
            $$
            """
        )
        cursor.execute(
            """
            CREATE TRIGGER govtic_snapshot_immutable
            BEFORE UPDATE OR DELETE ON governance_publishedsnapshot
            FOR EACH ROW EXECUTE FUNCTION govtic_protect_published_snapshot()
            """
        )


def unprotect_snapshots(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP TRIGGER IF EXISTS govtic_snapshot_immutable ON governance_publishedsnapshot")
        cursor.execute("DROP FUNCTION IF EXISTS govtic_protect_published_snapshot()")


class Migration(migrations.Migration):
    dependencies = [("governance", "0004_asynchronous_import_staging")]

    operations = [migrations.RunPython(protect_snapshots, unprotect_snapshots)]
