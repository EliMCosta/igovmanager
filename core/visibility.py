"""Who reads a campaign, a risk or a process: its unit (as before), its team, chosen units or the whole module.

Whoever manages records in its unit always reads it, so a restricted record keeps someone to administer it.
Every option still needs the module's read permission in some unit.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy

from .holders import user_holders
from .permissions import CapabilityGrants


class Visibility(models.TextChoices):
    UNIT = "UNIT", gettext_lazy("Its unit (default)")
    TEAM = "TEAM", gettext_lazy("Restricted to its team")
    UNITS = "UNITS", gettext_lazy("Restricted to specific units")
    MODULE = "MODULE", gettext_lazy("Everyone with access to the module")


class VisibilityFields(models.Model):
    visibility = models.CharField(
        max_length=8,
        choices=Visibility.choices,
        default=Visibility.UNIT,
        verbose_name=gettext_lazy("Visibility"),
        help_text=gettext_lazy("Who manages records in its unit always sees it."),
    )
    visible_units = models.ManyToManyField(
        "core.OrganizationUnit", blank=True, related_name="+", verbose_name=gettext_lazy("Visible to units")
    )
    team_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="+", verbose_name=gettext_lazy("Team members")
    )
    team_holders = models.ManyToManyField(
        "core.Holder", blank=True, related_name="+", verbose_name=gettext_lazy("Team positions and roles")
    )

    class Meta:
        abstract = True


def visible_q(
    model, user, *, read, manage, unit_field: str = "unit_id", assignees: Q | None = None, grants=None
) -> Q:
    """The ``model`` rows ``user`` reads. ``read``/``manage`` are capability codes scoped by ``unit_field``;
    ``assignees`` matches the rows whose responsibles include the user (they join the team)."""
    if not getattr(user, "is_authenticated", False):
        return CapabilityGrants.NONE
    grants = grants or CapabilityGrants(user)
    if not grants.allows(read, "read"):
        return CapabilityGrants.NONE
    units = grants.units(read, "read")
    to_units = Q() if units is None else Q(visible_units__in=sorted(units))
    team = Q(team_users=user) | Q(team_holders__in=user_holders(user))
    if assignees is not None:
        team |= assignees
    rows = model._default_manager.all()
    return (
        (Q(visibility=Visibility.UNIT) & grants.scope_q(read, "read", unit_field))
        | Q(visibility=Visibility.MODULE)
        | Q(visibility=Visibility.UNITS, pk__in=rows.filter(to_units).values("pk"))
        | Q(visibility=Visibility.TEAM, pk__in=rows.filter(team).values("pk"))
        | grants.scope_q(manage, "update", unit_field)
    )


def visibility_problem(visibility, units) -> dict:
    """Field errors of a visibility choice: chosen units need units (a team always has its responsibles)."""
    if visibility == Visibility.UNITS and not units:
        return {"visible_units": gettext_lazy("Choose at least one unit.")}
    return {}


def visibility_payload(record) -> dict:
    """The visibility of ``record`` for audit trails and APIs."""
    return {
        "visibility": record.visibility,
        "visible_units": sorted(str(pk) for pk in record.visible_units.values_list("pk", flat=True)),
        "team_users": sorted(record.team_users.values_list("pk", flat=True)),
        "team_holders": sorted(str(pk) for pk in record.team_holders.values_list("pk", flat=True)),
    }


def hidden_records(model, user, grants=None):
    """The restricted ``model`` rows (risks, processes) ``user`` doesn't read, as ``authorized_queryset``
    decides: its audience, its owner's holders and who manages them in its unit read it."""
    from .holders import held_by_q

    capability = model.visibility_capability
    visible = visible_q(
        model, user, read=capability, manage=capability, assignees=held_by_q(user, "owner"), grants=grants
    )
    return model._default_manager.exclude(visibility=Visibility.UNIT).exclude(visible)
