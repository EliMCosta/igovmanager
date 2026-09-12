from django.db import migrations


def restore_sqlite_identifiers(apps, schema_editor):
    # SQLite rebuilds tables when monetary precision and fields change, which
    # removes their existing triggers. PostgreSQL retains them on ALTER TABLE.
    if schema_editor.connection.vendor != "sqlite":
        return
    quote = schema_editor.quote_name
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or model._meta.proxy:
            continue
        table = model._meta.db_table
        columns = [model._meta.pk.column]
        if model._meta.label_lower in {"core.accessrole", "core.capability"}:
            columns.append("id")
        condition = " OR ".join(f"NEW.{quote(column)} IS NOT OLD.{quote(column)}" for column in columns)
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {quote(table + '_identity_immutable')} "
            f"BEFORE UPDATE ON {quote(table)} FOR EACH ROW WHEN {condition} BEGIN "
            "SELECT RAISE(ABORT, 'Record identifier is immutable'); END"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0016_alter_accessrole_options_alter_auditevent_options_and_more"),
        ("governance", "0017_alter_application_options_and_more"),
        ("work", "0014_alter_backlogitem_options_and_more"),
        ("compliance", "0004_alter_assessmentcampaign_options_and_more"),
        ("integrations", "0004_alter_externalmapping_options_and_more"),
    ]
    operations = [migrations.RunPython(restore_sqlite_identifiers, migrations.RunPython.noop)]
