"""Project portfolio references and derived consultation responsibilities."""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext

from core.permissions import scope_queryset

OKR_RESOURCES = {"ciclos", "objetivos", "resultados-chave", "check-ins", "contribuicoes"}


def project_product_managers(project, actor=None):
    products, services = project.products.all(), project.services.all()
    if actor is not None:
        products, services = scope_queryset(products, actor), scope_queryset(services, actor)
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
    return user.is_active and (
        project.products.filter(owner_id=user.pk).exists()
        or project.services.filter(owner_id=user.pk).exists()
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
    for name, route in (("products", "product-detail"), ("services", "service-detail")):
        rows.extend(
            {
                "item": item,
                "route": f"management:{route}",
                "kind": name,
            }
            for item in scope_queryset(getattr(project, name).all(), actor).select_related("owner")
        )
    return rows


def portfolio_issues(project, actor):
    if not project.products.exists() and not project.services.exists():
        return [gettext("Select at least one product or service before starting or resuming the project.")]
    issues = []
    for name in ("products", "services"):
        invalid = getattr(project, name).filter(Q(owner__isnull=True) | Q(owner__is_active=False))
        visible = scope_queryset(invalid, actor)
        issues.extend(
            gettext("%(item)s needs an active owner in the portfolio.") % {"item": item.name}
            for item in visible
        )
        if invalid.exclude(pk__in=visible.values("pk")).exists():
            issues.append(
                gettext("A restricted portfolio item needs an active owner. Contact its administrator.")
            )
    return issues


def require_portfolio_ready(project, actor):
    issues = portfolio_issues(project, actor)
    if issues:
        raise ValidationError(issues)


def require_okr_enabled(project):
    if not project.okr_enabled:
        raise ValidationError(gettext("Enable OKRs in project settings to edit these records."))
