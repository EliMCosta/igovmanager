from __future__ import annotations

import contextvars
import datetime
import decimal
import json
import logging
import re
import uuid
from collections.abc import Callable
from typing import Any

from django.db import models, transaction
from django.utils.crypto import salted_hmac
from django.utils.functional import Promise

audit_actor_id: contextvars.ContextVar[int | None] = contextvars.ContextVar("audit_actor_id", default=None)
audit_request_id: contextvars.ContextVar[uuid.UUID | None] = contextvars.ContextVar(
    "audit_request_id", default=None
)
audit_source: contextvars.ContextVar[str] = contextvars.ContextVar("audit_source", default="SYSTEM")
# Public key id of the bearer credential behind the current request, if any.
audit_access_key: contextvars.ContextVar[str] = contextvars.ContextVar("audit_access_key", default="")

logger = logging.getLogger(__name__)

# Called with each new AuditEvent inside the transaction that appends it, so
# derived records commit or roll back with the audited operation. A failing
# observer only loses its own savepoint; the audit row stays and the observer's
# owner recovers from the audit log.
audit_observers: list[Callable[[Any], None]] = []


def notify_audit_observers(event) -> None:
    for observer in audit_observers:
        try:
            with transaction.atomic():
                observer(event)
        except Exception:
            logger.exception("Audit observer %s failed for event %s.", observer.__qualname__, event.pk)


def json_value(value: Any) -> Any:
    if isinstance(value, Promise):
        return str(value)
    if isinstance(value, bytes):
        return f"<binary: {len(value)} bytes>"
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time, decimal.Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    return value


def digest(value: Any) -> str:
    """A keyed digest (HMAC-SHA256 under the secret key) of the JSON of ``value``: it shows that a value
    changed or stayed, and without the key nobody can confirm a guess of it, however little entropy it has."""
    text = json.dumps(json_value(value), sort_keys=True)
    return "hmac-sha256:" + salted_hmac("core.audit.digest", text, algorithm="sha256").hexdigest()


def serialize_instance(instance: models.Model) -> dict[str, Any]:
    """The audited values of a record. A model's ``audit_digest_fields`` are kept as a keyed digest of
    their JSON: tamper evidence without their content (payloads, personal data)."""
    data: dict[str, Any] = {}
    digested = getattr(instance, "audit_digest_fields", ())
    for field in instance._meta.concrete_fields:
        if field.name in digested:
            data[field.name] = digest(field.value_from_object(instance))
            continue
        if isinstance(field, models.FileField):
            value = field.value_from_object(instance)
            data[field.name] = "<protected file>" if value else ""
            continue
        if field.name in {
            "password",
            "smtp_password",
            "api_secret",
            "app_token",
            "user_token",
            "client_secret",
            "oauth_password",
            "access_token",
            "refresh_token",
            "secret",
            "webhook_secret",
            "content",
            "source_content",
        }:
            value = field.value_from_object(instance)
            data[field.name] = f"<protected: {len(value)} bytes>" if value else ""
            continue
        data[field.name] = json_value(field.value_from_object(instance))
    return redact(data)


SENSITIVE_KEYS = {
    "password",
    "smtp_password",
    "api_secret",
    "api_key",
    "apikey",
    "app_token",
    "user_token",
    "client_secret",
    "oauth_password",
    "access_token",
    "refresh_token",
    "secret",
    "hashed_secret",
    "webhook_secret",
    "content",
    "source_content",
    "authorization",
    "cookie",
    "set_cookie",
    "credentials",
    "bind_password",
    "totp_secret",
    "recovery_codes",
    "private_key",
}


def redact(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in SENSITIVE_KEYS or normalized.endswith(
                ("_password", "_secret", "_token", "_api_key")
            ):
                result[str(key)] = "<protected: omitted>"
            else:
                result[str(key)] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return json_value(value)


_BEARER_SECRET_RE = re.compile(r"(?i)\b(bearer|basic|user_token|session-token)\s+[A-Za-z0-9._~+/=-]{6,}")
_KV_SECRET_RE = re.compile(
    r"""(?i)(api[_-]?key|token|secret|password)(["']?\s*[:=]\s*)"""
    r"""(?:"(?:[^"\\\n]|\\.)+"|'(?:[^'\\\n]|\\.)+'|[^\s,;\"'\}]+)"""
)


def redact_secret_text(text: str, *, marker: str = "[protected]") -> str:
    """Scrub bearer/basic auth tokens and quoted or unquoted key-value secrets from free text."""
    cleaned = _BEARER_SECRET_RE.sub(rf"\1 {marker}", str(text or ""))
    return _KV_SECRET_RE.sub(rf"\1\2{marker}", cleaned)
