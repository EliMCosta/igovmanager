from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.http import HttpRequest
from django.utils.translation import gettext
from django.views.debug import SafeExceptionReporterFilter

from .models import ServiceAccount, UserIdentity, UserIdentitySource

PASSWORD_CHANGE_NEXT_SESSION_KEY = "_govtic_password_change_next"


class PasswordExceptionReporterFilter(SafeExceptionReporterFilter):
    def get_traceback_frame_variables(self, request, tb_frame):
        # Framework and third-party hashers can copy secrets into arbitrary local variables.
        if self.is_active(request):
            return ()
        return super().get_traceback_frame_variables(request, tb_frame)


def clean_account_username(username: str, *, instance) -> str:
    model = get_user_model()
    username = model.normalize_username(username)
    if instance is not None and instance.pk and instance.username == username:
        # Legacy case variants must still be editable or eligible for deactivation.
        return username
    model._meta.get_field("username").run_validators(username)
    if model.objects.exclude(pk=getattr(instance, "pk", None)).filter(username__iexact=username).exists():
        raise ValidationError(gettext("A user with this username already exists."), code="unique")
    return username


def _identity_flags(user: Any, request: HttpRequest | None = None) -> tuple[str, bool]:
    cached = getattr(request, "_identity_security", None) if request is not None else None
    if isinstance(cached, dict) and cached.get("user_id") == user.pk:
        return cached.get("source", UserIdentitySource.REFERENCE), bool(
            cached.get("must_change_password", False)
        )
    row = (
        UserIdentity.objects.filter(user=user)
        .values("source", "must_change_password")
        .first()
    )
    if not row:
        return UserIdentitySource.REFERENCE, False
    return row["source"], bool(row["must_change_password"])


def can_change_local_password(user: Any, *, request: HttpRequest | None = None) -> bool:
    if not user or not user.is_authenticated or not user.is_active or not user.has_usable_password():
        return False
    source, _must_change = _identity_flags(user, request=request)
    if source == UserIdentitySource.LDAP:
        return False
    return not ServiceAccount.objects.filter(user=user).exists()


def requires_password_change(user: Any, *, request: HttpRequest | None = None) -> bool:
    if not user or not user.is_authenticated or not user.is_active or not user.has_usable_password():
        return False
    source, must_change = _identity_flags(user, request=request)
    if not must_change or source == UserIdentitySource.LDAP:
        return False
    return not ServiceAccount.objects.filter(user=user).exists()
