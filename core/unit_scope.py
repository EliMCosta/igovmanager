from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.urls import reverse

from .models import OrganizationUnit, Role, RoleAssignment
from .permissions import MANAGEMENT_UNIT_SCOPE_ATTR, UnitTree, is_configuration_capability, unit_tree

MANAGEMENT_UNIT_SCOPE_SESSION_KEY = "management_unit_scope"

# Pages whose content the selected unit does not narrow: navigation items,
# the settings section and entry routes of otherwise filtered items.
UNIT_SCOPE_EXEMPT_ITEMS = frozenset({"pages", "imports", "jobs", "audit"})
UNIT_SCOPE_EXEMPT_ROUTES = frozenset(
    {
        ("management", "risk-policy-list"),
        ("management", "grc-report-list"),
        ("management", "process-reference-list"),
        ("management", "planning-cycle-detail"),
        ("compliance", "catalog-list"),
    }
)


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
    scope = UnitScope(
        frozenset(unit_tree().descendant_ids([unit.pk])), includes_institutional=unit.parent_id is None
    )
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


def _data_roots(rows) -> set[str] | None:
    """Units of the data assignments in (role_id, unit_id, capability) rows; None when one is global.

    The selector serves every data module, so every active assignment with a
    non-configuration capability counts, except the Administrator role.
    """
    roots = set()
    for role_id, unit_id, code in rows:
        if code and role_id != Role.ADMIN and not is_configuration_capability(code):
            if unit_id is None:
                return None
            roots.add(str(unit_id))
    return roots


def available_management_units(user) -> QuerySet:
    queryset = OrganizationUnit.objects.all()
    roots = _data_roots(
        RoleAssignment.objects.filter(user=user, role__active=True).values_list(
            "role_id", "unit_id", "role__capabilities__code"
        )
    )
    if roots is None:
        return queryset
    # An assignment reads its unit and every descendant, so each of them is
    # a valid selection. Selecting only narrows the data; it grants nothing.
    return queryset.filter(pk__in=unit_tree().descendant_ids(roots)) if roots else queryset.none()


@dataclass(frozen=True)
class UnitOption:
    pk: str
    label: str


def management_unit_options(rows, selected: OrganizationUnit | None = None) -> list[UnitOption]:
    """Selector options in tree order, indented by depth, from loaded assignment rows.

    They mirror ``selectable_management_units`` without inactive units, unless
    selected. Omit a single option only when its subtree covers the default unit scope.
    """
    roots = _data_roots(rows)
    if roots == set():
        return []
    units = list(OrganizationUnit.objects.values_list("pk", "parent_id", "code", "name", "active"))
    tree = UnitTree((pk, parent_id) for pk, parent_id, *_ in units)
    reachable = None if roots is None else tree.descendant_ids(roots)
    labels = {str(pk): (f"{code} — {name}", active) for pk, _, code, name, active in units}
    tops = [str(pk) for pk, parent_id, *_ in units if parent_id is None]
    selected_id = str(selected.pk) if selected else ""
    options, pending = [], [(unit_id, 0) for unit_id in reversed(tops)]
    while pending:
        unit_id, depth = pending.pop()
        label, active = labels[unit_id]
        shown = (
            (reachable is None or unit_id in reachable)
            and (active or unit_id == selected_id)
            and tops != [unit_id]  # The sole root is the default scope.
        )
        if shown:
            indent = "\u00a0\u00a0\u00a0" * (depth - 1) + "↳\u00a0" if depth else ""
            options.append(UnitOption(unit_id, indent + label))
        pending.extend((child, depth + shown) for child in reversed(tree.children.get(unit_id, ())))
    if len(options) == 1 and options[0].pk != selected_id:
        default_units = set(labels) if reachable is None else reachable
        if tree.descendant_ids([options[0].pk]) == default_units:
            return []
    return options


def unit_scope_exempt(request, navigation) -> bool:
    """Whether the selected unit leaves this page's content unchanged."""
    match = getattr(request, "resolver_match", None)
    return (
        navigation.get("section") == "settings"
        or navigation.get("item") in UNIT_SCOPE_EXEMPT_ITEMS
        or (match is not None and (match.namespace, match.url_name) in UNIT_SCOPE_EXEMPT_ROUTES)
    )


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
