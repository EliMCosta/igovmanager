"""Assign record fields after checking references in their source-domain scope."""

from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _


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
