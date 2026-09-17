from urllib.parse import urlsplit, urlunsplit

from django.db import migrations


def update_overview_links(apps, schema_editor):
    for app, model, field in (("core", "Notification", "link"), ("work", "Task", "source_url")):
        records = apps.get_model(app, model).objects.using(schema_editor.connection.alias)
        links = (
            records.filter(**{f"{field}__startswith": "/manage/overview/"})
            .order_by()
            .values_list(field, flat=True)
            .distinct()
        )
        for link in links.iterator(chunk_size=500):
            parts = urlsplit(link)
            if parts.path == "/manage/overview/":
                records.filter(**{field: link}).update(
                    **{field: urlunsplit(("", "", "/manage/", parts.query, parts.fragment))}
                )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0030_acquisition_execution_permissions"),
        ("work", "0022_task_source_management_links"),
    ]
    operations = [migrations.RunPython(update_overview_links, migrations.RunPython.noop)]
