from __future__ import annotations

import uuid
from collections.abc import Callable
from time import perf_counter
from urllib.parse import urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render, resolve_url
from django.urls import reverse
from django.utils import translation
from django.utils.cache import patch_vary_headers
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.utils.translation.trans_real import parse_accept_lang_header

from .audit import audit_access_key, audit_actor_id, audit_request_id, audit_source
from .local_accounts import PASSWORD_CHANGE_NEXT_SESSION_KEY, requires_password_change
from .mfa import (
    MFA_ENROLLMENT_NEXT_SESSION_KEY,
    bearer_satisfies_totp,
    enrollment_authorizations,
    is_totp_verified,
    requires_totp,
)
from .models import MCP_PATH, TotpCredential
from .unit_scope import analysis_request, bind_management_unit_scope, scope_url


class NulQueryMiddleware:
    """PostgreSQL rejects NUL in text parameters; refuse it once here instead of a 500 in every view."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        query = request.META.get("QUERY_STRING", "")
        if "%00" in query or "\x00" in query:
            return HttpResponseBadRequest()
        return self.get_response(request)


class ModuleAvailabilityMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        from core.module_access import availability_for_request, route_requirements

        match = request.resolver_match
        requirements = route_requirements(match)
        if requirements:
            if not availability_for_request(request).allows(requirements):
                if match and match.namespace == "public":
                    raise Http404
                message = gettext("This module has been disabled by the administrator.")
                if request.path.startswith("/api/"):
                    return JsonResponse({"detail": message}, status=403)
                return render(request, "management/module_disabled.html", {"message": message}, status=403)
        elif match and match.namespace == "public":
            availability_for_request(request)
        return None


INTERNAL_TOKEN_KEY = "govtic.access_token"


def mcp_challenge(request, extra: str = "") -> str:
    """Points OAuth clients of /mcp to its protected resource metadata (RFC 9728)."""
    from django.urls import reverse

    metadata = request.build_absolute_uri(reverse("oauth-protected-resource"))
    return ", ".join(filter(None, ['Bearer realm="govtic"', f'resource_metadata="{metadata}"', extra]))


class AccessTokenMiddleware:
    """Authenticate bearer tokens on the API and the MCP endpoint.

    Runs before the audit context so changes are attributed to the token's user. DRF's
    SessionAuthentication then accepts request.user as set here; CSRF does not apply because
    the browser never sends the credential by itself. MCP tool calls re-enter through the
    WSGI environ key INTERNAL_TOKEN_KEY, which clients cannot set (headers become HTTP_*).
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from .models import MCP_PATH, AccessToken

        if not (request.path.startswith("/api/") or request.path == MCP_PATH):
            return self.get_response(request)
        token = request.META.get(INTERNAL_TOKEN_KEY)
        internal = isinstance(token, AccessToken)
        if not internal:
            scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
            if scheme.lower() != "bearer":
                return self.get_response(request)
            token = AccessToken.authenticate(raw.strip())
            if token is None:
                return self._reject(request, "unknown_token", 401)
        # A re-entered MCP call already passed the full check; only its API path is new.
        if internal and not token.permits(request.method, request.path):
            return self._reject(request, "outside_token_scope", 403, token=token)
        if not internal and (refusal := self._refusal(token, request)):
            return self._reject(request, *refusal, token=token)
        request.user = token.user
        request.access_token = token
        request._dont_enforce_csrf_checks = True
        if not internal:
            self._touch(request, token)
        key = audit_access_key.set(token.key_id)
        try:
            return self.get_response(request)
        finally:
            audit_access_key.reset(key)

    @staticmethod
    def _refusal(token, request) -> tuple[str, int] | None:
        from .models import AccessTokenKind, GovernanceSettings

        if not token.is_active:
            return "expired_or_revoked", 401
        if not token.user.is_active or token.user.is_superuser:
            return "inactive_user", 401
        account = getattr(token.user, "service_account", None)  # Loaded by AccessToken.authenticate.
        if token.kind == AccessTokenKind.SERVICE:
            if account is None or not account.owner_has_access:
                return "owner_without_access", 401
        elif account is not None:
            return "service_account_mcp", 401
        elif not GovernanceSettings.load().mcp_enabled:
            return "mcp_disabled", 403
        elif not bearer_satisfies_totp(token):
            return "mfa_required", 403
        if not token.permits(request.method, request.path):
            return "outside_token_scope", 403
        return None

    @staticmethod
    def _reject(request, reason, status, token=None) -> JsonResponse:
        from .models import MCP_PATH
        from .security_events import security_event

        security_event(
            "ACCESS_TOKEN_REJECTED",
            request=request,
            reason=f"{reason} {token.key_id}" if token else reason,
            status=status,
            actor=token.user if token else None,
        )
        messages_by_status = {
            401: gettext("The access token is invalid, expired or revoked."),
            403: gettext("This access token does not allow this request."),
        }
        response = JsonResponse({"detail": messages_by_status[status]}, status=status)
        if status == 401 and request.path == MCP_PATH:
            response["WWW-Authenticate"] = mcp_challenge(request, 'error="invalid_token"')
        elif status == 401:
            response["WWW-Authenticate"] = 'Bearer realm="govtic", error="invalid_token"'
        return response

    @staticmethod
    def _touch(request, token) -> None:
        import ipaddress
        from datetime import timedelta

        from django.db.models import Q, QuerySet
        from django.utils import timezone

        from .auth_throttle import client_address
        from .models import AccessToken

        now = timezone.now()
        # Short-circuit in Python when already touched within the 1-minute telemetry window.
        if token.last_used_at is not None and token.last_used_at >= now - timedelta(minutes=1):
            return
        address = client_address(request)
        try:
            last_used_ip = str(ipaddress.ip_address(address))
        except ValueError:
            last_used_ip = None
        # Usage is telemetry, not a change of record: call QuerySet.update directly so
        # AuditQuerySetMixin does not acquire row/audit locks or log UPDATE events on reads.
        queryset = AccessToken.objects.filter(
            Q(last_used_at__isnull=True) | Q(last_used_at__lt=now - timedelta(minutes=1)), pk=token.pk
        )
        QuerySet.update(queryset, last_used_at=now, last_used_ip=last_used_ip)


class RequestIdMiddleware:
    """Assign a request_id early so rejected bearer tokens and early responses carry X-Request-ID."""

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
        request_token = audit_request_id.set(request_id)
        try:
            response = self.get_response(request)
            response.setdefault("X-Request-ID", str(request_id))
            return response
        finally:
            audit_request_id.reset(request_token)


class RequestContextMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        started = perf_counter()
        response = None
        request_id = getattr(request, "request_id", None)
        if request_id is None:
            try:
                request_id = uuid.UUID(request.headers.get("X-Request-ID", ""))
            except (ValueError, TypeError):
                request_id = uuid.uuid4()
            request.request_id = request_id
            from opentelemetry import trace

            trace.get_current_span().set_attribute("request.id", str(request_id))
        actor_token = audit_actor_id.set(request.user.pk if request.user.is_authenticated else None)
        request_token = audit_request_id.set(request_id)
        access_token = getattr(request, "access_token", None)
        if access_token is not None and access_token.kind == "MCP":
            source = "MCP"
        else:
            source = "API" if request.path.startswith("/api/") else "WEB"
        source_token = audit_source.set(source)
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
            match = getattr(request, "resolver_match", None)
            if request.method == "POST" and (
                request.path.startswith("/api/v1/management/planning/")
                or (match and match.url_name in {"planning-plan-decide", "planning-foundation-action"})
            ):
                from .telemetry import record_timing

                record_timing(
                    "planning.response",
                    started,
                    outcome="success" if response is not None and response.status_code < 400 else "error",
                )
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

    @staticmethod
    def _user_key(user) -> tuple:
        if not getattr(user, "is_authenticated", False):
            return (None, False, False)
        return (user.pk, getattr(user, "is_superuser", False), getattr(user, "is_active", False))

    def _totp_required(self, request: HttpRequest, *, refresh: bool = False) -> bool:
        key = self._user_key(request.user)
        cached = getattr(request, "_totp_state", None)
        if not refresh and cached is not None and cached[0] == key:
            return cached[1]
        required = requires_totp(request.user)
        request._totp_state = (key, required, None)
        return required

    def _credential_exists(self, request: HttpRequest, *, refresh: bool = False) -> bool:
        key = self._user_key(request.user)
        cached = getattr(request, "_totp_state", None)
        if not refresh and cached is not None and cached[0] == key and cached[2] is not None:
            return cached[2]
        exists = TotpCredential.objects.filter(user=request.user).exists()
        required = cached[1] if cached is not None and cached[0] == key else requires_totp(request.user)
        request._totp_state = (key, required, exists)
        return exists

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if getattr(request, "access_token", None) is not None:
            # AccessTokenMiddleware already checked personal keys against the current enrollment.
            return self.get_response(request)
        if self._totp_required(request):
            if self._allowed_path(request):
                return self.get_response(request)
            if response := self._blocked_response(request):
                return response

        before_key = self._user_key(request.user)
        response = self.get_response(request)
        after_key = self._user_key(request.user)
        # Re-check only if the view changed authentication state or executed a mutating request.
        changed = after_key != before_key or request.method not in {"GET", "HEAD", "OPTIONS"}
        if (
            self._totp_required(request, refresh=changed)
            and not self._allowed_path(request)
            and (
                blocked := self._blocked_response(
                    request,
                    target=response.headers.get("Location"),
                    refresh=changed,
                )
            )
        ):
            return blocked
        return response

    @staticmethod
    def _allowed_path(request: HttpRequest) -> bool:
        return request.path in {
            reverse("session-status"),
            reverse("csrf-token"),
            reverse("health"),
            reverse("set-language"),
            reverse("javascript-catalog"),
            reverse("logout"),
            reverse("admin:logout"),
            reverse("totp-setup"),
            reverse("totp-setup-qr"),
            reverse("organization-logo"),
        }

    @staticmethod
    def _redirect_response(request: HttpRequest, location: str) -> HttpResponse:
        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = location
            return response
        return redirect(location)

    def _blocked_response(
        self,
        request: HttpRequest,
        *,
        target: str | None = None,
        refresh: bool = False,
    ) -> HttpResponse | None:
        credential_exists = self._credential_exists(request, refresh=refresh)
        if credential_exists and is_totp_verified(request, request.user):
            return None

        is_api = request.path.startswith("/api/") or request.path == MCP_PATH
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
            return self._redirect_response(request, login_url)

        if not enrollment_authorizations(request.user).exists():
            auth_logout(request)
            if is_api:
                return JsonResponse(
                    {"detail": gettext("An administrator must reset MFA enrollment.")},
                    status=403,
                )
            messages.error(request, gettext("An administrator must reset the account before MFA enrollment."))
            return self._redirect_response(request, reverse("login"))

        if is_api:
            return JsonResponse(
                {"detail": gettext("MFA setup is required.")},
                status=403,
            )
        if next_url := self._safe_target(request, target):
            request.session.setdefault(MFA_ENROLLMENT_NEXT_SESSION_KEY, next_url)
        return self._redirect_response(request, reverse("totp-setup"))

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


class PasswordChangeEnforcementMiddleware:
    """Gate accounts flagged with must_change_password until they set a personal password."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if requires_password_change(request.user, request=request):
            if self._allowed_path(request):
                return self.get_response(request)
            return self._blocked_response(request)

        response = self.get_response(request)
        if requires_password_change(request.user, request=request) and not self._allowed_path(request):
            return self._blocked_response(request, target=response.headers.get("Location"))
        return response

    @staticmethod
    def _allowed_path(request: HttpRequest) -> bool:
        return request.path in {
            reverse("session-status"),
            reverse("csrf-token"),
            reverse("health"),
            reverse("health-live"),
            reverse("health-ready"),
            reverse("set-language"),
            reverse("javascript-catalog"),
            reverse("logout"),
            reverse("admin:logout"),
            reverse("totp-setup"),
            reverse("totp-setup-qr"),
            reverse("password-change"),
            reverse("organization-logo"),
        }

    def _blocked_response(
        self,
        request: HttpRequest,
        *,
        target: str | None = None,
    ) -> HttpResponse:
        if request.path.startswith("/api/") or request.path == MCP_PATH:
            return JsonResponse(
                {"detail": gettext("Password change is required.")},
                status=403,
            )
        password_change_url = reverse("password-change")
        if next_url := self._safe_target(request, target):
            if urlsplit(next_url).path != password_change_url:
                request.session.setdefault(PASSWORD_CHANGE_NEXT_SESSION_KEY, next_url)
        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = password_change_url
            return response
        return redirect("password-change")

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


# form-action stays last: the MCP OAuth consent page appends the client's redirect origin to it.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


PRIVATE_NO_STORE_PREFIXES = ("/manage/", "/api/", "/mcp", "/admin/", "/account/", "/oauth/")
PUBLIC_CACHEABLE_PATHS = ("/jsi18n/", "/organization-logo/")


class SecurityHeadersMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        response.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if request.path in PUBLIC_CACHEABLE_PATHS:
            # Strip Vary: Cookie on non-session public cacheables (/organization-logo/ and explicit ?lang= /jsi18n/)
            # so Nginx shares a single cached entry across authenticated and anonymous users.
            if request.path == "/organization-logo/" or getattr(response, "_explicit_language_param", False):
                vary_values = [
                    part.strip()
                    for part in response.get("Vary", "").split(",")
                    if part.strip() and part.strip().lower() != "cookie"
                ]
                if vary_values:
                    response["Vary"] = ", ".join(vary_values)
                elif response.has_header("Vary"):
                    del response["Vary"]
            return response
        user = getattr(request, "user", None)
        is_private_path = request.path.startswith(PRIVATE_NO_STORE_PREFIXES)
        if is_private_path or (user is not None and getattr(user, "is_authenticated", False)):
            response.setdefault("Cache-Control", "private, no-store")
            if "no-store" in response.get("Cache-Control", "").lower() and response.has_header("ETag"):
                del response["ETag"]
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
            from .security_events import security_event

            security_event("AUTHORIZATION_DENIED", request=request, reason="forbidden", status=403)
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

        if request.path in {reverse("health"), "/favicon.ico", "/organization-logo/"}:
            return self.get_response(request)
        if request.path == "/jsi18n/" and (explicit_lang := (request.GET.get("lang") or "").strip()):
            try:
                resolved_lang = translation.get_supported_language_variant(explicit_lang)
            except LookupError:
                resolved_lang = None
            if resolved_lang:
                request.LANGUAGE_CODE = resolved_lang
                with translation.override(resolved_lang):
                    response = self.get_response(request)
                response.setdefault("Content-Language", resolved_lang)
                return response
        profile = GovernanceSettings.load()
        preference = ""
        request.display_preference = {}
        if request.user.is_authenticated:
            # The same row holds the display choices and identity flags used downstream in this request.
            identity = (
                UserIdentity.objects.filter(user=request.user)
                .values("preferred_language", "theme", "density", "source", "must_change_password")
                .first()
                or {}
            )
            preference = identity.pop("preferred_language", "")
            source = identity.pop("source", "")
            must_change_password = bool(identity.pop("must_change_password", False))
            request._identity_security = {
                "user_id": request.user.pk,
                "source": source,
                "must_change_password": must_change_password,
            }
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
        cache_control = response.get("Cache-Control", "").lower()
        is_private_response = (
            "no-store" in cache_control
            or request.user.is_authenticated
            or request.path.startswith(PRIVATE_NO_STORE_PREFIXES)
        )
        if (
            not response.streaming
            and not is_private_response
            and response.get("Content-Type", "").startswith("text/html")
        ):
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
