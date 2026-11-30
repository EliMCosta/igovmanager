"""Bound browser authentication independently of session preference writes and polling."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from time import time
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import logout
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect, resolve_url
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .local_accounts import requires_password_change
from .mfa import is_totp_verified, requires_totp

STARTED = "_session_started_at"
ACTIVE = "_session_active_at"


class BrowserSessionMiddleware(SessionMiddleware):
    def process_response(self, request, response):
        response = super().process_response(request, response)
        cookie = response.cookies.get(settings.SESSION_COOKIE_NAME)
        # A fixed server deadline normally overrides Django's browser-close setting.
        # Keep the database deadline and issue a nonpersistent browser cookie.
        if settings.SESSION_EXPIRE_AT_BROWSER_CLOSE and cookie is not None and cookie.value:
            cookie["expires"] = ""
            cookie["max-age"] = ""
        return response


def start_session(request):
    if request is not None:
        now = time()
        request.session[STARTED] = now
        request.session[ACTIVE] = now
        _set_expiry(request, now, now)


def _set_expiry(request, started, active):
    deadline = min(started + settings.SESSION_ABSOLUTE_TIMEOUT, active + settings.SESSION_IDLE_TIMEOUT)
    request.session.set_expiry(datetime.fromtimestamp(deadline, tz=UTC))


def _times(request, now):
    started, active = request.session.get(STARTED), request.session.get(ACTIVE)
    # Pre-policy sessions and malformed clocks require fresh authentication.
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in (started, active)):
        return None
    if not 0 < started <= active <= now:
        return None
    if now - started >= settings.SESSION_ABSOLUTE_TIMEOUT or now - active >= settings.SESSION_IDLE_TIMEOUT:
        return None
    return started, active


def _remaining(request, now):
    return {
        "idle": max(0, request.session[ACTIVE] + settings.SESSION_IDLE_TIMEOUT - now),
        "absolute": max(0, request.session[STARTED] + settings.SESSION_ABSOLUTE_TIMEOUT - now),
    }


class SessionLifetimeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(request, "access_token", None) is not None:
            return self.get_response(request)
        if request.user.is_authenticated:
            now = time()
            clocks = _times(request, now)
            if clocks is None:
                logout(request)
                if request.path != resolve_url(settings.LOGIN_URL):
                    if (
                        request.path.startswith("/api/")
                        or request.path == reverse("session-status")
                        or request.headers.get("HX-Request")
                    ):
                        response = JsonResponse({"detail": "Session expired. Sign in again."}, status=401)
                        response["X-Session-Expired"] = "1"
                        response["Cache-Control"] = "no-store"
                        return response
                    return redirect(
                        f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': request.get_full_path()})}"
                    )
            else:
                request._session_clocks = clocks
                request.session_lifetime = _remaining(request, now)
        response = self.get_response(request)
        # DRF validates session CSRF inside its otherwise csrf_exempt view.
        if (
            hasattr(request, "_session_clocks")
            and request.path.startswith("/api/")
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and response.status_code < 400
        ):
            self._record_activity(request)
        return response

    @staticmethod
    def _record_activity(request, *, force: bool = False):
        started, last_active = request._session_clocks
        active = time()
        # Debounce session DB writes on interactive GET/HEAD reads to at most once per 60s
        # (scaled down when SESSION_IDLE_TIMEOUT is short), while keeping mutations immediate.
        debounce_seconds = min(60.0, max(1.0, float(settings.SESSION_IDLE_TIMEOUT) / 4.0))
        if (
            not force
            and request.method in {"GET", "HEAD", "OPTIONS"}
            and active - last_active < debounce_seconds
        ):
            request.session_lifetime = _remaining(request, active)
            return
        request.session[ACTIVE] = active
        _set_expiry(request, started, active)
        request._session_clocks = (started, active)
        request.session_lifetime = _remaining(request, active)

    def process_view(self, request, view_func, view_args, view_kwargs):
        # CsrfViewMiddleware.process_view runs first: rejected POSTs cannot renew a session.
        if not hasattr(request, "_session_clocks"):
            return None
        if request.path.startswith("/api/"):
            return None
        background = (
            request.path == reverse("session-status")
            or request.headers.get("HX-Request")
            or request.headers.get("Sec-Fetch-Mode") in {"cors", "same-origin", "no-cors"}
        )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            self._record_activity(request, force=True)
        elif not background:
            self._record_activity(request)
        return None


@never_cache
@require_http_methods(["GET", "POST"])
def session_status(request):
    """GET observes; a CSRF-protected POST records an explicit browser interaction."""
    if (
        not request.user.is_authenticated
        or getattr(request, "access_token", None) is not None
        or (requires_totp(request.user) and not is_totp_verified(request, request.user))
        or requires_password_change(request.user, request=request)
    ):
        response = JsonResponse({"detail": "Session expired. Sign in again."}, status=401)
        response["X-Session-Expired"] = "1"
        return response
    return JsonResponse(
        {**_remaining(request, time()), "user": str(request.user.pk), "csrf": get_token(request)}
    )


def _request_requires_totp(request) -> bool:
    cached = getattr(request, "_totp_state", None)
    user = request.user
    key = (getattr(user, "pk", None), getattr(user, "is_superuser", False), getattr(user, "is_active", False))
    if cached is not None and cached[0] == key:
        return cached[1]
    required = requires_totp(user)
    request._totp_state = (key, required, None)
    return required


def session_context(request):
    if (
        not request.user.is_authenticated
        or not hasattr(request, "session_lifetime")
        or (_request_requires_totp(request) and not is_totp_verified(request, request.user))
        or requires_password_change(request.user, request=request)
    ):
        return {}
    return {
        "session_lifetime": {
            **request.session_lifetime,
            "warning": settings.SESSION_WARNING_SECONDS,
            "user": str(request.user.pk),
            "url": reverse("session-status"),
        }
    }
