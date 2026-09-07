from __future__ import annotations

from collections.abc import Iterable

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Q, QuerySet

from .models import AUDITOR_INCOMPATIBLE_CAPABILITIES, CapabilityCode, Role, RoleAssignment

GOVERNANCE_READ_CAPABILITIES = (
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

MANAGEMENT_UNIT_SCOPE_ATTR = "_management_unit_scope_id"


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


def is_independent_auditor(user: AbstractBaseUser) -> bool:
    return bool(
        user.is_authenticated
        and not user.is_superuser
        and RoleAssignment.objects.filter(user=user, role_id=Role.AUDITOR, role__active=True).exists()
    )


def _effective_capabilities(user: AbstractBaseUser, capabilities: Iterable[str]) -> list[str]:
    values = list(capabilities)
    if is_independent_auditor(user):
        return [value for value in values if value not in AUDITOR_INCOMPATIBLE_CAPABILITIES]
    return values


def has_role(user: AbstractBaseUser, *roles: str, unit_id: str | None = None) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if roles and all(role in CapabilityCode.values for role in roles):
        effective_roles = _effective_capabilities(user, roles)
        if not effective_roles:
            return False
        assignments = RoleAssignment.objects.filter(
            user=user,
            role__active=True,
            role__capabilities__code__in=effective_roles,
        )
        if unit_id is None:
            return assignments.exists()
        if unit_id == "":
            return assignments.filter(unit__isnull=True).exists()
        return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id)).exists()
    assignments = RoleAssignment.objects.filter(user=user, role_id__in=roles, role__active=True)
    if unit_id is None:
        return assignments.exists()
    if unit_id == "":
        return assignments.filter(unit__isnull=True).exists()
    return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id)).exists()


def has_capability(
    user: AbstractBaseUser,
    capability: str,
    *,
    unit_id: str | None = None,
) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if is_independent_auditor(user) and capability in AUDITOR_INCOMPATIBLE_CAPABILITIES:
        return False
    assignments = RoleAssignment.objects.filter(
        user=user,
        role__active=True,
        role__capabilities__code=capability,
    )
    if unit_id is None:
        return assignments.exists()
    if unit_id == "":
        return assignments.filter(unit__isnull=True).exists()
    return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id)).exists()


def capabilities_for_user(user: AbstractBaseUser, *, global_only: bool = False) -> set[str]:
    if not user.is_authenticated:
        return set()
    if user.is_superuser:
        return set(CapabilityCode.values)
    assignments = RoleAssignment.objects.filter(user=user, role__active=True)
    if global_only:
        assignments = assignments.filter(unit=None)
    capabilities = set(assignments.values_list("role__capabilities__code", flat=True))
    if is_independent_auditor(user):
        capabilities.difference_update(AUDITOR_INCOMPATIBLE_CAPABILITIES)
    return capabilities


def is_access_administrator(user: AbstractBaseUser) -> bool:
    return bool(user.is_superuser or has_role(user, Role.ADMIN, unit_id=""))


def globally_scoped(
    user: AbstractBaseUser,
    roles: Iterable[str] | None = None,
    *,
    capability: str | None = None,
) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    assignments = RoleAssignment.objects.filter(user=user, unit=None, role__active=True)
    if capability is not None:
        if is_independent_auditor(user) and capability in AUDITOR_INCOMPATIBLE_CAPABILITIES:
            return False
        assignments = assignments.filter(role__capabilities__code=capability)
    elif roles is not None:
        role_values = list(roles)
        if role_values and all(role in CapabilityCode.values for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return False
            assignments = assignments.filter(role__capabilities__code__in=effective_roles)
        else:
            assignments = assignments.filter(role_id__in=role_values)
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
        if is_independent_auditor(user) and capability in AUDITOR_INCOMPATIBLE_CAPABILITIES:
            return set()
        queryset = queryset.filter(role__capabilities__code=capability)
    elif role_values is not None:
        if role_values and all(role in CapabilityCode.values for role in role_values):
            effective_roles = _effective_capabilities(user, role_values)
            if not effective_roles:
                return set()
            queryset = queryset.filter(role__capabilities__code__in=effective_roles)
        else:
            queryset = queryset.filter(role_id__in=role_values)
    return {str(value) for value in queryset.values_list("unit_id", flat=True)}


def scope_queryset(
    queryset: QuerySet,
    user: AbstractBaseUser,
    field: str = "unit_id",
    roles: Iterable[str] | None = None,
    capability: str | None = None,
) -> QuerySet:
    role_values = list(roles) if roles is not None else None
    if globally_scoped(user, role_values, capability=capability):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, role_values, capability=capability)
        authorized = queryset.filter(**{f"{field}__in": unit_ids})
    return apply_active_unit_scope(authorized, user, field)
