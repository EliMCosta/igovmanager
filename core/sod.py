from __future__ import annotations

from collections.abc import Iterable

from django.db import connection
from django.utils.translation import gettext

from .models import AccessRole, RoleAssignment, SegregationRule


def canonical_pair(role_a: str, role_b: str) -> tuple[str, str]:
    if role_a == role_b:
        raise ValueError(gettext("A role cannot be incompatible with itself."))
    return tuple(sorted((str(role_a), str(role_b))))


def lock_access_changes() -> None:
    """Serialize access configuration changes on PostgreSQL."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_049])


def users_with_conflict(role_a: str, role_b: str, *, include_inactive: bool = False) -> list[str]:
    """Return active users that already hold both sides of a rule."""
    left = RoleAssignment.objects.filter(role_id=role_a)
    right = RoleAssignment.objects.filter(role_id=role_b)
    if not include_inactive:
        left = left.filter(role__active=True)
        right = right.filter(role__active=True)
    user_ids = left.filter(user_id__in=right.values("user_id")).values_list("user_id", flat=True)
    return list(
        RoleAssignment.objects.filter(user_id__in=user_ids)
        .values_list("user__username", flat=True)
        .distinct()
        .order_by("user__username")[:100]
    )


def users_with_activation_conflict(role_id: str) -> list[str]:
    """Return users that would conflict when ``role_id`` becomes active.

    The role being reactivated is still stored as inactive while ``clean``
    runs, so its assignments must be considered explicitly.  The opposite
    side is limited to active roles; an inactive role does not grant access and
    therefore cannot create an effective conflict until it is reactivated.
    """
    rules = SegregationRule.objects.filter(active=True).filter(
        role_a_id=role_id
    ) | SegregationRule.objects.filter(active=True, role_b_id=role_id)
    user_ids = set()
    for rule in rules:
        other_id = rule.role_b_id if rule.role_a_id == role_id else rule.role_a_id
        candidate_users = RoleAssignment.objects.filter(role_id=role_id).values("user_id")
        user_ids.update(
            RoleAssignment.objects.filter(
                role_id=other_id,
                role__active=True,
                user_id__in=candidate_users,
            ).values_list("user_id", flat=True)
        )
    if not user_ids:
        return []
    return list(
        RoleAssignment.objects.filter(user_id__in=user_ids)
        .values_list("user__username", flat=True)
        .distinct()
        .order_by("user__username")[:100]
    )


def conflicting_pairs(role_ids: Iterable[str], *, active_only: bool = True) -> list[SegregationRule]:
    values = {str(value) for value in role_ids}
    if len(values) < 2:
        return []
    rules = SegregationRule.objects.filter(role_a_id__in=values, role_b_id__in=values)
    if active_only:
        rules = rules.filter(active=True)
    return list(rules.select_related("role_a", "role_b"))


def assignment_conflicts(user_id: int, *, include_role: str | None = None) -> list[SegregationRule]:
    role_ids = set(
        RoleAssignment.objects.filter(user_id=user_id, role__active=True).values_list("role_id", flat=True)
    )
    if include_role:
        role_ids.add(str(include_role))
    return conflicting_pairs(role_ids)


def validate_assignment_roles(user_id: int, role_ids: Iterable[str]) -> None:
    pairs = conflicting_pairs(role_ids)
    if not pairs:
        return
    labels = ", ".join(
        gettext("{value0} × {value1}").format(value0=f"{pair.role_a.name}", value1=f"{pair.role_b.name}")
        for pair in pairs
    )
    raise ValueError(
        gettext("The assignment violates the Separation of duties matrix: {value0}.").format(
            value0=f"{labels}"
        )
    )


def role_has_configuration_only(role: AccessRole) -> bool:
    capabilities = set(role.capabilities.values_list("code", flat=True))
    return bool(capabilities) and all(capability.startswith("settings.") for capability in capabilities)
