"""Project portfolio references and derived consultation responsibilities."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext

from core.permissions import authorized_queryset

OKR_RESOURCES = {"cycles", "objectives", "key-results", "check-ins", "contributions"}


def approach_defaults(approach):
    agile = approach == "SCRUM"
    return {
        "gantt_enabled": not agile,
        "kanban_enabled": agile,
        "default_scheduling_mode": "MANUAL" if agile else "AUTO",
    }


def require_project_view(project, view):
    from django.http import Http404

    if view in {"gantt", "kanban"} and not getattr(project, f"{view}_enabled"):
        raise Http404(gettext("This view is disabled in project Settings."))


def validate_traditional_tasks(project):
    """Preflight an approach change without rewriting existing task records."""
    incompatible = project.tasks.filter(
        (Q(parent__isnull=True) & ~Q(structure_type="PACKAGE"))
        | Q(assignee__isnull=True, required_role__isnull=True, required_capability__isnull=True)
    )
    if incompatible.exists():
        raise ValidationError(
            {
                "approach": gettext(
                    "Before switching to Traditional, place every task and milestone in a delivery "
                    "and give every item an owner or assignment-pool requirement."
                )
            }
        )


def project_product_managers(project, actor=None):
    products, services = project.products.all(), project.services.all()
    if actor is not None:
        products, services = authorized_queryset(products, actor), authorized_queryset(services, actor)
    return (
        get_user_model()
        .objects.filter(
            Q(pk__in=products.values("owner_id")) | Q(pk__in=services.values("owner_id")),
            is_active=True,
        )
        .distinct()
        .order_by("first_name", "last_name", "username")
    )


def is_portfolio_participant(user, project):
    # .all() reuses a list's prefetch; a project links few portfolio items.
    return user.is_active and any(
        item.owner_id == user.pk for item in (*project.products.all(), *project.services.all())
    )


def project_team(project, actor):
    owners = {owner.pk: owner for owner in project_product_managers(project, actor)}
    rows = []
    for member in project.memberships.select_related("user", "unit"):
        rows.append(
            {
                "user": member.user,
                "unit": member.unit,
                "membership": member,
                "portfolio_owner": member.user_id in owners,
            }
        )
        owners.pop(member.user_id, None)
    rows.extend(
        {"user": owner, "unit": None, "membership": None, "portfolio_owner": True}
        for owner in owners.values()
    )
    return rows


def portfolio_rows(project, actor):
    rows = []
    from .catalog_links import module_enabled

    for name, route in (("products", "product-detail"), ("services", "service-detail")):
        if not module_enabled(name):
            continue
        rows.extend(
            {
                "item": item,
                "route": f"management:{route}",
                "kind": name,
            }
            for item in authorized_queryset(getattr(project, name).all(), actor).select_related("owner")
        )
    from .catalog_links import visible_releases, visible_versions
    from .release_models import ProjectReleaseLink

    versions = {v.pk: v for v in visible_versions(actor).filter(project_links__project=project)}
    releases = visible_releases(actor)
    by_version = {}
    for link in ProjectReleaseLink.objects.filter(
        contribution__project=project,
        item__release__in=releases,
        contribution__version_id__in=versions,
    ).select_related("item__release"):
        by_version.setdefault(link.contribution.version_id, []).append(link.item.release)
    for row in rows:
        field = "product_id" if row["kind"] == "products" else "service_id"
        row["versions"] = [
            {"item": version, "releases": by_version.get(version.pk, [])}
            for version in versions.values()
            if getattr(version, field) == row["item"].pk
        ]
    return rows


def portfolio_issues(project, actor):
    from work.catalog_links import module_enabled

    names = [name for name in ("products", "services") if module_enabled(name)]
    if not names:
        return []
    if not any(getattr(project, name).exists() for name in names):
        return [gettext("Select at least one product or service before starting or resuming the project.")]
    issues = []
    for name in names:
        invalid = getattr(project, name).filter(Q(owner__isnull=True) | Q(owner__is_active=False))
        visible = authorized_queryset(invalid, actor)
        issues.extend(
            gettext("%(item)s needs an active owner in the portfolio.") % {"item": item.name}
            for item in visible
        )
        if invalid.exclude(pk__in=visible.values("pk")).exists():
            issues.append(
                gettext("A restricted portfolio item needs an active owner. Contact its administrator.")
            )
    return issues


def planning_issues(project):
    """Why starting (or reopening) the project would fail the planning gate, if it would.

    Each issue links to where it is fixed: a per-action reason from ``require_actions``
    already carries its own link, and the generic "no linked action" message gets one
    to this project's settings, where the link is created.
    """
    if project.status not in {"PLANNED", "COMPLETED"} or project.legacy_unplanned or not project.pk:
        return []
    from django.urls import reverse

    from core.issues import Issue
    from governance.services import pdca

    try:
        pdca.require_project(project)
    except ValidationError as exc:
        settings_url = reverse("management:project-edit", args=[project.pk])
        return [
            error.message if isinstance(error.message, Issue) else Issue(str(error.message), url=settings_url)
            for error in exc.error_list
        ]
    return []


def require_portfolio_ready(project, actor):
    issues = portfolio_issues(project, actor)
    if issues:
        raise ValidationError(issues)


def require_okr_enabled(project):
    if not project.okr_enabled:
        raise ValidationError(gettext("Enable OKRs in project settings to edit these records."))
