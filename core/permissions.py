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
    Role,
    RoleAssignment,
)

_read_capability_snapshot = ContextVar("read_capability_snapshot", default=None)


@contextmanager
def read_capability_snapshot(user, *, enabled=True):
    """Reuse grants during one read request; service writes always read live state."""
    token = _read_capability_snapshot.set(
        {"user_id": user.pk, "grants": None} if enabled and user.is_authenticated else None
    )
    try:
        yield
    finally:
        _read_capability_snapshot.reset(token)


def invalidate_capability_snapshot(instance):
    snapshot = _read_capability_snapshot.get()
    if snapshot is not None and instance._meta.label_lower in {
        "core.roleassignment",
        "core.accessrole",
        "core.capability",
        "core.accessrole_capabilities",
    }:
        snapshot["grants"] = None


def _load_snapshot_grants(snapshot, user, capabilities):
    if snapshot["grants"] is None:
        snapshot["decisions"] = {}
        all_grants, business_grants = {}, {}
        for role, unit, code in RoleAssignment.objects.filter(user=user, role__active=True).values_list(
            "role_id", "unit_id", "role__capabilities__code"
        ):
            if code:
                scope = str(unit) if unit is not None else ""
                all_grants.setdefault(code, set()).add(scope)
                if role != Role.ADMIN:
                    business_grants.setdefault(code, set()).add(scope)
        snapshot["grants"] = (all_grants, business_grants)
    return snapshot["grants"][any(not is_configuration_capability(code) for code in capabilities)]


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


def _snapshot_has_capability(user, capabilities, unit_id):
    snapshot = _active_snapshot(user)
    if snapshot is None:
        return None
    key = (tuple(capabilities), unit_id)
    if snapshot["grants"] is not None and key in snapshot.get("decisions", {}):
        return snapshot["decisions"][key]
    if unit_id not in (None, ""):
        # Preserve the ORM's UUID normalization and invalid-scope errors.
        unit_id = str(RoleAssignment._meta.get_field("unit").target_field.get_prep_value(unit_id))
    grants = _load_snapshot_grants(snapshot, user, capabilities)
    result = any(
        code in grants and (unit_id is None or "" in grants[code] or str(unit_id) in grants[code])
        for code in capabilities
    )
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
    CapabilityCode.AUDIT_VIEW,
    CapabilityCode.PAGES_MANAGE,
    CapabilityCode.PUBLICATIONS_PREPARE,
    CapabilityCode.PUBLICATIONS_REVIEW,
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


def active_unit_scope_id(user: AbstractBaseUser) -> str:
    """Return the unit selected for the current management request, if any."""
    return str(getattr(user, MANAGEMENT_UNIT_SCOPE_ATTR, "") or "")


def apply_active_unit_scope(
    queryset: QuerySet,
    user: AbstractBaseUser,
    field: str = "unit_id",
) -> QuerySet:
    from .unit_scope import active_unit_scope

    scope = active_unit_scope(user)
    if scope is None:
        return queryset
    return queryset.filter(scope.query(field))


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


def _assignments_in_scope(user, *, unit_id):
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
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


def has_any_capability(user: AbstractBaseUser, *capabilities: str, unit_id: str | None = None) -> bool:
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
    cached = _snapshot_has_capability(user, effective, unit_id)
    if cached is not None:
        return cached
    queryset = _assignments_in_scope(user, unit_id=unit_id).filter(role__capabilities__code__in=effective)
    # A user holding the built-in Administrator role still cannot obtain data
    # access through that role, even if an old database row contains legacy
    # business capabilities.
    if any(not is_configuration_capability(capability) for capability in effective):
        queryset = queryset.exclude(role_id=Role.ADMIN)
    return queryset.exists()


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
    """Check one explicit action and require read for data-changing actions."""
    candidates = action_capability_candidates(capability, action)
    if action != "read":
        read_candidates = action_capability_candidates(capability, "read")
        if not has_any_capability(user, *read_candidates, unit_id=unit_id):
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

    def __init__(self, user: AbstractBaseUser):
        self.superuser = bool(user.is_authenticated and user.is_superuser)
        self.all, self.business = {}, {}
        if not user.is_authenticated:
            return
        for role, unit, code in RoleAssignment.objects.filter(user=user, role__active=True).values_list(
            "role_id", "unit_id", "role__capabilities__code"
        ):
            if code:
                scope = str(unit) if unit is not None else ""
                self.all.setdefault(code, set()).add(scope)
                if role != Role.ADMIN:
                    self.business.setdefault(code, set()).add(scope)

    def _scopes(self, capability: str, action: str) -> set[str]:
        candidates = action_capability_candidates(capability, action)
        if self.superuser and any(is_configuration_capability(code) for code in candidates):
            return {""}
        grants = self.business if any(not is_configuration_capability(c) for c in candidates) else self.all
        return set().union(*(grants.get(code, ()) for code in candidates))

    def units(self, capability: str, action: str) -> set[str] | None:
        """Unit ids where the action is allowed; None means every unit (a global grant)."""
        allowed = self._scopes(capability, action)
        read = allowed if action == "read" else self._scopes(capability, "read")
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
        if any(not is_configuration_capability(value) for value in capability_values):
            assignments = assignments.exclude(role_id=Role.ADMIN)
        assignments = assignments.filter(role__capabilities__code__in=capability_values)
    elif roles is not None:
        role_values = list(roles)
        if role_values and all(role in CapabilityCode.values or "." in str(role) for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return False
            cached = _snapshot_has_capability(user, effective_roles, "")
            if cached is not None:
                return cached
            assignments = assignments.filter(role__capabilities__code__in=effective_roles)
            if any(not is_configuration_capability(value) for value in effective_roles):
                assignments = assignments.exclude(role_id=Role.ADMIN)
        else:
            # Some legacy form helpers prepend the built-in ADMIN role to a
            # set of business role ids.  ADMIN is configuration-only and can
            # never make a business queryset globally visible.
            assignments = assignments.filter(role_id__in=role_values).exclude(role_id=Role.ADMIN)
    return assignments.exists()


def permitted_unit_ids(
    user: AbstractBaseUser,
    roles: Iterable[str] | None = None,
    *,
    capability: str | None = None,
) -> set[str]:
    role_values = list(roles) if roles is not None else None
    if globally_scoped(user, role_values, capability=capability):
        return set()
    queryset = RoleAssignment.objects.filter(user=user, unit__isnull=False, role__active=True)
    if capability is not None:
        capability_values = set(action_capability_candidates(capability, "read"))
        if any(not is_configuration_capability(value) for value in capability_values):
            queryset = queryset.exclude(role_id=Role.ADMIN)
        cached = _snapshot_unit_ids(user, capability_values)
        if cached is not None:
            return cached
        queryset = queryset.filter(role__capabilities__code__in=capability_values)
    elif role_values is not None:
        if role_values and all(role in CapabilityCode.values or "." in str(role) for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return set()
            queryset = queryset.filter(role__capabilities__code__in=effective_roles)
        else:
            queryset = queryset.filter(role_id__in=role_values).exclude(role_id=Role.ADMIN)
    else:
        # A caller that has not supplied a resource mapping must never obtain
        # scope from a configuration-only role.
        queryset = queryset.exclude(role_id=Role.ADMIN).exclude(role__capabilities__category="SETTINGS")
    return {str(value) for value in queryset.values_list("unit_id", flat=True)}


def scope_queryset(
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
        authorized = queryset.filter(**{f"{field}__in": unit_ids})
    return apply_active_unit_scope(authorized, user, field)
