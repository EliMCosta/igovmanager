from __future__ import annotations

import contextvars
import datetime
import decimal
import uuid
from typing import Any

from django.db import models
from django.utils.functional import Promise

audit_actor_id: contextvars.ContextVar[int | None] = contextvars.ContextVar("audit_actor_id", default=None)
audit_request_id: contextvars.ContextVar[uuid.UUID | None] = contextvars.ContextVar(
    "audit_request_id", default=None
)
audit_source: contextvars.ContextVar[str] = contextvars.ContextVar("audit_source", default="SYSTEM")


def json_value(value: Any) -> Any:
    if isinstance(value, Promise):
        return str(value)
    if isinstance(value, bytes):
        return f"<binário: {len(value)} bytes>"
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time, decimal.Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    return value


def serialize_instance(instance: models.Model) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for field in instance._meta.concrete_fields:
        if isinstance(field, models.FileField):
            value = field.value_from_object(instance)
            data[field.name] = "<arquivo protegido>" if value else ""
            continue
        if field.name in {
            "password",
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
            data[field.name] = f"<protegido: {len(value)} bytes>" if value else ""
            continue
        data[field.name] = json_value(field.value_from_object(instance))
    return redact(data)


SENSITIVE_KEYS = {
    "password",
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
        return {
            str(key): "<protegido: omitido>"
            if str(key).lower().replace("-", "_") in SENSITIVE_KEYS
            or str(key).lower().endswith(("_password", "_secret", "_token"))
            else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return json_value(value)
