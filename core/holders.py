"""Assignments held by a position or by an access role in a unit (``core.Holder``).

An assignment field ``F`` (a user FK) gets a sibling ``F_holder``. ``F`` keeps the person who answers for it:
a position's current occupant (or the next one up when vacant), or None for a role, where everyone holding
the role in the unit answers. So checks like ``obj.F_id == user.pk`` keep working for positions; roles go
through ``holds``/``holder_users``/``held_by_q``.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.dispatch import Signal

from .models import Holder, Position, PositionLeadership, RoleAssignment

# Sent with ``user_ids`` when position-held assignments change hands: whoever derives work from them resyncs.
assignments_moved = Signal()

# (model, field, open records, keep last): positions resync ``field`` on open records only; closed ones keep
# who acted. With keep last, a line gone wholly vacant leaves the last answerer rather than no one.
_FIELDS: list[tuple[type[models.Model], str, Q, bool]] = []


def holder_field(verbose_name, related_name="+"):
    return models.ForeignKey(
        "core.Holder",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name=related_name,
        verbose_name=verbose_name,
    )


def register(model, field: str, open_q: Q | None = None, *, keep_last: bool = False) -> None:
    """``keep_last`` for a field something always acts as (a process owner runs its steps)."""
    _FIELDS.append((model, field, open_q or Q(), keep_last))


def registered_fields():
    return list(_FIELDS)


def _seat(unit_id, leadership):
    return (
        Position.objects.filter(
            unit_id=unit_id,
            leadership=leadership,
            active=True,
            temporarily_absent=False,
            occupant__is_active=True,
        )
        .values_list("occupant_id", flat=True)
        .first()
    )


def resolve_position(position: Position):
    """The id of who answers for ``position``: its occupant; vacant, the deputy (for a head), the unit's
    head then deputy, then the heads of the units above; None when every seat up the line is vacant."""
    if (
        position.active
        and not position.temporarily_absent
        and position.occupant_id
        and position.occupant.is_active
    ):
        return position.occupant_id
    unit = position.unit
    seats = [s for s in (PositionLeadership.HEAD, PositionLeadership.DEPUTY) if s != position.leadership]
    while unit is not None:
        for leadership in seats:
            if occupant := _seat(unit.pk, leadership):
                return occupant
        unit, seats = unit.parent, [PositionLeadership.HEAD, PositionLeadership.DEPUTY]
    return None


def resolved_user_id(holder: Holder | None):
    return resolve_position(holder.position) if holder and holder.position_id else None


def holder_for(*, position=None, role=None, unit=None) -> Holder | None:
    if position is not None:
        return Holder.objects.get_or_create(position=position)[0]
    if role is not None and unit is not None:
        return Holder.objects.get_or_create(role=role, unit=unit)[0]
    return None


def assign(obj, field: str, *, user=None, holder: Holder | None = None) -> None:
    """Point ``obj.field`` at a fixed person or at a holder (not saved)."""
    setattr(obj, f"{field}_holder", holder)
    setattr(obj, f"{field}_id", resolved_user_id(holder) if holder else getattr(user, "pk", user))


def holds_open_assignments(holders) -> bool:
    """Whether any of ``holders`` (a Holder queryset) answers for an open registered assignment."""
    return any(
        model._base_manager.filter(open_q, **{f"{field}_holder__in": holders}).exists()
        for model, field, open_q, _keep_last in _FIELDS
    )


def resync_positions() -> int:
    """Point every open position-held assignment at the position's current answerer; returns rows changed."""
    # ponytail: rescans every position-held assignment on each staffing change; narrow to the changed unit's
    # subtree if the number of such assignments grows large.
    cache: dict = {}
    changed = 0
    people: set = set()
    for model, field, open_q, keep_last in _FIELDS:
        rows = (
            model._base_manager.filter(open_q, **{f"{field}_holder__position__isnull": False})
            .values_list("pk", f"{field}_holder__position_id", f"{field}_id")
            .order_by()
        )
        by_target: dict = {}
        for pk, position_id, current in rows:
            if position_id not in cache:
                cache[position_id] = resolve_position(
                    Position.objects.select_related("occupant", "unit").get(pk=position_id)
                )
            if cache[position_id] != current and not (keep_last and cache[position_id] is None):
                by_target.setdefault(cache[position_id], []).append(pk)
        for target, pks in by_target.items():
            people |= set(model._base_manager.filter(pk__in=pks).values_list(f"{field}_id", flat=True))
            people.add(target)
            changed += model._base_manager.filter(pk__in=pks).update(**{f"{field}_id": target})
    if people - {None}:
        assignments_moved.send(sender=Holder, user_ids=people - {None})  # their tasks move with them
    return changed


def user_role_holders(user):
    """Role holders (access role in a unit) the user is in, as a subquery of Holder pks."""
    return Holder.objects.filter(
        Exists(
            RoleAssignment.objects.filter(
                user_id=user.pk, role__active=True, role_id=OuterRef("role_id"), unit_id=OuterRef("unit_id")
            )
        )
    ).values("pk")


def user_holders(user):
    """Holders the user answers for: their roles in units, and the position they occupy."""
    # ponytail: a team position counts its occupant only, not the vacancy fallback; resolve_position per
    # holder if team membership by fallback is ever needed.
    return Holder.objects.filter(Q(pk__in=user_role_holders(user)) | Q(position__occupant_id=user.pk)).values(
        "pk"
    )


def holds(user, obj, field: str) -> bool:
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(obj, f"{field}_id") == user.pk:
        return True
    holder = getattr(obj, f"{field}_holder", None)
    if holder is None or not holder.role_id:
        return False
    return RoleAssignment.objects.filter(
        user_id=user.pk, role_id=holder.role_id, unit_id=holder.unit_id, role__active=True
    ).exists()


def holder_users(obj, field: str) -> list:
    """Who answers for ``obj.field``: its person, or everyone active holding its role in the unit."""
    if person := getattr(obj, field):
        return [person]
    holder = getattr(obj, f"{field}_holder", None)
    if holder is None or not holder.role_id:
        return []
    return list(
        get_user_model()
        .objects.filter(
            is_active=True,
            role_assignments__role_id=holder.role_id,
            role_assignments__unit_id=holder.unit_id,
            role_assignments__role__active=True,
        )
        .distinct()
        .order_by("username")
    )


def held_by_q(user, field: str, prefix: str = "") -> Q:
    """Records whose ``field`` the user answers for, directly or through a role in the unit."""
    return Q(**{f"{prefix}{field}": user}) | Q(**{f"{prefix}{field}_holder__in": user_role_holders(user)})


def holder_label(obj, field: str) -> str:
    """ "Unit head — X (Ana)", "Risk manager in Y", "ana", or ""."""
    holder = getattr(obj, f"{field}_holder", None)
    person = getattr(obj, field)
    person = (person.get_full_name() or person.username) if person else ""
    if holder is None:
        return person
    return f"{holder} ({person})" if person else str(holder)


def unassigned(obj, field: str) -> bool:
    """No one answers for ``obj.field``: no person and no role (a vacant position line counts as none)."""
    holder = getattr(obj, f"{field}_holder", None)
    return getattr(obj, f"{field}_id") is None and not (holder and holder.role_id)


def unassigned_q(field: str, prefix: str = "") -> Q:
    return Q(**{f"{prefix}{field}__isnull": True}) & (
        Q(**{f"{prefix}{field}_holder__isnull": True}) | Q(**{f"{prefix}{field}_holder__role__isnull": True})
    )


def set_assignee(obj, field: str, value) -> None:
    """Point ``obj.field`` at ``value``: a person or a ``Holder`` (not saved)."""
    if isinstance(value, Holder):
        assign(obj, field, holder=value)
    else:
        assign(obj, field, user=value)


def same_assignee(obj, field: str, value) -> bool:
    if isinstance(value, Holder):
        return getattr(obj, f"{field}_holder_id") == value.pk
    return getattr(obj, f"{field}_holder_id") is None and getattr(obj, f"{field}_id") == getattr(
        value, "pk", value
    )


def role_grants(holder: Holder, capability: str, action: str, unit_id) -> bool:
    """Whether the role of ``holder`` in its unit grants ``capability``/``action`` at ``unit_id`` the way
    ``has_action_capability`` reads a person's grants (read reaches descendants, other actions the unit only)."""
    from .models import Role
    from .permissions import _unit_key, action_capability_candidates, unit_tree

    if not (holder.role_id and holder.role.active and holder.unit.active) or holder.role_id == Role.ADMIN:
        return False
    codes = set(holder.role.capabilities.values_list("code", flat=True))
    target = _unit_key(unit_id) if unit_id not in (None, "") else ""
    held = str(holder.unit_id)

    def covers(candidates, inherit) -> bool:
        if codes.isdisjoint(candidates) or not target:
            return False
        return target == held or (inherit and held in unit_tree().ancestor_ids(target))

    if not covers(action_capability_candidates(capability, "read"), True):
        return False
    return action == "read" or covers(action_capability_candidates(capability, action), False)


def holder_problem(obj, field: str, capability: str, action: str, unit_id) -> bool:
    """Whether a new or changed holder of ``obj.field`` that no person answers for can't take it on: a role
    that doesn't grant ``capability``/``action`` at ``unit_id``, or a position whose whole line is vacant.
    A person answering (``obj.field_id``) is the model's own check; an unchanged holder isn't rechecked."""
    holder = getattr(obj, f"{field}_holder", None)
    if holder is None or getattr(obj, f"{field}_id"):
        return False
    if (
        not obj._state.adding
        and type(obj)._base_manager.filter(pk=obj.pk, **{f"{field}_holder": holder}).exists()
    ):
        return False
    return bool(holder.position_id) or not role_grants(holder, capability, action, unit_id)


def assignee_ref(value):
    """For audit metadata: a person's id (as before positions and roles), "holder:<pk>", or None."""
    if isinstance(value, Holder):
        return f"holder:{value.pk}"
    return getattr(value, "pk", value)
