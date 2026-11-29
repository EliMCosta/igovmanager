"""Security signals with a deliberately closed metadata vocabulary."""

import logging

logger = logging.getLogger("govtic.security")
SECURITY_FIELDS = (
    "security_event",
    "reason",
    "route",
    "method",
    "path",
    "remote_address",
    "status_code",
    "actor_id",
)


def _remote_address(request) -> str:
    if request is None:
        return ""
    from .auth_throttle import client_address

    address = client_address(request)
    return "" if address == "unknown" else address[:64]


def security_event(
    code,
    *,
    request=None,
    reason="",
    status=403,
    actor=None,
    audit=False,
    level=logging.WARNING,
):
    user = actor or getattr(request, "user", None)
    actor_id = user.pk if user and user.is_authenticated else None
    match = getattr(request, "resolver_match", None)
    details = {
        "security_event": code,
        "reason": reason,
        "route": getattr(match, "view_name", "") or "",
        "method": getattr(request, "method", ""),
        "path": (getattr(request, "path", "") or "")[:500],
        "remote_address": _remote_address(request),
        "status_code": status,
        "actor_id": actor_id,
    }
    logger.log(level, "Security event", extra=details)
    if audit and actor_id:
        from .models import AuditEvent

        AuditEvent.append(
            action=code,
            object_type="auth.user",
            object_id=str(actor_id),
            actor=user,
            request_id=getattr(request, "request_id", None),
            metadata=details,
        )
