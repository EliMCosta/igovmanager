from importlib import import_module

from django.db import migrations


def install(apps, schema_editor):
    # Late model batches (acquisitions, planning horizons) were created after the
    # last protection migration; reinstall identifier triggers over every current table.
    if schema_editor.connection.vendor == "sqlite":
        import_module("core.migrations.0017_restore_sqlite_identifier_protection").restore_sqlite_identifiers(
            apps, schema_editor
        )
        return
    quote = schema_editor.quote_name
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or model._meta.proxy:
            continue
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        condition = " OR ".join(f"NEW.{quote(col)} IS DISTINCT FROM OLD.{quote(col)}" for col in columns)
        table = quote(model._meta.db_table)
        schema_editor.execute(f"DROP TRIGGER IF EXISTS govtic_identity_immutable ON {table}")
        schema_editor.execute(
            f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {table} "
            f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0032_alter_useridentity_preferred_language"),
        ("governance", "0055_alter_governancesettings_default_language"),
    ]
    operations = [migrations.RunPython(install, migrations.RunPython.noop)]
