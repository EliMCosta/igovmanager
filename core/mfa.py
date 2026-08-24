from __future__ import annotations

from typing import Any

import pyotp
from django.http import HttpRequest

MFA_ENROLLMENT_NEXT_SESSION_KEY = "_govtic_mfa_enrollment_next"
MFA_ENROLLMENT_SECRET_SESSION_KEY = "_govtic_mfa_enrollment_secret"
MFA_VERIFIED_USER_SESSION_KEY = "_govtic_mfa_verified_user_id"
MFA_VERIFIED_USER_REQUEST_ATTR = "_govtic_deferred_mfa_verified_user_id"
TOTP_ISSUER = "GovTIC"


def requires_totp(user: Any) -> bool:
    return bool(user and user.is_authenticated and user.is_superuser and user.has_usable_password())


def mark_totp_verified(request: HttpRequest, user: Any) -> None:
    request.session[MFA_VERIFIED_USER_SESSION_KEY] = str(user.pk)


def defer_totp_verification(request: HttpRequest, user: Any) -> None:
    setattr(request, MFA_VERIFIED_USER_REQUEST_ATTR, str(user.pk))


def apply_deferred_totp_verification(request: HttpRequest, user: Any) -> None:
    if getattr(request, MFA_VERIFIED_USER_REQUEST_ATTR, None) == str(user.pk):
        mark_totp_verified(request, user)


def clear_totp_verification(request: HttpRequest, user: Any) -> None:
    if request.session.get(MFA_VERIFIED_USER_SESSION_KEY) == str(user.pk):
        request.session.pop(MFA_VERIFIED_USER_SESSION_KEY, None)


def is_totp_verified(request: HttpRequest, user: Any) -> bool:
    return request.session.get(MFA_VERIFIED_USER_SESSION_KEY) == str(user.pk)


def totp_provisioning_uri(user: Any, secret: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(
        name=user.get_username(),
        issuer_name=TOTP_ISSUER,
    )
