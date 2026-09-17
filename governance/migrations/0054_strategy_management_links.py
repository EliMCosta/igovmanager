from urllib.parse import urlsplit, urlunsplit

from django.db import migrations


def current_link(link):
    """Frozen route cutover, including planning links predating the horizon split."""
    parts = urlsplit(link)
    if parts.scheme or parts.netloc:
        return link
    path = parts.path
    if path == "/manage/governance/planning/":
        path = "/manage/management/strategy/"
    else:
        for old, new in (
            ("/manage/governance/strategy/", "/manage/management/strategy/"),
            ("/manage/governance/planning/ict-objectives/", "/manage/management/strategy/ict-objectives/"),
            (
                "/manage/governance/planning/objective-alignments/",
                "/manage/management/strategy/objective-alignments/",
            ),
            ("/manage/governance/planning/", "/manage/management/planning/"),
        ):
            if path.startswith(old):
                path = new + path[len(old) :]
                break
    return urlunsplit(("", "", path, parts.query, parts.fragment)) if path != parts.path else link


def migrate_links(apps, schema_editor):
    alias = schema_editor.connection.alias
    for app, model, field in (("core", "Notification", "link"), ("work", "Task", "source_url")):
        records = apps.get_model(app, model).objects.using(alias)
        links = (
            records.filter(**{field + "__startswith": "/manage/governance/"})
            .order_by()
            .values_list(field, flat=True)
            .distinct()
        )
        for link in links.iterator(chunk_size=500):
            target = current_link(link)
            if target != link:
                records.filter(**{field: link}).update(**{field: target})


class Migration(migrations.Migration):
    dependencies = [("governance", "0053_architecture_navigation_links")]
    operations = [migrations.RunPython(migrate_links, migrations.RunPython.noop)]
