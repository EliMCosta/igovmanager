import re
from urllib.parse import urlsplit, urlunsplit

from django.db import migrations


# Frozen route map; historical migrations never import the live resolver.
ROUTES = (
    (
        "/manage/governance/planning/cycles/(?P<pk>[^/]+)/tactical/",
        "/manage/management/planning/cycles/{pk}/tactical/",
    ),
    (
        "/manage/governance/planning/actions/(?P<pk>[^/]+)/handover/",
        "/manage/management/planning/actions/{pk}/handover/",
    ),
    (
        "/manage/governance/planning/assessments/(?P<pk>[^/]+)/consolidate/",
        "/manage/management/planning/assessments/{pk}/consolidate/",
    ),
    (
        "/manage/governance/planning/procurements/(?P<procurement_pk>[^/]+)/allocations/create/",
        "/manage/management/planning/procurements/{procurement_pk}/allocations/create/",
    ),
    (
        "/manage/governance/planning/procurements/(?P<procurement_pk>[^/]+)/allocations/(?P<pk>[^/]+)/",
        "/manage/management/planning/procurements/{procurement_pk}/allocations/{pk}/",
    ),
    ("/manage/governance/planning/value/(?P<kind>[^/]+)/", "/manage/management/planning/value/{kind}/"),
    (
        "/manage/governance/planning/value/(?P<kind>[^/]+)/create/",
        "/manage/management/planning/value/{kind}/create/",
    ),
    (
        "/manage/governance/planning/value/(?P<kind>[^/]+)/(?P<pk>[^/]+)/",
        "/manage/management/planning/value/{kind}/{pk}/",
    ),
    (
        "/manage/governance/planning/value/(?P<kind>[^/]+)/(?P<pk>[^/]+)/edit/",
        "/manage/management/planning/value/{kind}/{pk}/edit/",
    ),
    (
        "/manage/governance/planning/demands/(?P<pk>[^/]+)/(?P<operation>[^/]+)/",
        "/manage/management/planning/demands/{pk}/{operation}/",
    ),
    (
        "/manage/governance/planning/referrals/(?P<kind>[^/]+)/(?P<pk>[^/]+)/",
        "/manage/management/planning/referrals/{kind}/{pk}/",
    ),
    (
        "/manage/governance/planning/benefits/(?P<pk>[^/]+)/review/",
        "/manage/management/planning/benefits/{pk}/review/",
    ),
    (
        "/manage/governance/planning/actions/(?P<pk>[^/]+)/projects/",
        "/manage/management/planning/actions/{pk}/projects/",
    ),
    (
        "/manage/governance/planning/actions/(?P<pk>[^/]+)/projects/create/",
        "/manage/management/planning/actions/{pk}/projects/create/",
    ),
    ("/manage/governance/planning/", "/manage/governance/strategy/"),
    (
        "/manage/governance/planning/ict\\-objectives/(?P<objective_pk>[^/]+)/alignments/create/",
        "/manage/governance/strategy/ict-objectives/{objective_pk}/alignments/create/",
    ),
    (
        "/manage/governance/planning/ict\\-objectives/(?P<objective_pk>[^/]+)/alignments/(?P<pk>[^/]+)/edit/",
        "/manage/governance/strategy/ict-objectives/{objective_pk}/alignments/{pk}/edit/",
    ),
    (
        "/manage/governance/planning/objective\\-alignments/(?P<pk>[^/]+)/delete/",
        "/manage/governance/strategy/objective-alignments/{pk}/delete/",
    ),
    ("/manage/governance/planning/ict\\-objectives/", "/manage/governance/strategy/ict-objectives/"),
    (
        "/manage/governance/planning/ict\\-objectives/(?P<pk>[^/]+)/",
        "/manage/governance/strategy/ict-objectives/{pk}/",
    ),
)


def current_link(link):
    parts = urlsplit(link)
    if parts.scheme or parts.netloc:
        return link
    for pattern, target in ROUTES:
        match = re.fullmatch(pattern, parts.path)
        if match:
            return urlunsplit(("", "", target.format(**match.groupdict()), parts.query, parts.fragment))
    return link


def migrate_links(apps, schema_editor):
    alias = schema_editor.connection.alias
    for app, model, field in (("core", "Notification", "link"), ("work", "Task", "source_url")):
        records = apps.get_model(app, model).objects.using(alias)
        links = (
            records.filter(**{field + "__startswith": "/manage/governance/planning/"})
            .order_by()
            .values_list(field, flat=True)
            .distinct()
        )
        for link in links.iterator(chunk_size=500):
            target = current_link(link)
            if target != link:
                records.filter(**{field: link}).update(**{field: target})


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0050_planning_horizons"),
        ("core", "0027_business_semver_data"),
        ("work", "0022_task_source_management_links"),
    ]
    operations = [migrations.RunPython(migrate_links, migrations.RunPython.noop)]
