from __future__ import annotations

import uuid
from collections.abc import Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render, resolve_url
from django.urls import reverse
from django.utils import translation
from django.utils.cache import patch_vary_headers
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.utils.translation.trans_real import parse_accept_lang_header

from .audit import audit_actor_id, audit_request_id, audit_source
from .mfa import MFA_ENROLLMENT_NEXT_SESSION_KEY, enrollment_authorizations, is_totp_verified, requires_totp
from .models import TotpCredential
from .unit_scope import analysis_request, bind_management_unit_scope, scope_url


class ModuleAvailabilityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        from core.module_access import availability_for_request, route_requirements

        requirements = route_requirements(request.resolver_match)
        if requirements and not availability_for_request(request).allows(requirements):
            message = gettext("This module has been disabled by the administrator.")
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
        from opentelemetry import trace

        trace.get_current_span().set_attribute("request.id", str(request_id))
        actor_token = audit_actor_id.set(request.user.pk if request.user.is_authenticated else None)
        request_token = audit_request_id.set(request_id)
        source_token = audit_source.set("API" if request.path.startswith("/api/") else "WEB")
        try:
            from .module_access import read_module_availability
            from .permissions import read_capability_snapshot, unit_tree_scope

            read = request.method in {"GET", "HEAD"}
            with (
                unit_tree_scope(),
                read_capability_snapshot(request.user, enabled=read),
                read_module_availability(enabled=read),
                analysis_request(request),
            ):
                bind_management_unit_scope(request)
                response = self.get_response(request)
                if response.status_code in {301, 302, 303, 307, 308} and response.has_header("Location"):
                    response["Location"] = scope_url(request, response["Location"])
            if response.status_code == 403:
                from .security_events import security_event

                security_event("AUTHORIZATION_DENIED", request=request, reason="forbidden")
            response["X-Request-ID"] = str(request_id)
            return response
        finally:
            audit_actor_id.reset(actor_token)
            audit_request_id.reset(request_token)
            audit_source.reset(source_token)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if getattr(request, "analysis_error", False):
            if request.path.startswith("/api/"):
                return JsonResponse({"detail": gettext("Invalid analysis scope.")}, status=400)
            return render(request, "management/invalid_scope.html", status=400)
        if getattr(request, "analysis_preference_reset", False):
            messages.info(
                request,
                gettext(
                    "Your previous analysis scope is no longer available. Your authorized scope is shown."
                ),
            )
        if getattr(request, "analysis_canonicalize", False):
            return redirect(scope_url(request, request.get_full_path()))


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
            reverse("set-language"),
            reverse("javascript-catalog"),
            reverse("logout"),
            reverse("admin:logout"),
            reverse("totp-setup"),
            reverse("totp-setup-qr"),
            reverse("organization-logo"),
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
                    {"detail": gettext("TOTP confirmation is required.")},
                    status=403,
                )
            messages.warning(request, gettext("Sign in again and confirm your TOTP code."))
            login_url = reverse("login")
            if next_url:
                login_url = f"{login_url}?{urlencode({'next': next_url})}"
            return redirect(login_url)

        if not enrollment_authorizations(request.user).exists():
            auth_logout(request)
            if is_api:
                return JsonResponse(
                    {"detail": gettext("An administrator must reset MFA enrollment.")},
                    status=403,
                )
            messages.error(request, gettext("An administrator must reset the account before MFA enrollment."))
            return redirect("login")

        if is_api:
            return JsonResponse(
                {"detail": gettext("MFA setup is required.")},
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
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'",
        )
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response


class ValidationErrorMiddleware:
    """Model guards may reject a save deep inside a form submission; show the reason, not a 500."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_exception(self, request: HttpRequest, exception: Exception) -> HttpResponse | None:
        from core.module_access import ModuleDisabled

        if request.method != "POST" or request.path.startswith("/api/"):
            return None
        if isinstance(exception, ValidationError):
            reason = " ".join(exception.messages)
        elif (
            isinstance(exception, PermissionDenied)
            and not isinstance(exception, ModuleDisabled)
            and str(exception)
            and request.path.startswith("/manage/")
        ):
            # A management refusal that explains itself keeps the user on the page they submitted from.
            reason = str(exception)
        else:
            return None
        messages.error(request, reason)
        # The submitted URL may accept only POST; return to the page that hosted the form.
        target = request.META.get("HTTP_REFERER", "").strip()
        if not target or not url_has_allowed_host_and_scheme(
            target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            target = reverse("management:index")
        return redirect(target)


class HtmxLoginRedirectMiddleware:
    """An expired session must reload the page into the login, not swap the login into a fragment."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if (
            request.headers.get("HX-Request")
            and response.status_code in {301, 302}
            and urlsplit(response["Location"]).path == resolve_url(settings.LOGIN_URL)
        ):
            current = urlsplit(request.headers.get("HX-Current-URL", ""))
            target = urlunsplit(("", "", current.path, current.query, "")) if current.path else ""
            if not target or not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
                target = request.get_full_path()
            response = HttpResponse(status=204)
            response["HX-Redirect"] = f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': target})}"
        return response


class OrganizationLocaleMiddleware:
    """Resolve the account, browser and organization locale for one request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from core.localization import organization_locale
        from core.models import GovernanceSettings, UserIdentity

        if request.path in {reverse("health"), "/favicon.ico"}:
            return self.get_response(request)
        profile = GovernanceSettings.load()
        preference = ""
        request.display_preference = {}
        if request.user.is_authenticated:
            # The same row holds the display choices the management shell renders before first paint.
            identity = (
                UserIdentity.objects.filter(user=request.user)
                .values("preferred_language", "theme", "density")
                .first()
                or {}
            )
            preference = identity.pop("preferred_language", "")
            request.display_preference = identity
        request.locale_preference = preference or request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME, "")
        candidates = [preference, request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME, "")]
        candidates += [
            code
            for code, quality in parse_accept_lang_header(request.headers.get("Accept-Language", ""))
            if quality > 0
        ]
        candidates += [profile.default_language, "en"]
        for candidate in candidates:
            if candidate == "default":
                language = profile.default_language
                break
            if not candidate:
                continue
            try:
                language = translation.get_supported_language_variant(candidate)
                break
            except LookupError:
                continue
        request.LANGUAGE_CODE = language
        request.organization_settings = profile
        with organization_locale(profile, language=language):
            response = self.get_response(request)
        if response.streaming:
            content = response.streaming_content

            def localized_stream():
                with organization_locale(profile, language=language):
                    yield from content

            response.streaming_content = localized_stream()
        if not response.streaming and response.get("Content-Type", "").startswith("text/html"):
            import hashlib
            import re

            # CSRF masks change on every render. A weak validator compares the
            # translated representation while retaining the browser's CSRF identity.
            content = re.sub(
                rb'(name="csrfmiddlewaretoken" value=")[^"]+',
                lambda match: match[1] + request.META.get("CSRF_COOKIE", "").encode(),
                response.content,
            )
            response["ETag"] = 'W/"' + hashlib.sha256(content).hexdigest() + '"'
            if response.has_header("Last-Modified"):
                del response["Last-Modified"]
        response.setdefault("Content-Language", language)
        patch_vary_headers(response, ("Accept-Language", "Cookie"))
        return response
