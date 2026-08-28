from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError

ENDPOINT_FIELDS = ("base_url", "version", "api_version", "verify_tls")


def normalized_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValidationError(
            {"base_url": "Informe uma URL HTTPS sem credenciais, consulta ou fragmento."}
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError({"base_url": "A porta da URL GLPI é inválida."}) from exc
    host = parsed.hostname.casefold().rstrip(".")
    return f"https://{host}{f':{port}' if port and port != 443 else ''}"


def validate_configured_base_url(value: str) -> str:
    origin = normalized_origin(value)
    allowed = {
        normalized_origin(configured)
        for configured in settings.GLPI_ALLOWED_ORIGINS | settings.GLPI_ALLOWED_PRIVATE_ORIGINS
    }
    if origin not in allowed:
        raise ValidationError(
            {"base_url": "A origem HTTPS do GLPI não está na lista aprovada pela operação."}
        )
    return origin


def validate_outbound_url(value: str) -> None:
    origin = validate_configured_base_url(value)
    parsed = urlsplit(value)
    hostname = parsed.hostname
    port = parsed.port or 443
    try:
        addresses = {
            ipaddress.ip_address(item[4][0])
            for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        }
    except (OSError, ValueError) as exc:
        raise ValidationError({"base_url": "Não foi possível resolver a origem GLPI aprovada."}) from exc
    if not addresses:
        raise ValidationError({"base_url": "A origem GLPI aprovada não possui endereço de rede."})
    allowed_private = {
        normalized_origin(configured) for configured in settings.GLPI_ALLOWED_PRIVATE_ORIGINS
    }
    if origin not in allowed_private and any(
        not address.is_global for address in addresses
    ):
        raise ValidationError(
            {"base_url": "A origem GLPI resolveu para uma rede não pública ou reservada."}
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
