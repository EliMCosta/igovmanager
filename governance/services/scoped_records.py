"""Assign record fields after checking references in their source-domain scope."""

from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.utils.translation import gettext as _

from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    apply_active_unit_scope,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
)


def apply_scoped_values(actor, instance, values, related):
    many = {}
    for name, value in values.items():
        field = instance._meta.get_field(name)
        if field.is_relation:
            rows = list(value) if field.many_to_many else [value] if value is not None else []
            ids = {row.pk for row in rows}
            permitted = (
                set(related(actor, field.related_model).filter(pk__in=ids).values_list("pk", flat=True))
                if ids
                else set()
            )
            if ids - permitted:
                raise PermissionDenied(_("A linked record is outside your access."))
        if field.many_to_many:
            many[name] = rows
        else:
            setattr(instance, name, value)
    return many


def scoped_governance_records(queryset, user, *, roles=None):
    """Governance records with no unit, or in a unit where the user holds one of the roles."""
    selected_roles = roles or GOVERNANCE_READ_CAPABILITIES
    if not any(has_action_capability(user, role, "read") for role in selected_roles):
        return queryset.none()
    if globally_scoped(user, selected_roles):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, selected_roles)
        authorized = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))
    return apply_active_unit_scope(authorized, user)
