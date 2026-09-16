from django.db import migrations

from core.semver_migration import SPECS, mapping


def forward(apps, schema_editor):
    connection = schema_editor.connection
    tables = sorted([table for table, *_ in SPECS] + ["governance_itemversion"])
    quote = schema_editor.quote_name
    if connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE " + ", ".join(map(quote, tables)) + " IN ACCESS EXCLUSIVE MODE")
    changes = mapping(connection)
    if connection.vendor == "postgresql":
        for table in tables:
            schema_editor.execute(f"ALTER TABLE {quote(table)} DISABLE TRIGGER USER")
    for change in changes:
        values = change["values"]
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {quote(change['table'])} SET "
                + ", ".join(f"{quote(key)} = %s" for key in values)
                + " WHERE id = %s",
                [*values.values(), change["id"]],
            )
    if connection.vendor == "postgresql":
        for table in tables:
            schema_editor.execute(f"ALTER TABLE {quote(table)} ENABLE TRIGGER USER")


def backward(apps, schema_editor):
    # Restore only the identifiers we changed; all other historic data is untouched.
    connection = schema_editor.connection
    if connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE governance_itemversion IN ACCESS EXCLUSIVE MODE")
        schema_editor.execute("ALTER TABLE governance_itemversion DISABLE TRIGGER USER")
    schema_editor.execute("UPDATE governance_itemversion SET label=legacy_label WHERE legacy_label <> ''")
    if connection.vendor == "postgresql":
        schema_editor.execute("ALTER TABLE governance_itemversion ENABLE TRIGGER USER")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0026_notification_management_links"),
        ("governance", "0040_grcreport_semver_grcreport_version_series_and_more"),
        ("compliance", "0005_baselinerevision_semver_controltestrevision_semver_and_more"),
    ]
    operations = [migrations.RunPython(forward, backward)]
