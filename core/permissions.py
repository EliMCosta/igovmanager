from __future__ import annotations

from collections.abc import Iterable

from django.contrib.auth.models import AbstractBaseUser
from django.db.models import Q, QuerySet

from .models import RoleAssignment


def has_role(user: AbstractBaseUser, *roles: str, unit_id: str | None = None) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    assignments = RoleAssignment.objects.filter(user=user, role__in=roles)
    if unit_id is None:
        return assignments.exists()
    if unit_id == "":
        return assignments.filter(unit__isnull=True).exists()
    return assignments.filter(Q(unit__isnull=True) | Q(unit_id=unit_id)).exists()


def globally_scoped(user: AbstractBaseUser, roles: Iterable[str] | None = None) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    assignments = RoleAssignment.objects.filter(user=user, unit=None)
    if roles is not None:
        assignments = assignments.filter(role__in=list(roles))
    return assignments.exists()


def permitted_unit_ids(user: AbstractBaseUser, roles: Iterable[str] | None = None) -> set[str]:
    role_values = list(roles) if roles is not None else None
    if globally_scoped(user, role_values):
        return set()
    queryset = RoleAssignment.objects.filter(user=user, unit__isnull=False)
    if role_values is not None:
        queryset = queryset.filter(role__in=role_values)
    return {str(value) for value in queryset.values_list("unit_id", flat=True)}


def scope_queryset(
    queryset: QuerySet,
    user: AbstractBaseUser,
    field: str = "unit_id",
    roles: Iterable[str] | None = None,
) -> QuerySet:
    role_values = list(roles) if roles is not None else None
    if globally_scoped(user, role_values):
        return queryset
    unit_ids = permitted_unit_ids(user, role_values)
    return queryset.filter(**{f"{field}__in": unit_ids})
