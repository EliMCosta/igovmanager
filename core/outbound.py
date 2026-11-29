"""Resolve approved HTTPS destinations once and connect only to validated IPs."""

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx
from django.core.exceptions import ValidationError

TRANSITION_NETWORKS = tuple(
    map(
        ipaddress.ip_network,
        (
            "64:ff9b::/96",
            "64:ff9b:1::/48",
            "2002::/16",
            "2001::/32",
        ),
    )
)


def normalized_origin(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValidationError("Use an HTTPS URL without credentials, query or fragment.")
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ValidationError("Invalid HTTPS port.") from exc
    host = parsed.hostname.lower().rstrip(".")
    if not host:
        raise ValidationError("Invalid HTTPS hostname.")
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValidationError("Invalid HTTPS hostname.") from exc
        host = f"[{host}]"
    else:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValidationError("Invalid HTTPS hostname.") from exc
    return f"https://{host}" + (f":{port}" if port != 443 else "")


def _is_forbidden_address(address) -> bool:
    effective = getattr(address, "ipv4_mapped", None) or address
    return bool(
        address.is_multicast
        or effective.is_multicast
        or address.is_unspecified
        or effective.is_unspecified
        or address.is_link_local
        or effective.is_link_local
        or (address.is_reserved and not address.is_loopback)
        or (effective.is_reserved and not effective.is_loopback)
        or getattr(address, "scope_id", None)
        or any(address in network for network in TRANSITION_NETWORKS)
    )


def resolve_https_destination(url, *, allowed=(), private=(), require_allowlist=True):
    origin = normalized_origin(url)
    private_origins = {normalized_origin(value) for value in private}
    allowed_origins = {normalized_origin(value) for value in allowed}
    if require_allowlist or allowed_origins:
        if origin not in allowed_origins | private_origins:
            raise ValidationError("HTTPS destination is not approved.")
    parsed = urlsplit(url)
    try:
        answers = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(answer[4][0]) for answer in answers))
    except (OSError, ValueError) as exc:
        raise ValidationError("Cannot resolve approved HTTPS destination.") from exc
    if not addresses:
        raise ValidationError("Approved HTTPS destination has no address.")
    for address in addresses:
        effective = getattr(address, "ipv4_mapped", None) or address
        public = effective.is_global and not effective.is_multicast
        private_allowed = origin in private_origins and (effective.is_private or effective.is_loopback)
        if _is_forbidden_address(address) or not (public or private_allowed):
            raise ValidationError("HTTPS destination resolved to an unauthorized network.")
    return str(addresses[0])


def resolve_destination(url, *, allowed, private):
    return resolve_https_destination(url, allowed=allowed, private=private, require_allowlist=True)


def resolve_smtp_host(
    host: str,
    port: int,
    *,
    allow_loopback: bool = False,
    allowed_hosts: set[str] | frozenset[str] | None = None,
    allowed_private_cidrs: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | list | None = None,
) -> str:
    """Resolve an SMTP relay host and block link-local, multicast, unspecified and unauthorized IPs."""
    from django.conf import settings

    effective_hosts = (
        getattr(settings, "SMTP_ALLOWED_HOSTS", set()) if allowed_hosts is None else allowed_hosts
    )
    effective_cidrs = (
        getattr(settings, "SMTP_ALLOWED_PRIVATE_CIDRS", [])
        if allowed_private_cidrs is None
        else allowed_private_cidrs
    )
    normalized_host = host.strip().lower()
    if effective_hosts:
        approved_hosts = {item.strip().lower() for item in effective_hosts if item and item.strip()}
        if approved_hosts and normalized_host not in approved_hosts:
            raise ValidationError("SMTP host is not approved for this deployment.")
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(answer[4][0]) for answer in answers))
    except (OSError, ValueError) as exc:
        raise ValidationError("Cannot resolve SMTP host.") from exc
    if not addresses:
        raise ValidationError("SMTP host resolved to no address.")
    try:
        networks = tuple(
            item
            if isinstance(item, (ipaddress.IPv4Network, ipaddress.IPv6Network))
            else ipaddress.ip_network(item, strict=False)
            for item in (effective_cidrs or ())
        )
    except ValueError as exc:
        raise ValidationError("Invalid SMTP private CIDR configuration.") from exc
    for address in addresses:
        effective = getattr(address, "ipv4_mapped", None) or address
        if _is_forbidden_address(address):
            raise ValidationError("SMTP host resolved to an unauthorized network.")
        if (address.is_loopback or effective.is_loopback) and not allow_loopback:
            raise ValidationError("SMTP host resolved to a loopback address.")
        if networks and effective.is_private and not effective.is_loopback:
            if not any(effective in network for network in networks):
                raise ValidationError("SMTP host resolved to an unauthorized network.")
    return str(addresses[0])


def pinned_request(url, address):
    original = httpx.URL(url)
    host = original.netloc.decode("ascii")
    return original.copy_with(host=address), {"Host": host}, {"sni_hostname": original.host}
