"""Project-owned catalog relationships shared by HTML, API and release workflows."""

from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils.translation import gettext, gettext_lazy

from governance.release_models import ItemVersion, Release, ReleaseItem
from work.release_models import ProjectReleaseLink, VersionProject


def module_enabled(key):
    from core.module_access import current_availability

    return current_availability().enabled(key)


def visible_versions(actor):
    from core.module_access import current_availability
    from governance.catalog_versions import TARGETS
    from governance.release_api import scoped

    if not actor or not module_enabled("releases"):
        return ItemVersion.objects.none()
    rows = scoped(actor, ItemVersion)
    availability = current_availability()
    for field, module in (("product", "products"), ("service", "services")):
        if not module_enabled(module):
            rows = rows.filter(**{field + "__isnull": True})
    for field, (route_name, _label) in TARGETS.items():
        if field not in ("product", "service") and not availability.route_enabled(route_name):
            rows = rows.filter(**{field + "__isnull": True})
    return rows


def visible_releases(actor):
    from governance.release_api import scoped

    if not actor or not module_enabled("releases"):
        return Release.objects.none()
    return scoped(actor, Release).exclude(
        items__version__in=ItemVersion.objects.exclude(pk__in=visible_versions(actor))
    )


def configuration_links(project, actor):
    """Return only readable records; hidden relationships are never replacement input."""
    return configuration_links_for_projects([project.pk], actor)[project.pk]


def configuration_links_for_projects(project_ids, actor):
    rows = {pk: [] for pk in project_ids}
    allowed = set(visible_releases(actor).values_list("pk", flat=True))
    contributions = (
        VersionProject.objects.filter(project_id__in=rows, version__in=visible_versions(actor))
        .prefetch_related("release_links__item")
        .order_by("version_id")
    )
    for row in contributions:
        rows[row.project_id].append(
            {
                "version": str(row.version_id),
                "releases": [
                    str(link.item.release_id)
                    for link in row.release_links.all()
                    if link.item.release_id in allowed
                ],
            }
        )
    return rows


def snapshot(project):
    return [
        {
            "version": str(row.version_id),
            "releases": sorted(str(link.item.release_id) for link in row.release_links.all()),
        }
        for row in project.version_links.prefetch_related("release_links__item").order_by("version_id")
    ]


def lock_catalog_links():
    from governance.services.releases import lock_releases

    lock_releases()


def require_editor(actor, project):
    from work.permissions import can_manage_project

    if not module_enabled("projects") or not can_manage_project(actor, project, action="update"):
        raise PermissionDenied(gettext("You cannot edit this project's catalog links."))


@transaction.atomic
def link_version(*, actor, project, version):
    """Additive entry point for contribution creation outside project settings."""
    from work.models import Project
    from work.services import _project_activity, require_open_project

    lock_catalog_links()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_editor(actor, project)
    require_open_project(project)
    if not visible_versions(actor).filter(pk=version.pk).exists():
        raise PermissionDenied(gettext("Select a version within your access."))
    contribution, created = VersionProject.objects.get_or_create(project=project, version=version)
    if created:
        if project.status == "ACTIVE":
            from work.project_configuration import require_portfolio_ready

            require_portfolio_ready(project, actor)
        _project_activity(
            project,
            actor,
            "UPDATED",
            gettext_lazy("Project version linked."),
            metadata={"version": str(version.pk)},
        )
    return contribution


def replace_links(*, actor, project, links):
    """Called inside the locked project transaction, before validating parent memberships."""
    require_editor(actor, project)
    try:
        if not isinstance(links, list):
            raise ValueError
        requested = {}
        for row in links:
            version_id = UUID(str(row["version"]))
            if version_id in requested or not isinstance(row.get("releases", []), list):
                raise ValueError
            requested[version_id] = {UUID(str(pk)) for pk in row.get("releases", [])}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValidationError(
            {"version_links": gettext("Provide unique versions and valid release IDs.")}
        ) from exc
    versions = {v.pk: v for v in visible_versions(actor).filter(pk__in=requested)}
    if versions.keys() != requested.keys():
        raise ValidationError({"version_links": gettext("Select versions within your access.")})
    allowed_releases = set(visible_releases(actor).values_list("pk", flat=True))
    for version_id, release_ids in requested.items():
        if not release_ids <= allowed_releases:
            raise ValidationError({"version_links": gettext("Select releases within your access.")})
        items = {
            item.release_id: item
            for item in ReleaseItem.objects.filter(version_id=version_id, release_id__in=release_ids)
        }
        if items.keys() != release_ids:
            raise ValidationError(
                {"version_links": gettext("Select releases containing the selected version.")}
            )
        contribution, _ = VersionProject.objects.get_or_create(project=project, version=versions[version_id])
        for link in (
            contribution.release_links.filter(item__release_id__in=allowed_releases)
            .exclude(item__release_id__in=release_ids)
            .select_related("item")
        ):
            remove_release_link(link)
        for item in items.values():
            ProjectReleaseLink.objects.get_or_create(contribution=contribution, item=item)

    for contribution in project.version_links.filter(version__in=visible_versions(actor)).exclude(
        version_id__in=requested
    ):
        if contribution.deliveries.exists():
            raise ValidationError({"version_links": gettext("A version with deliveries cannot be removed.")})
        if contribution.release_links.exclude(item__release_id__in=allowed_releases).exists():
            raise ValidationError(
                {"version_links": gettext("This version has restricted release links and must be retained.")}
            )
        contribution.release_links.all().delete()
        contribution.delete()


def remove_release_link(link):
    if link.contribution.deliveries.filter(stage__release_id=link.item.release_id).exists():
        raise ValidationError(
            {"version_links": gettext("A release with project deliveries cannot be unlinked.")}
        )
    link.delete()


def validate_memberships(project):
    for field in ("product", "service"):
        if (
            project.version_links.filter(**{f"version__{field}__isnull": False})
            .exclude(**{f"version__{field}__in": getattr(project, field + "s").all()})
            .exists()
        ):
            raise ValidationError(
                {field + "s": gettext("Remove the item's version contributions before unlinking the item.")}
            )


def ensure_delivery_link(delivery):
    if delivery.stage_id:
        item = ReleaseItem.objects.get(
            release_id=delivery.stage.release_id, version_id=delivery.contribution.version_id
        )
        ProjectReleaseLink.objects.get_or_create(contribution=delivery.contribution, item=item)
