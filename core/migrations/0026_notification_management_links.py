from urllib.parse import urlsplit, urlunsplit

from django.db import migrations


# Frozen cutover paths: migrations must not depend on the live URL configuration.
PREFIXES = {
    **{
        f"{name}/": f"portfolio/{name}/"
        for name in (
            "process-cycles",
            "process-models",
            "processes",
            "portfolio-management",
            "projects",
            "services",
            "suppliers",
            "contracts",
            "products",
            "applications",
            "configuration-items",
        )
    },
    **{
        f"{name}/": f"management/{name}/"
        for name in ("architecture", "service-management", "releases", "topology")
    },
    **{
        f"governance/{name}/": f"management/{name}/"
        for name in (
            "report-profiles",
            "risks",
            "referrals",
            "grc-reports",
            "correspondence",
            "indicators",
            "measurements",
            "changes",
            "continuity",
            "suppliers",
        )
    },
    **{
        f"{name}/": f"operation/{name}/"
        for name in ("publications", "queue", "pages", "exports", "imports", "audit")
    },
    "planning/": "governance/planning/",
    "compliance/": "management/compliance/",
    **{
        f"{name}/": f"{name}/"
        for name in ("governance", "help", "scope", "tasks", "notifications", "settings")
    },
}


def migrate_links(records, field):
    links = (
        records.filter(**{f"{field}__startswith": "/management/"})
        .order_by()
        .values_list(field, flat=True)
        .distinct()
    )
    for link in links.iterator(chunk_size=500):
        parts = urlsplit(link)
        relative = parts.path.removeprefix("/management/")
        if not relative:
            target = "overview/"
        else:
            target = next(
                (new + relative[len(old) :] for old, new in PREFIXES.items() if relative.startswith(old)),
                None,
            )
        if target is not None:
            records.filter(**{field: link}).update(
                **{field: urlunsplit(("", "", "/manage/" + target, parts.query, parts.fragment))}
            )


def migrate_notification_links(apps, schema_editor):
    notifications = apps.get_model("core", "Notification").objects.using(schema_editor.connection.alias)
    migrate_links(notifications, "link")


class Migration(migrations.Migration):
    dependencies = [("core", "0025_process_publication_permission")]
    operations = [migrations.RunPython(migrate_notification_links, migrations.RunPython.noop)]
