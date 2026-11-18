"""Seats (positions) in units and the access roles they grant to their occupant."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext

from .holders import resync_positions
from .models import AssignmentSource, Holder, Position, Role, RoleAssignment
from .sod import lock_access_changes


def sync_position_roles(user_id) -> None:
    """Make the user's POSITION-sourced assignments match the seat they occupy.

    Assignments from other sources are reused and never removed, like the LDAP sync.
    """
    if user_id is None:
        return
    with transaction.atomic():
        lock_access_changes()
        position = Position.objects.filter(occupant_id=user_id, active=True).first()
        desired = set()
        if position is not None:
            desired = {
                (code, position.unit_id)
                for code in position.default_roles.filter(active=True).values_list("code", flat=True)
            }
        stale = [
            assignment.pk
            for assignment in RoleAssignment.objects.select_for_update(of=("self",)).filter(
                user_id=user_id, source=AssignmentSource.POSITION
            )
            if (assignment.role_id, assignment.unit_id) not in desired
        ]
        for assignment in RoleAssignment.objects.filter(pk__in=stale):
            assignment.delete()
        for role_code, unit_id in sorted(desired):
            RoleAssignment.objects.get_or_create(
                user_id=user_id,
                role_id=role_code,
                unit_id=unit_id,
                defaults={"source": AssignmentSource.POSITION},
            )


def save_position(position: Position, roles=None) -> Position:
    """Save a seat (and optionally its default roles) and resync affected occupants.

    Raises ValidationError (SoD, open responsibilities, invalid seat) and rolls back.
    """
    if roles is not None and any(role.pk == Role.ADMIN for role in roles):
        raise ValidationError({"default_roles": gettext("The administrator role is only global.")})
    with transaction.atomic():
        lock_access_changes()
        previous_occupant_id = None
        if not position._state.adding:
            previous_occupant_id = (
                Position.objects.filter(pk=position.pk).values_list("occupant_id", flat=True).first()
            )
        if not position.occupant_id or (
            previous_occupant_id and previous_occupant_id != position.occupant_id
        ):
            position.temporarily_absent = False
        position.full_clean()
        position.save()
        if roles is not None:
            position.default_roles.set(roles)
        if previous_occupant_id != position.occupant_id:
            sync_position_roles(previous_occupant_id)
        sync_position_roles(position.occupant_id)
        resync_positions()
    return position


def delete_position(position: Position) -> None:
    if position.occupant_id:
        raise ValidationError(gettext("Vacate the position before deleting it."))
    if Holder.objects.filter(position=position).exists():
        raise ValidationError(
            gettext("The position holds assignments: deactivate it instead of deleting it.")
        )
    position.delete()
