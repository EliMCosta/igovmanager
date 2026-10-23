from __future__ import annotations

from functools import wraps

from django.contrib.auth.decorators import login_required as django_login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpRequest

from compliance.lifecycle import ProgramArchived
from compliance.permissions import (
    can_access_compliance,
)
from core.list_filters import PAGE_SIZE
from work.project_services import lock_graph


def _error_message(exc: ValidationError) -> str:
    return "; ".join(exc.messages)


def _page(request: HttpRequest, items, per_page: int = PAGE_SIZE, *, parameter: str = "page"):
    return Paginator(items, per_page).get_page(request.GET.get(parameter))


def login_required(view):
    """Require authentication; each operation enforces its explicit permission."""

    @django_login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            if request.method == "POST":
                with transaction.atomic():
                    lock_graph()
                    return view(request, *args, **kwargs)
            return view(request, *args, **kwargs)
        except ProgramArchived as exc:
            raise PermissionDenied(exc.messages[0]) from exc

    return wrapped


def compliance_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not can_access_compliance(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped
