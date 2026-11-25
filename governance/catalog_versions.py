"""Shared item context for server-rendered version management."""

from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import resolve, reverse
from django.utils.translation import gettext, gettext_lazy

from core.list_filters import PAGE_SIZE
from core.module_access import availability_for_request, require_modules
from core.permissions import direction_read_scope, has_action_capability
from core.semver import parse
from governance import release_api as api
from governance.release_models import DeploymentState, ItemVersion, VersionDependency
from governance.services import releases as services

TARGETS = {
    "product": ("management:product-detail", gettext_lazy("Product")),
    "service": ("management:service-detail", gettext_lazy("Service")),
    "application": ("management:application-detail", gettext_lazy("Application")),
    "configuration_item": ("management:configuration-item-detail", gettext_lazy("Configuration item")),
    "technical_document": ("management:release-record", gettext_lazy("Technical document")),
    "guiding_document": ("management:guiding-document-detail", gettext_lazy("Guiding document")),
    "process": ("management:process-detail", gettext_lazy("Process")),
}


def item_url(field, item):
    return reverse(
        TARGETS[field][0], args=["documents", item.pk] if field == "technical_document" else [item.pk]
    )


def resolve_target(request, key):
    field, _, pk = key.partition(":")
    if field not in TARGETS:
        raise Http404
    try:
        pk = UUID(pk)
    except (ValueError, TypeError) as exc:
        raise Http404 from exc
    if not availability_for_request(request).route_enabled(TARGETS[field][0]):
        raise PermissionDenied
    model = ItemVersion._meta.get_field(field).related_model
    return field, get_object_or_404(api.scoped(request.user, model), pk=pk)


def item_context(request, field, item, *, version_screen=False):
    field, item = resolve_target(request, f"{field}:{item.pk}")
    url = item_url(field, item)
    active = "versions" if version_screen else request.GET.get("tab", "overview")
    if active not in {"overview", "versions"}:
        raise Http404
    enabled = availability_for_request(request).enabled("releases")
    can_read = enabled and has_action_capability(
        request.user,
        services.VERSION_CAP,
        "read",
        unit_id=direction_read_scope(item._meta.label_lower, item.unit_id),
    )
    if active == "versions":
        require_modules(request, "releases")
        if not can_read:
            raise PermissionDenied
    is_guiding_document = field == "guiding_document"
    versions_label = gettext("Release versions")
    context = {
        "catalog_item": item,
        "catalog_type": TARGETS[field][1],
        "catalog_is_guiding_document": is_guiding_document,
        "catalog_versions_label": versions_label,
        "catalog_create_version_label": gettext("New release version"),
        "catalog_overview_url": url,
        "catalog_versions_url": url + "?tab=versions",
        "catalog_tab": active,
        "catalog_can_read": can_read,
        # Process versions come from approved TO BE models, not from this form.
        "catalog_create_url": reverse("management:release-version-create") + f"?target={field}:{item.pk}"
        if can_read
        and field != "process"
        and has_action_capability(
            request.user, services.VERSION_CAP, "create", unit_id=str(item.unit_id or "")
        )
        else "",
    }
    if active == "versions":
        request.catalog_navigation_match = resolve(url)
        request.catalog_breadcrumbs = [
            {"label": str(item), "url": url},
            {"label": versions_label, "url": context["catalog_versions_url"]},
        ]
    if active == "versions" and not version_screen:
        versions = (
            api.scoped(request.user, ItemVersion).filter(**{field: item}).order_by("-created_at", "-pk")
        )
        if project := request.GET.get("project"):
            from work.permissions import project_queryset_for_user

            if not availability_for_request(request).enabled("projects"):
                raise PermissionDenied
            try:
                project_id = UUID(project)
            except ValueError as exc:
                raise Http404 from exc
            project_obj = get_object_or_404(
                project_queryset_for_user(request.user, detail=True), pk=project_id
            )
            versions = versions.filter(project_links__project_id=project_id).distinct()
            context["version_project_filter"] = project_obj
        context["version_page"] = Paginator(
            sorted(versions, key=lambda version: parse(version.label), reverse=True), PAGE_SIZE
        ).get_page(request.GET.get("page"))
    elif active == "overview" and can_read:
        context["catalog_deployments"] = (
            api.scoped(request.user, DeploymentState)
            .filter(**{field: item})
            .select_related("target_environment", "installed", "available")
            .order_by("target_environment__environment", "target_environment__audience")
        )
    return context


def version_context(request, version):
    if request.GET.get("target", version.target_key) != version.target_key:
        raise Http404
    return item_context(request, version.target_field, version.target, version_screen=True)


def related_version(record):
    from work.release_models import ReleaseDelivery, VersionProject

    if isinstance(record, ItemVersion):
        return record
    if isinstance(record, VersionDependency):
        return record.source
    if isinstance(record, VersionProject):
        return record.version
    if isinstance(record, ReleaseDelivery):
        return record.contribution.version
    return None
