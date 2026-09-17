from urllib.parse import urlsplit, urlunsplit

from django.db import migrations


# Frozen cutover paths, independent of the live URL configuration.
OLD_PREFIX = "/manage/management/architecture/"
NEW_PREFIX = "/manage/governance/architecture/"


def migrate_links(apps, schema_editor):
    alias = schema_editor.connection.alias
    for app, model, field in (("core", "Notification", "link"), ("work", "Task", "source_url")):
        records = apps.get_model(app, model).objects.using(alias)
        links = (
            records.filter(**{field + "__startswith": OLD_PREFIX})
            .order_by()
            .values_list(field, flat=True)
            .distinct()
        )
        for link in links.iterator(chunk_size=500):
            parts = urlsplit(link)
            target = urlunsplit(
                ("", "", NEW_PREFIX + parts.path[len(OLD_PREFIX) :], parts.query, parts.fragment)
            )
            records.filter(**{field: link}).update(**{field: target})


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0052_ux_review_labels"),
        ("core", "0031_remove_global_overview_links"),
        ("work", "0023_ux_review_labels"),
    ]
    operations = [migrations.RunPython(migrate_links, migrations.RunPython.noop)]
