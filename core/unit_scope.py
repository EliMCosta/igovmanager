from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.urls import reverse
from django.utils.translation import gettext

from .models import OrganizationUnit
from .permissions import MANAGEMENT_UNIT_SCOPE_ATTR

MANAGEMENT_UNIT_SCOPE_SESSION_KEY = "management_unit_scope"


@dataclass(frozen=True)
class UnitScope:
    unit_ids: frozenset[str]
    includes_institutional: bool

    def query(self, field: str = "unit_id") -> Q:
        query = Q(**{f"{field}__in": self.unit_ids})
        if self.includes_institutional:
            query |= Q(**{f"{field}__isnull": True})
        return query

    def contains(self, unit_id) -> bool:
        if not unit_id:
            return self.includes_institutional
        return str(unit_id) in self.unit_ids


def resolve_unit_scope(unit: OrganizationUnit) -> UnitScope:
    """Resolve the selected subtree once for this request's unit instance."""
    cached = getattr(unit, "_resolved_management_scope", None)
    if cached is not None:
        return cached
    children = defaultdict(list)
    for unit_id, parent_id in OrganizationUnit.objects.values_list("pk", "parent_id"):
        children[str(parent_id)].append(str(unit_id))
    pending = [str(unit.pk)]
    visited = set()
    while pending:
        unit_id = pending.pop()
        if unit_id in visited:
            raise ValidationError(gettext("The unit hierarchy cannot contain cycles."))
        visited.add(unit_id)
        pending.extend(children[unit_id])
    scope = UnitScope(frozenset(visited), includes_institutional=unit.parent_id is None)
    unit._resolved_management_scope = scope
    return scope


def unit_scope_query(unit: OrganizationUnit | None, field: str = "unit_id") -> Q:
    return resolve_unit_scope(unit).query(field) if unit is not None else Q()


def active_unit_scope(user) -> UnitScope | None:
    from .permissions import active_unit_scope_id

    unit_id = active_unit_scope_id(user)
    if not unit_id:
        return None
    unit = getattr(user, "_management_unit_scope", None)
    if unit is None or str(unit.pk) != unit_id:
        unit = OrganizationUnit.objects.get(pk=unit_id)
        user._management_unit_scope = unit
    return resolve_unit_scope(unit)


def available_management_units(user) -> QuerySet:
    queryset = OrganizationUnit.objects.all()
    from .models import Capability, RoleAssignment

    # The selector serves every data module, so derive its roots from all
    # active non-configuration assignments instead of the governance subset.
    # A global data assignment makes every unit a valid starting point.
    data_role_ids = Capability.objects.exclude(category="SETTINGS").values("roles__code")
    assignments = (
        RoleAssignment.objects.filter(user=user, role__active=True, role_id__in=data_role_ids)
        .exclude(role_id="ADMIN")
        .distinct()
    )
    if assignments.filter(unit__isnull=True).exists():
        return queryset

    # An assignment to a parent unit authorizes selecting any descendant as
    # the active management scope.  The data query still intersects that
    # selection with the assigned roots, so exposing the descendant here does
    # not widen the user's authorization.
    roots = {str(value) for value in assignments.filter(unit__isnull=False).values_list("unit_id", flat=True)}
    if not roots:
        return queryset.none()
    children = defaultdict(list)
    for unit_id, parent_id in queryset.values_list("pk", "parent_id"):
        children[str(parent_id)].append(str(unit_id))
    visible = set()
    pending = list(roots)
    while pending:
        unit_id = str(pending.pop())
        if unit_id in visible:
            continue
        visible.add(unit_id)
        pending.extend(children[unit_id])
    return queryset.filter(pk__in=visible)


def selectable_management_units(user) -> QuerySet:
    """Omit the sole organization root, already covered by the default scope."""
    other_roots = OrganizationUnit.objects.filter(parent__isnull=True).exclude(pk=OuterRef("pk"))
    return available_management_units(user).filter(Q(parent__isnull=False) | Exists(other_roots))


def bind_management_unit_scope(request) -> None:
    request.management_unit_scope = None
    request.user._management_unit_scope = None
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, "")
    if not request.user.is_authenticated or not request.path.startswith(reverse("management:index")):
        return

    selected_id = str(request.session.get(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, "") or "")
    if not selected_id:
        return
    try:
        UUID(selected_id)
    except ValueError:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)
        return
    selected = selectable_management_units(request.user).filter(pk=selected_id).first()
    if selected is None:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)
        return
    request.management_unit_scope = selected
    request.user._management_unit_scope = selected
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, str(selected.pk))
