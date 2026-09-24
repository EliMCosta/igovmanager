from importlib import import_module

from django.db import migrations


def restore_identifiers(apps, schema_editor):
    # Existing databases may have applied 0058/0059 before their table-rebuild
    # guards were added. Replaying those edited migrations is not an upgrade path.
    import_module("core.migrations.0017_restore_sqlite_identifier_protection").restore_sqlite_identifiers(
        apps, schema_editor
    )


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0061_glossary_labels"),
    ]

    # Preserve the repaired guards when rolling back this data-only migration.
    operations = [migrations.RunPython(restore_identifiers, migrations.RunPython.noop)]
