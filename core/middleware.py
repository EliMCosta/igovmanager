from __future__ import annotations

import uuid
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from .audit import audit_actor_id, audit_request_id, audit_source


class RequestContextMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        try:
            request_id = uuid.UUID(request.headers.get("X-Request-ID", ""))
        except (ValueError, TypeError):
            request_id = uuid.uuid4()
        request.request_id = request_id
        actor_token = audit_actor_id.set(request.user.pk if request.user.is_authenticated else None)
        request_token = audit_request_id.set(request_id)
        source_token = audit_source.set("API" if request.path.startswith("/api/") else "WEB")
        try:
            response = self.get_response(request)
            response["X-Request-ID"] = str(request_id)
            return response
        finally:
            audit_actor_id.reset(actor_token)
            audit_request_id.reset(request_token)
            audit_source.reset(source_token)


class SecurityHeadersMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        response.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'",
        )
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response
