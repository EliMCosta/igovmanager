from __future__ import annotations

from uuid import UUID

from django.db.models import QuerySet

from .models import OrganizationUnit
from .permissions import MANAGEMENT_UNIT_SCOPE_ATTR, globally_scoped, permitted_unit_ids

MANAGEMENT_UNIT_SCOPE_SESSION_KEY = "management_unit_scope"


def available_management_units(user) -> QuerySet:
    queryset = OrganizationUnit.objects.all()
    if globally_scoped(user):
        return queryset
    return queryset.filter(pk__in=permitted_unit_ids(user))


def bind_management_unit_scope(request) -> None:
    request.management_unit_scope = None
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, "")
    if not request.user.is_authenticated or not request.path.startswith("/gestao/"):
        return

    selected_id = str(request.session.get(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, "") or "")
    if not selected_id:
        return
    try:
        UUID(selected_id)
    except ValueError:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)
        return
    selected = available_management_units(request.user).filter(pk=selected_id).first()
    if selected is None:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)
        return
    request.management_unit_scope = selected
    setattr(request.user, MANAGEMENT_UNIT_SCOPE_ATTR, str(selected.pk))
