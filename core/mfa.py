from __future__ import annotations

from typing import Any

import pyotp
from django.conf import settings
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from .models import CapabilityCode, TotpCredential, TotpEnrollmentAuthorization

MFA_ENROLLMENT_NEXT_SESSION_KEY = "_govtic_mfa_enrollment_next"
MFA_ENROLLMENT_SECRET_SESSION_KEY = "_govtic_mfa_enrollment_secret"
MFA_VERIFIED_USER_SESSION_KEY = "_govtic_mfa_verified_user_id"
MFA_VERIFIED_USER_REQUEST_ATTR = "_govtic_deferred_mfa_verified_user_id"
TOTP_ISSUER = "iGovManager"
PRIVILEGED_LOCAL_MFA_CAPABILITIES = (
    CapabilityCode.SETTINGS_USERS_MANAGE,
    CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
)


def _is_privileged_local_admin(user: Any) -> bool:
    from .permissions import has_capability

    return any(has_capability(user, code) for code in PRIVILEGED_LOCAL_MFA_CAPABILITIES)


def requires_totp(user: Any) -> bool:
    if not user or not user.is_authenticated or not user.has_usable_password():
        return False
    if user.is_superuser:
        return True
    if TotpCredential.objects.filter(user=user).exists() or enrollment_authorizations(user).exists():
        return True
    if settings.MFA_REQUIRED_FOR_LOCAL_ADMINS and _is_privileged_local_admin(user):
        return True
    return False


def bearer_satisfies_totp(token) -> bool:
    """Accept personal keys issued after the owner's current TOTP enrollment."""
    if TotpCredential.objects.filter(user=token.user, confirmed_at__lte=token.created_at).exists():
        return True
    return not requires_totp(token.user)


def matching_totp_counter(secret: str, value: str, *, valid_window: int = 1) -> int | None:
    totp = pyotp.TOTP(secret)
    current = totp.timecode(timezone.now())
    for counter in range(current - valid_window, current + valid_window + 1):
        if counter >= 0 and pyotp.utils.strings_equal(totp.generate_otp(counter), value):
            return counter
    return None


@transaction.atomic
def verify_and_consume_totp(user: Any, value: str) -> bool:
    credential = TotpCredential.objects.select_for_update().filter(user=user).first()
    if credential is None:
        return False
    counter = matching_totp_counter(credential.secret, value)
    if counter is None or counter <= credential.last_counter:
        return False
    credential.last_counter = counter
    credential.save(update_fields=["last_counter", "updated_at"])
    return True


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


def enrollment_authorizations(user):
    return TotpEnrollmentAuthorization.objects.filter(
        user=user, expires_at__gt=timezone.now(), failures__lt=5
    )
