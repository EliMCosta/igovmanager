from importlib import import_module

from django.db import migrations


def migrate_task_source_links(apps, schema_editor):
    # Reuse the frozen cutover mapping, never the live URL configuration.
    cutover = import_module("core.migrations.0026_notification_management_links")
    tasks = apps.get_model("work", "Task").objects.using(schema_editor.connection.alias)
    cutover.migrate_links(tasks, "source_url")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0026_notification_management_links"),
        ("work", "0021_project_approach_views"),
    ]
    operations = [migrations.RunPython(migrate_task_source_links, migrations.RunPython.noop)]
