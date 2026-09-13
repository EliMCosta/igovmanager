from importlib import import_module

from django.db import migrations


def install(apps, schema_editor):
    if schema_editor.connection.vendor == "sqlite":
        import_module("core.migrations.0017_restore_sqlite_identifier_protection").restore_sqlite_identifiers(
            apps, schema_editor
        )
        schema_editor.execute("""
            CREATE TRIGGER IF NOT EXISTS itemversion_creator_immutable
            BEFORE UPDATE ON governance_itemversion FOR EACH ROW
            WHEN NEW.created_by_id IS NOT OLD.created_by_id
            BEGIN SELECT RAISE(ABORT, 'Version creator is immutable'); END
        """)
    else:
        schema_editor.execute(
            "DROP TRIGGER IF EXISTS govtic_identity_immutable ON integrations_glpiwebhooksubscription"
        )
        schema_editor.execute("""
            CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON integrations_glpiwebhooksubscription
            FOR EACH ROW WHEN (NEW.id IS DISTINCT FROM OLD.id) EXECUTE FUNCTION govtic_preserve_identifiers()
        """)
        schema_editor.execute(
            "DROP TRIGGER IF EXISTS itemversion_creator_immutable ON governance_itemversion"
        )
        schema_editor.execute("""
            CREATE TRIGGER itemversion_creator_immutable BEFORE UPDATE ON governance_itemversion
            FOR EACH ROW WHEN (NEW.created_by_id IS DISTINCT FROM OLD.created_by_id)
            EXECUTE FUNCTION govtic_preserve_identifiers()
        """)


def uninstall(apps, schema_editor):
    suffix = " ON governance_itemversion" if schema_editor.connection.vendor == "postgresql" else ""
    schema_editor.execute("DROP TRIGGER IF EXISTS itemversion_creator_immutable" + suffix)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0019_totpenrollmentauthorization_expires_at_and_more"),
        ("governance", "0018_itemversion_created_by"),
        ("integrations", "0005_alter_glpiconnection_access_token_and_more"),
    ]
    operations = [migrations.RunPython(install, uninstall)]
