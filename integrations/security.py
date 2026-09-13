from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from core.outbound import normalized_origin, resolve_destination

ENDPOINT_FIELDS = ("base_url", "version", "api_version", "verify_tls")


def validate_configured_base_url(value: str) -> str:
    origin = normalized_origin(value)
    allowed = {
        normalized_origin(configured)
        for configured in settings.GLPI_ALLOWED_ORIGINS | settings.GLPI_ALLOWED_PRIVATE_ORIGINS
    }
    if origin not in allowed:
        raise ValidationError(
            {"base_url": gettext("The HTTPS origin of GLPI is not in the approved list of operations.")}
        )
    return origin


def validate_outbound_url(value: str) -> str:
    return resolve_destination(
        value, allowed=settings.GLPI_ALLOWED_ORIGINS, private=settings.GLPI_ALLOWED_PRIVATE_ORIGINS
    )


def endpoint_identity(connection) -> tuple[object, ...]:
    return (
        connection.base_url.rstrip("/"),
        connection.version,
        connection.api_version,
        connection.verify_tls,
    )


def endpoint_identity_from_values(connection, values: dict) -> tuple[object, ...]:
    return (
        str(values.get("base_url", connection.base_url)).rstrip("/"),
        values.get("version", connection.version),
        values.get("api_version", connection.api_version),
        values.get("verify_tls", connection.verify_tls),
    )


def endpoint_identity_changed(connection, values: dict) -> bool:
    return endpoint_identity(connection) != endpoint_identity_from_values(connection, values)


def required_secret_fields(version: str) -> set[str]:
    required = {"app_token", "user_token"}
    if version == "11":
        required.update({"client_secret", "oauth_password"})
    return required
