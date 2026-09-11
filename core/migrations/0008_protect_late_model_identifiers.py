from django.db import migrations


TABLE_COLUMNS = {
    "core_moduleconfiguration": ("id",),
    "core_segregationrule": ("id",),
}


def install(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor not in {"postgresql", "sqlite"}:
        raise RuntimeError(f"Immutable identifiers are not supported on {vendor}")
    quote = schema_editor.quote_name
    for table, columns in TABLE_COLUMNS.items():
        if vendor == "postgresql":
            condition = " OR ".join(
                f"NEW.{quote(column)} IS DISTINCT FROM OLD.{quote(column)}"
                for column in columns
            )
            schema_editor.execute(
                f"CREATE TRIGGER govtic_identity_immutable BEFORE UPDATE ON {quote(table)} "
                f"FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION govtic_preserve_identifiers()"
            )
        else:
            condition = " OR ".join(
                f"NEW.{quote(column)} IS NOT OLD.{quote(column)}" for column in columns
            )
            schema_editor.execute(
                f"CREATE TRIGGER {quote(table + '_identity_immutable')} "
                f"BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} BEGIN "
                "SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
            )


def uninstall(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    quote = schema_editor.quote_name
    for table in TABLE_COLUMNS:
        if vendor == "postgresql":
            schema_editor.execute(
                f"DROP TRIGGER IF EXISTS govtic_identity_immutable ON {quote(table)}"
            )
        elif vendor == "sqlite":
            schema_editor.execute(
                f"DROP TRIGGER IF EXISTS {quote(table + '_identity_immutable')}"
            )


class Migration(migrations.Migration):
    dependencies = [("core", "0007_synced_data_permissions")]

    operations = [migrations.RunPython(install, uninstall)]
