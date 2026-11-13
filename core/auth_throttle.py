from __future__ import annotations

import hashlib
import ipaddress
import unicodedata
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from .models import AuthenticationThrottle

WINDOW = timedelta(minutes=5)
ACCOUNT_THRESHOLD = 5
SOURCE_THRESHOLD = 20
MAX_BLOCK_SECONDS = 15 * 60


def _digest(dimension: str, value: str) -> str:
    material = f"{settings.SECRET_KEY}\0{dimension}\0{value}".encode()
    return hashlib.sha256(material).hexdigest()


def client_address(request) -> str:
    peer = str(request.META.get("REMOTE_ADDR") or "unknown")
    try:
        address = ipaddress.ip_address(peer)
        if any(address in ipaddress.ip_network(cidr) for cidr in settings.AUTH_TRUSTED_PROXY_CIDRS):
            return str(ipaddress.ip_address(request.META.get("HTTP_X_REAL_IP", peer)))
        return str(address)
    except ValueError:
        return peer[:64]


def _keys(request, username: str) -> tuple[tuple[str, int], tuple[str, int]]:
    account = unicodedata.normalize("NFKC", username).strip().casefold()[:150]
    return (
        (_digest("account", account), ACCOUNT_THRESHOLD),
        (_digest("source", client_address(request)), SOURCE_THRESHOLD),
    )


def check_authentication_throttle(request, username: str) -> None:
    now = timezone.now()
    if AuthenticationThrottle.objects.filter(
        key__in=[key for key, _threshold in _keys(request, username)],
        blocked_until__gt=now,
    ).exists():
        raise ValidationError(
            gettext("Many authentication attempts. Wait before you try again."),
            code="authentication_throttled",
        )


@transaction.atomic
def record_authentication_failure(request, username: str) -> None:
    now = timezone.now()
    for key, threshold in _keys(request, username):
        record, _created = AuthenticationThrottle.objects.select_for_update().get_or_create(
            key=key,
            defaults={"window_started_at": now},
        )
        last_reference = max(record.window_started_at, record.blocked_until or record.window_started_at)
        if now - last_reference >= WINDOW:
            record.failures = 0
            record.window_started_at = now
            record.blocked_until = None
        record.failures += 1
        if record.failures >= threshold:
            exponent = min(4, record.failures - threshold)
            seconds = min(MAX_BLOCK_SECONDS, 60 * (2**exponent))
            record.blocked_until = now + timedelta(seconds=seconds)
        record.save(update_fields=["failures", "window_started_at", "blocked_until", "updated_at"])


def clear_authentication_throttle(request, username: str) -> None:
    account_key, _threshold = _keys(request, username)[0]
    AuthenticationThrottle.objects.filter(key=account_key).delete()
