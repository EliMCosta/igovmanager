from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from django.contrib.auth.models import AbstractBaseUser
from django.db import connection
from django.db.models import Q, QuerySet

from .access_control import CRUD_ACTIONS, EXTRA_ACTIONS, LEGACY_ACTIONS
from .models import (
    CONFIGURATION_CAPABILITIES,
    CapabilityCode,
    OrganizationUnit,
    Role,
    RoleAssignment,
)

_read_capability_snapshot = ContextVar("read_capability_snapshot", default=None)
_unit_tree = ContextVar("unit_tree", default=None)


class UnitTree:
    """Parent and child links of every unit; walks stop at cycles."""

    def __init__(self, rows):
        self.parent: dict[str, str | None] = {}
        self.children: dict[str, list[str]] = {}
        for unit_id, parent_id in rows:
            unit_id, parent_id = str(unit_id), str(parent_id) if parent_id else None
            self.parent[unit_id] = parent_id
            if parent_id:
                self.children.setdefault(parent_id, []).append(unit_id)

    def descendant_ids(self, unit_ids: Iterable) -> set[str]:
        """The given units plus every unit below them."""
        found, pending = set(), [str(unit_id) for unit_id in unit_ids]
        while pending:
            unit_id = pending.pop()
            if unit_id not in found:
                found.add(unit_id)
                pending.extend(self.children.get(unit_id, ()))
        return found

    def ancestor_ids(self, unit_id) -> list[str]:
        """The units above ``unit_id``, nearest first."""
        found, seen = [], {str(unit_id)}
        parent = self.parent.get(str(unit_id))
        while parent and parent not in seen:
            found.append(parent)
            seen.add(parent)
            parent = self.parent.get(parent)
        return found


@contextmanager
def unit_tree_scope():
    """Read the unit tree at most once inside the block; nested blocks share it."""
    if _unit_tree.get() is not None:
        yield
        return
    token = _unit_tree.set({"tree": None, "live": False})
    try:
        yield
    finally:
        _unit_tree.reset(token)


def unit_tree() -> UnitTree:
    # ponytail: one full read of the unit table per scope; recursive CTE if units reach the thousands.
    from . import cache_epochs

    state = _unit_tree.get()
    if state is not None and state["tree"] is not None:
        return state["tree"]
    if state is not None and state["live"]:
        tree = UnitTree(OrganizationUnit.objects.values_list("pk", "parent_id"))
    else:
        tree = cache_epochs.get_or_load(
            "units",
            lambda: UnitTree(OrganizationUnit.objects.values_list("pk", "parent_id")),
        )
    if state is not None and not state["live"]:
        state["tree"] = tree
    return tree


@contextmanager
def read_capability_snapshot(user, *, enabled=True):
    """Reuse grants during one read request; service writes always read live state."""
    current = _read_capability_snapshot.get()
    if enabled and user.is_authenticated and current is not None and current["user_id"] == user.pk:
        yield
        return
    token = _read_capability_snapshot.set(
        {"user_id": user.pk, "grants": None} if enabled and user.is_authenticated else None
    )
    try:
        yield
    finally:
        _read_capability_snapshot.reset(token)


def invalidate_capability_snapshot(instance):
    if instance._meta.label_lower == "core.organizationunit":
        from . import cache_epochs

        cache_epochs.invalidate("units")
    elif instance._meta.label_lower == "core.governancesettings":
        from . import cache_epochs

        cache_epochs.invalidate("settings")
    tree = _unit_tree.get()
    if tree is not None and instance._meta.label_lower == "core.organizationunit":
        # A changed unit may still roll back: read the tree live until the scope ends.
        tree.update(tree=None, live=True)
    snapshot = _read_capability_snapshot.get()
    if snapshot is not None and instance._meta.label_lower in {
        "core.organizationunit",  # Cached read decisions depend on the hierarchy too.
        "core.roleassignment",
        "core.accessrole",
        "core.capability",
        "core.accessrole_capabilities",
    }:
        snapshot["grants"] = None


def _load_snapshot_grants(snapshot, user, capabilities):
    if snapshot["grants"] is None:
        snapshot["decisions"] = {}
        rows = list(
            RoleAssignment.objects.filter(user=user, role__active=True)
            .values_list("role_id", "unit_id", "role__capabilities__code")
            .distinct()
        )
        grants = {}
        for role, unit, code in rows:
            if code and not (role == Role.ADMIN and not is_configuration_capability(code)):
                scope = str(unit) if unit is not None else ""
                grants.setdefault(code, set()).add(scope)
        snapshot["rows"] = rows
        snapshot["grants"] = grants
    return snapshot["grants"]


def read_snapshot_assignment_rows(user) -> list[tuple] | None:
    """Return cached (role_id, unit_id, capability_code) rows if a read capability snapshot is active."""
    snapshot = _active_snapshot(user)
    if snapshot is None:
        return None
    _load_snapshot_grants(snapshot, user, ())
    return snapshot.get("rows")


def _active_snapshot(user):
    snapshot = _read_capability_snapshot.get()
    if snapshot is None or snapshot["user_id"] != user.pk:
        return None
    if connection.needs_rollback:
        return None
    transaction_state = (connection.in_atomic_block, tuple(connection.savepoint_ids))
    if snapshot.get("transaction_state") != transaction_state:
        snapshot["grants"] = None
        snapshot["transaction_state"] = transaction_state
    return snapshot


def _snapshot_unit_ids(user, capabilities):
    snapshot = _active_snapshot(user)
    if snapshot is None:
        return None
    grants = _load_snapshot_grants(snapshot, user, capabilities)
    return {unit for code in capabilities for unit in grants.get(code, ()) if unit}


def _unit_key(unit_id) -> str:
    # Preserve the ORM's UUID normalization and invalid-scope errors.
    return str(RoleAssignment._meta.get_field("unit").target_field.get_prep_value(unit_id))


def _covers(held: set[str], unit_id: str | None, inherit: bool) -> bool:
    """Whether grants held at these scopes ("" is global) reach ``unit_id``.

    ``None`` asks for any unit and ``""`` for a global grant. With ``inherit``
    a grant at an ancestor reaches the unit too.
    """
    if not held:
        return False
    if unit_id is None or "" in held or unit_id in held:
        return True
    return inherit and unit_id != "" and not held.isdisjoint(unit_tree().ancestor_ids(unit_id))


def _snapshot_has_capability(user, capabilities, unit_id, inherit=False):
    snapshot = _active_snapshot(user)
    if snapshot is None:
        return None
    key = (tuple(capabilities), unit_id, inherit)
    if snapshot["grants"] is not None and key in snapshot.get("decisions", {}):
        return snapshot["decisions"][key]
    if unit_id not in (None, ""):
        unit_id = _unit_key(unit_id)
    grants = _load_snapshot_grants(snapshot, user, capabilities)
    result = _covers(set().union(*(grants.get(code, ()) for code in capabilities)), unit_id, inherit)
    snapshot["decisions"][key] = result
    return result


_LEGACY_GOVERNANCE_READ_CAPABILITIES = (
    CapabilityCode.GOVERNANCE_MANAGE,
    CapabilityCode.PLANNING_MANAGE,
    CapabilityCode.PLANNING_CONTRIBUTE,
    CapabilityCode.PLANNING_APPROVE,
    CapabilityCode.PLANNING_MONITOR,
    CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
    CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
    CapabilityCode.COMPLIANCE_VIEW,
    # Auditor reads governance records; editors and publishers reach their
    # publication sources through the publication workflow instead.
    CapabilityCode.AUDIT_VIEW,
)

# Keep the legacy codes in the public tuple while also accepting the explicit
# resource.read entries used by the action-level permission editor.
GOVERNANCE_READ_CAPABILITIES = tuple(
    dict.fromkeys(
        value
        for code in _LEGACY_GOVERNANCE_READ_CAPABILITIES
        for value in (
            code,
            f"{code.rsplit('.', 1)[0]}.read" if code.rsplit(".", 1)[-1] != "read" else code,
        )
    )
)

MANAGEMENT_UNIT_SCOPE_ATTR = "_management_unit_scope_id"

# A few form and service helpers deal with related objects without passing a
# capability explicitly.  Resolve those model-level reads to the resource
# permission instead of falling back to every business assignment.  Unknown
# models deliberately have no implicit scope: a new query must add its
# permission mapping before it can expose records.
DEFAULT_SCOPE_CAPABILITIES = {
    **{
        f"governance.{name}": (CapabilityCode.ARCHITECTURE_MANAGE, CapabilityCode.ARCHITECTURE_REVIEW)
        for name in (
            "architectureelement",
            "architecturerelation",
            "architecturesnapshot",
            "architecturescenario",
            "architecturetransition",
        )
    },
    "governance.changepolicy": (CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    "governance.governancebody": (CapabilityCode.GOVERNANCE_MANAGE,),
    "governance.governancedecision": (CapabilityCode.GOVERNANCE_MANAGE,),
    "governance.governancerisk": (CapabilityCode.GOVERNANCE_MANAGE,),
    "governance.product": (CapabilityCode.PRODUCTS_MANAGE,),
    "governance.application": (CapabilityCode.APPLICATIONS_MANAGE,),
    "governance.configurationitem": (CapabilityCode.CONFIGURATION_ITEMS_MANAGE,),
    "governance.service": (CapabilityCode.SERVICES_MANAGE,),
    "governance.itprocess": (CapabilityCode.PROCESSES_MANAGE,),
    "governance.performanceindicator": (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW),
    "governance.contract": (CapabilityCode.CONTRACTS_MANAGE, CapabilityCode.CONTRACTS_INSPECT),
    "governance.continuityplan": (CapabilityCode.CONTINUITY_MANAGE, CapabilityCode.CONTINUITY_REVIEW),
    "governance.changeassessment": (CapabilityCode.CHANGES_MANAGE, CapabilityCode.CHANGES_REVIEW),
    "governance.supplier": (CapabilityCode.SUPPLIERS_MANAGE,),
    "governance.budgetappropriation": (CapabilityCode.BUDGET_MANAGE,),
    "governance.budgetmovement": (CapabilityCode.BUDGET_MANAGE,),
    "governance.financialforecast": (CapabilityCode.BUDGET_MANAGE,),
    "governance.supplierevaluation": (
        CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
        CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,
    ),
    "governance.institutionalobjective": (
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
    ),
    "compliance.programcontrol": (CapabilityCode.COMPLIANCE_VIEW, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
    "work.program": (CapabilityCode.PROGRAMS_MANAGE,),
    "work.managementportfolio": (CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,),
    "work.project": (CapabilityCode.PROJECTS_MANAGE,),
    "work.task": (CapabilityCode.TASKS_MANAGE,),
}

# Direction content without a unit is common to every user who reads its
# module at any unit. Every other unit-less record needs a global grant.
DIRECTION_MODELS = frozenset(
    {
        "governance.guidingdocument",
        "governance.guidingdocumentrevision",
        "governance.institutionalobjective",
        "governance.governancebody",
        "governance.ictstrategicobjective",
        "governance.performanceindicator",
        "governance.indicatormeasurement",
        "governance.itemversion",
    }
)


def direction_read_scope(label: str, unit_id) -> str | None:
    """The ``unit_id`` for a read check of one record; unit-less direction content reads at any unit."""
    if unit_id:
        return str(unit_id)
    return None if label in DIRECTION_MODELS else ""


def active_unit_scope_id(user: AbstractBaseUser) -> str:
    """Return the unit selected for the current management request, if any."""
    return str(getattr(user, MANAGEMENT_UNIT_SCOPE_ATTR, "") or "")


def apply_active_unit_scope(
    queryset: QuerySet,
    user: AbstractBaseUser,
    field: str = "unit_id",
) -> QuerySet:
    from .unit_scope import active_unit_scope, apply_analysis_scope

    return apply_analysis_scope(queryset, active_unit_scope(user), field)


def _effective_capabilities(user: AbstractBaseUser, capabilities: Iterable[str]) -> list[str]:
    """Normalize capability aliases used by scope helpers to catalog rows.

    The persisted catalog now contains one row per resource/action.  A few
    older callers still pass a ``CapabilityCode`` value as the scope key; in
    that case the read action (and the legacy row when it still exists) must
    be considered so those callers cannot accidentally lose the unit scope
    granted by a migrated role.
    """
    requested = [str(capability) for capability in capabilities]
    explicit_resources = {
        value.rsplit(".", 1)[0] for value in requested if value not in CapabilityCode.values
    }
    values: list[str] = []
    for value in requested:
        if value in CAPABILITY_CODE_FALLBACKS:
            resource = value.rsplit(".", 1)[0]
            # A granular candidate paired with its legacy row represents an
            # exact action check. Keep the legacy row exact for databases in
            # the middle of the migration instead of widening it to read.
            if resource in explicit_resources:
                values.append(value)
            else:
                values.extend(action_capability_candidates(value, "read"))
        else:
            values.append(value)
    return list(dict.fromkeys(values))


def is_configuration_capability(capability: str) -> bool:
    return capability in CONFIGURATION_CAPABILITIES or str(capability).startswith("settings.")


def _capability_filter(capabilities: Iterable[str]) -> Q:
    """Match capabilities while preventing Role.ADMIN from granting non-configuration access."""
    config = [code for code in capabilities if is_configuration_capability(code)]
    business = [code for code in capabilities if not is_configuration_capability(code)]
    condition = Q()
    if config:
        condition |= Q(role__capabilities__code__in=config)
    if business:
        condition |= Q(role__capabilities__code__in=business) & ~Q(role_id=Role.ADMIN)
    return condition if (config or business) else Q(pk__in=[])


def _assignments_in_scope(user, *, unit_id, ancestors_only=False):
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if ancestors_only:
        return assignments.filter(unit_id__in=unit_tree().ancestor_ids(_unit_key(unit_id)))
    if unit_id is None:
        return assignments
    if unit_id == "":
        return assignments.filter(unit__isnull=True)
    return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id))


def has_role(user: AbstractBaseUser, *roles: str, unit_id: str | None = None) -> bool:
    if not user.is_authenticated:
        return False
    if Role.ADMIN in roles:
        # ADMIN is deliberately a configuration-only role. It must never be
        # used as an implicit business-data role.
        roles = tuple(role for role in roles if role != Role.ADMIN)
        if not roles:
            return False
    return _assignments_in_scope(user, unit_id=unit_id).filter(role_id__in=roles).exists()


def has_any_capability(
    user: AbstractBaseUser, *capabilities: str, unit_id: str | None = None, inherit: bool = False
) -> bool:
    """Whether any of the capabilities is held at ``unit_id``, globally or, with ``inherit``, above it."""
    if not user.is_authenticated:
        return False
    # Candidates passed by ``has_action_capability`` already include the
    # exact granular action plus an optional legacy database row. Normalizing
    # the legacy candidate to ``read`` here would make read imply every other
    # action on the same resource.
    effective = list(dict.fromkeys(str(capability) for capability in capabilities))
    if not effective:
        return False
    if user.is_superuser:
        # The contingency account receives configuration access from its
        # superuser status, but business data still requires an explicitly
        # assigned active role and its normal unit scope.
        if any(is_configuration_capability(capability) for capability in capabilities):
            return True
    cached = _snapshot_has_capability(user, effective, unit_id, inherit)
    if cached is not None:
        return cached

    def granted(assignments):
        # A user holding the built-in Administrator role still cannot obtain data
        # access through that role, even if an old database row contains legacy
        # business capabilities.
        return assignments.filter(_capability_filter(effective)).exists()

    if granted(_assignments_in_scope(user, unit_id=unit_id)):
        return True
    # Ancestors are read only when the unit's own check fails.
    return (
        inherit
        and unit_id not in (None, "")
        and granted(_assignments_in_scope(user, unit_id=unit_id, ancestors_only=True))
    )


def has_capability(user: AbstractBaseUser, capability: str, *, unit_id: str | None = None) -> bool:
    return has_action_capability(user, capability, "read", unit_id=unit_id)


@lru_cache(maxsize=1024)
def action_capability_candidates(capability: str, action: str) -> tuple[str, ...]:
    """Return explicit action codes while retaining legacy capability codes."""
    value = str(capability)
    resource, legacy_action = value.rsplit(".", 1)
    # Rows from the original catalog are retained as a compatibility bridge.
    # A caller using one of those rows may still authorize an operation that
    # the old capability represented, while a newly-created granular row must
    # never be treated as a different operation merely because it shares a
    # resource prefix.
    candidates = [f"{resource}.{action}"]
    if value in CAPABILITY_CODE_FALLBACKS:
        allowed_actions = LEGACY_ACTIONS.get(legacy_action, ("read",))
        if action in allowed_actions:
            candidates.append(value)
    elif action == legacy_action:
        candidates = [value]
    return tuple(dict.fromkeys(candidates))


def has_action_capability(
    user: AbstractBaseUser,
    capability: str,
    action: str,
    *,
    unit_id: str | None = None,
) -> bool:
    """Check one explicit action and require read for data-changing actions.

    Read reaches the descendants of the unit holding it; every other action
    needs a grant at the unit itself or a global one.
    """
    candidates = action_capability_candidates(capability, action)
    if action == "read":
        return has_any_capability(user, *candidates, unit_id=unit_id, inherit=True)
    read_candidates = action_capability_candidates(capability, "read")
    if not has_any_capability(user, *read_candidates, unit_id=unit_id, inherit=True):
        return False
    return has_any_capability(user, *candidates, unit_id=unit_id)


class CapabilityGrants:
    """One query of a user's grants, answering ``has_action_capability`` as SQL filters.

    ``scope_q`` matches exactly the rows whose unit ``has_action_capability``
    would accept (null units need a global grant), so list filters and
    per-object checks cannot drift apart.
    """

    ALL = Q(pk__isnull=False)
    NONE = Q(pk__in=[])

    def __init__(self, user: AbstractBaseUser, rows=None):
        """``rows`` reuses already-loaded (role_id, unit_id, capability code) assignment rows."""
        self.superuser = bool(user.is_authenticated and user.is_superuser)
        self.all, self.business = {}, {}
        if not user.is_authenticated:
            return
        if rows is None:
            snapshot_rows = read_snapshot_assignment_rows(user)
            if snapshot_rows is not None:
                rows = snapshot_rows
            else:
                rows = RoleAssignment.objects.filter(user=user, role__active=True).values_list(
                    "role_id", "unit_id", "role__capabilities__code"
                )
        for role, unit, code in rows:
            if code:
                scope = str(unit) if unit is not None else ""
                if not (role == Role.ADMIN and not is_configuration_capability(code)):
                    self.all.setdefault(code, set()).add(scope)
                if role != Role.ADMIN:
                    self.business.setdefault(code, set()).add(scope)

    def _scopes(self, capability: str, action: str) -> set[str]:
        candidates = action_capability_candidates(capability, action)
        if self.superuser and any(is_configuration_capability(code) for code in candidates):
            return {""}
        return set().union(*(self.all.get(code, ()) for code in candidates))

    def allows(self, capability: str, action: str, global_only: bool = False) -> bool:
        """``has_action_capability`` at some unit, or with ``global_only`` globally, without queries."""
        needed = [self._scopes(capability, "read")]
        if action != "read":
            needed.append(self._scopes(capability, action))
        return all("" in scopes if global_only else bool(scopes) for scopes in needed)

    def units(self, capability: str, action: str) -> set[str] | None:
        """Unit ids where the action is allowed; None means every unit (a global grant).

        Read reaches the descendants of each unit holding it; other actions stay exact.
        """
        read = self._scopes(capability, "read")
        if read and "" not in read:
            read = unit_tree().descendant_ids(read)
        allowed = read if action == "read" else self._scopes(capability, action)
        if "" in allowed and "" in read:
            return None
        if "" in read:
            return allowed
        if "" in allowed:
            return read
        return allowed & read

    def scope_q(self, capability: str, action: str, field: str = "unit_id") -> Q:
        units = self.units(capability, action)
        if units is None:
            return self.ALL
        return Q(**{f"{field}__in": sorted(units)}) if units else self.NONE


def missing_read_capabilities(capabilities: Iterable[str]) -> set[str]:
    values = {str(value) for value in capabilities}
    missing = set()
    for value in values:
        resource, action = value.rsplit(".", 1)
        if action in {
            "create",
            "update",
            "delete",
            "execute",
            "approve",
            "publish",
            "import",
            "export",
            "assign",
            "reassign",
            "review",
        }:
            read_code = f"{resource}.read"
            if read_code not in values:
                missing.add(read_code)
    return missing


def missing_read_message(missing: Iterable[str]) -> str:
    """Refuse write grants without their read, naming each permission as the role form lists it."""
    from django.utils.translation import gettext

    from core.access_control import granular_capability_definitions

    names = granular_capability_definitions()
    return gettext("Writing permissions require explicit reading: {value0}.").format(
        value0=", ".join(sorted(names.get(code, ("", code))[1] for code in missing))
    )


# Only retired action names can retain legacy grants. Codes such as .review
# also exist in the granular catalog and must authorize only their own action.
CAPABILITY_CODE_FALLBACKS = frozenset(
    code for code in CapabilityCode.values if code.rsplit(".", 1)[-1] not in (*CRUD_ACTIONS, *EXTRA_ACTIONS)
)


def is_access_administrator(user: AbstractBaseUser) -> bool:
    return bool(
        user.is_authenticated
        and (user.is_superuser or _assignments_in_scope(user, unit_id="").filter(role_id=Role.ADMIN).exists())
    )


def globally_scoped(
    user: AbstractBaseUser,
    roles: Iterable[str] | None = None,
    *,
    capability: str | None = None,
) -> bool:
    if not user.is_authenticated:
        return False
    if roles is None and capability is None:
        return False
    assignments = RoleAssignment.objects.filter(user=user, unit=None, role__active=True)
    if capability is not None:
        capability_values = set(action_capability_candidates(capability, "read"))
        cached = _snapshot_has_capability(user, sorted(capability_values), "")
        if cached is not None:
            return cached
        assignments = assignments.filter(_capability_filter(capability_values))
    elif roles is not None:
        role_values = list(roles)
        if role_values and all(role in CapabilityCode.values or "." in str(role) for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return False
            cached = _snapshot_has_capability(user, effective_roles, "")
            if cached is not None:
                return cached
            assignments = assignments.filter(_capability_filter(effective_roles))
        else:
            # Some legacy form helpers prepend the built-in ADMIN role to a
            # set of business role ids.  ADMIN is configuration-only and can
            # never make a business queryset globally visible.
            assignments = assignments.filter(role_id__in=role_values).exclude(role_id=Role.ADMIN)
    return assignments.exists()


def _is_read_scope(roles: list[str] | None, capability: str | None) -> bool:
    """Whether a scope request asks for read, which reaches descendant units.

    Action candidate tuples, role ids and the unmapped fallback stay on the
    assigned units, so pickers of write targets never widen.
    """
    if capability is not None:
        return True
    if not roles or not all(role in CapabilityCode.values or "." in str(role) for role in roles):
        return False
    return any(value.endswith(".read") for value in _effective_capabilities(None, roles))


def permitted_unit_ids(
    user: AbstractBaseUser,
    roles: Iterable[str] | None = None,
    *,
    capability: str | None = None,
) -> set[str]:
    """Units the request reaches; empty for a global grant (check ``globally_scoped``) or for none."""
    role_values = list(roles) if roles is not None else None
    unit_ids = _assigned_unit_ids(user, role_values, capability=capability)
    if unit_ids and _is_read_scope(role_values, capability):
        return unit_tree().descendant_ids(unit_ids)
    return unit_ids


def _assigned_unit_ids(user, role_values, *, capability) -> set[str]:
    if not user.is_authenticated:
        return set()
    if globally_scoped(user, role_values, capability=capability):
        return set()
    queryset = RoleAssignment.objects.filter(user=user, unit__isnull=False, role__active=True)
    if capability is not None:
        capability_values = set(action_capability_candidates(capability, "read"))
        cached = _snapshot_unit_ids(user, capability_values)
        if cached is not None:
            return cached
        queryset = queryset.filter(_capability_filter(capability_values))
    elif role_values is not None:
        if role_values and all(role in CapabilityCode.values or "." in str(role) for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return set()
            cached = _snapshot_unit_ids(user, effective_roles)
            if cached is not None:
                return cached
            queryset = queryset.filter(_capability_filter(effective_roles))
        else:
            queryset = queryset.filter(role_id__in=role_values).exclude(role_id=Role.ADMIN)
    else:
        # A caller that has not supplied a resource mapping must never obtain
        # scope from a configuration-only role.
        queryset = queryset.exclude(role_id=Role.ADMIN).exclude(role__capabilities__category="SETTINGS")
    return {str(value) for value in queryset.values_list("unit_id", flat=True)}


def authorized_queryset(
    queryset: QuerySet,
    user: AbstractBaseUser,
    field: str = "unit_id",
    roles: Iterable[str] | None = None,
    capability: str | None = None,
) -> QuerySet:
    if roles is None and capability is None:
        roles = DEFAULT_SCOPE_CAPABILITIES.get(queryset.model._meta.label_lower, ())
        if not roles:
            return queryset.none()
    role_values = list(roles) if roles is not None else None
    if globally_scoped(user, role_values, capability=capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, role_values, capability=capability)
        condition = Q(**{f"{field}__in": unit_ids})
        if (
            unit_ids
            and queryset.model._meta.label_lower in DIRECTION_MODELS
            and _is_read_scope(role_values, capability)
        ):
            condition |= Q(**{f"{field}__isnull": True})
        authorized = queryset.filter(condition)
    widen = (roles is None and capability is None) or _is_read_scope(role_values, capability)
    return _with_visibility(queryset, authorized, user, field, widen=widen)


def _with_visibility(queryset, authorized, user, field, *, widen):
    """Records with a visibility (core.visibility) keep it: a restricted one is read by its audience only; a
    read query also reaches the restricted records shown to the user outside their units."""
    capability = getattr(queryset.model, "visibility_capability", None)
    if capability is None or field != "unit_id":
        return authorized
    from .holders import held_by_q
    from .visibility import Visibility, visible_q

    visible = visible_q(
        queryset.model, user, read=capability, manage=capability, assignees=held_by_q(user, "owner")
    )
    restricted = ~Q(visibility=Visibility.UNIT)
    if widen:
        return queryset.filter(
            Q(pk__in=authorized.filter(visibility=Visibility.UNIT).values("pk")) | (restricted & visible)
        )
    return authorized.filter(~restricted | visible)


def scope_queryset(queryset, user, field="unit_id", roles=None, capability=None):
    """Collection convenience: authorize first, then apply the request's analysis filter.

    Object/form/service callers use authorized_queryset. Request policy enables
    analysis only on collections, never on object reads or changing actions.
    """
    return apply_active_unit_scope(authorized_queryset(queryset, user, field, roles, capability), user, field)
