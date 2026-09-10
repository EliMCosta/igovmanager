from __future__ import annotations

import uuid
from collections.abc import Callable
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from .audit import audit_actor_id, audit_request_id, audit_source
from .mfa import MFA_ENROLLMENT_NEXT_SESSION_KEY, is_totp_verified, requires_totp
from .models import TotpCredential, TotpEnrollmentAuthorization
from .unit_scope import bind_management_unit_scope


class ModuleAvailabilityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        from django.shortcuts import render

        from core.module_access import availability_for_request, route_requirements

        if not request.path.startswith(("/gestao/", "/api/v1/")):
            return None
        requirements = route_requirements(request.resolver_match)
        if requirements and not availability_for_request(request).allows(requirements):
            message = "Este módulo foi desabilitado pelo Administrador."
            if request.path.startswith("/api/"):
                return JsonResponse({"detail": message}, status=403)
            return render(request, "management/module_disabled.html", {"message": message}, status=403)
        return None


class RequestContextMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        try:
            request_id = uuid.UUID(request.headers.get("X-Request-ID", ""))
        except (ValueError, TypeError):
            request_id = uuid.uuid4()
        request.request_id = request_id
        bind_management_unit_scope(request)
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


class TotpEnforcementMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if requires_totp(request.user):
            if self._allowed_path(request):
                return self.get_response(request)
            if response := self._blocked_response(request):
                return response

        response = self.get_response(request)
        if (
            requires_totp(request.user)
            and not self._allowed_path(request)
            and (blocked := self._blocked_response(request, target=response.headers.get("Location")))
        ):
            return blocked
        return response

    @staticmethod
    def _allowed_path(request: HttpRequest) -> bool:
        return request.path in {
            reverse("health"),
            reverse("logout"),
            reverse("admin:logout"),
            reverse("totp-setup"),
            reverse("totp-setup-qr"),
        }

    def _blocked_response(
        self,
        request: HttpRequest,
        *,
        target: str | None = None,
    ) -> HttpResponse | None:
        credential_exists = TotpCredential.objects.filter(user=request.user).exists()
        if credential_exists and is_totp_verified(request, request.user):
            return None

        is_api = request.path.startswith("/api/")
        if credential_exists:
            next_url = self._safe_target(request, target)
            auth_logout(request)
            if is_api:
                return JsonResponse(
                    {"detail": "Confirmação TOTP obrigatória."},
                    status=403,
                )
            messages.warning(request, "Entre novamente e confirme o código TOTP.")
            login_url = reverse("login")
            if next_url:
                login_url = f"{login_url}?{urlencode({'next': next_url})}"
            return redirect(login_url)

        if not TotpEnrollmentAuthorization.objects.filter(user=request.user).exists():
            auth_logout(request)
            if is_api:
                return JsonResponse(
                    {"detail": "Redefinição administrativa do MFA obrigatória."},
                    status=403,
                )
            messages.error(request, "Redefina a conta administrativa antes de cadastrar o MFA.")
            return redirect("login")

        if is_api:
            return JsonResponse(
                {"detail": "Configuração do MFA obrigatória."},
                status=403,
            )
        if next_url := self._safe_target(request, target):
            request.session.setdefault(MFA_ENROLLMENT_NEXT_SESSION_KEY, next_url)
        return redirect("totp-setup")

    @staticmethod
    def _safe_target(request: HttpRequest, target: str | None) -> str:
        candidate = target or (request.get_full_path() if request.method in {"GET", "HEAD"} else "")
        if candidate and url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return candidate
        return ""


class SecurityHeadersMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        response.setdefault(
            "Content-Security-Policy",
            # sha256 do script inline em templates/_messages.html (foco p/ leitores de tela)
            "default-src 'self'; script-src 'self' 'sha256-3nQKolFsNFQw0tJFPchgOQv9iRBp+slkY9SHvw117AI='; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'",
        )
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response
