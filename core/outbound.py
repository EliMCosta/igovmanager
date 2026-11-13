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


def resolve_destination(url, *, allowed, private):
    origin = normalized_origin(url)
    private = {normalized_origin(value) for value in private}
    if origin not in {normalized_origin(value) for value in allowed} | private:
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
        forbidden = (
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
        public = effective.is_global and not effective.is_multicast
        private_allowed = origin in private and (effective.is_private or effective.is_loopback)
        if forbidden or not (public or private_allowed):
            raise ValidationError("HTTPS destination resolved to an unauthorized network.")
    return str(addresses[0])


def pinned_request(url, address):
    original = httpx.URL(url)
    host = original.netloc.decode("ascii")
    return original.copy_with(host=address), {"Host": host}, {"sni_hostname": original.host}
