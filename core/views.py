from __future__ import annotations

import pyotp
import qrcode
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import NON_FIELD_ERRORS, ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import transaction
from django.forms.utils import ErrorDict
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect, render, resolve_url
from django.template.loader import get_template
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from qrcode.image.svg import SvgPathFillImage

from .auth_throttle import (
    check_authentication_throttle,
    clear_authentication_throttle,
    record_authentication_failure,
)
from .encryption import decrypt, encrypt
from .forms import LocalPasswordChangeForm, TotpAuthenticationForm, TotpSetupForm
from .local_accounts import (
    PASSWORD_CHANGE_NEXT_SESSION_KEY,
    PasswordExceptionReporterFilter,
    can_change_local_password,
)
from .mfa import (
    MFA_ENROLLMENT_NEXT_SESSION_KEY,
    MFA_ENROLLMENT_SECRET_SESSION_KEY,
    enrollment_authorizations,
    is_totp_verified,
    mark_totp_verified,
    requires_totp,
    totp_provisioning_uri,
)
from .models import (
    AccessToken,
    AccessTokenKind,
    AuditEvent,
    DensityPreference,
    GovernanceSettings,
    ThemePreference,
    TotpCredential,
    TotpEnrollmentAuthorization,
    UserIdentity,
    lock_user,
)
from .security_events import security_event


@never_cache
@require_GET
def csrf_token(request: HttpRequest) -> JsonResponse:
    """Issue a browser-specific token without embedding it in cached public HTML."""
    return JsonResponse({"token": get_token(request)})


class LoginView(auth_views.LoginView):
    # Django returns to a safe ?next= (emailed links, expired sessions) or else LOGIN_REDIRECT_URL.
    authentication_form = TotpAuthenticationForm
    template_name = "registration/login.html"

    def get_context_data(self, **kwargs):
        # Only a browser that carried a session can have lost it; a first visit just signs in.
        return super().get_context_data(
            **kwargs, session_expired=settings.SESSION_COOKIE_NAME in self.request.COOKIES
        )


class LogoutView(auth_views.LogoutView):
    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        messages.success(request, gettext("You have signed out."))
        return response


def _totp_enrollment_success_url(request: HttpRequest) -> str:
    target = request.session.pop(MFA_ENROLLMENT_NEXT_SESSION_KEY, "")
    if target and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return resolve_url(settings.LOGIN_REDIRECT_URL)


def _password_change_success_url(request: HttpRequest) -> str:
    target = request.session.pop(PASSWORD_CHANGE_NEXT_SESSION_KEY, "")
    if target and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return resolve_url(settings.LOGIN_REDIRECT_URL)


@sensitive_post_parameters("old_password", "new_password1", "new_password2")
@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def password_change(request: HttpRequest) -> HttpResponse:
    submitting = request.method == "POST"
    if submitting:
        request.exception_reporter_filter = PasswordExceptionReporterFilter()
    user = request.user
    if not can_change_local_password(user):
        raise PermissionDenied(gettext("Password changes are only available for local accounts."))
    identity = getattr(user, "identity_metadata", None)
    forced = bool(identity and identity.must_change_password)
    form = LocalPasswordChangeForm(user=user, data=request.POST if submitting else None)
    throttled = False
    if submitting:
        try:
            check_authentication_throttle(request, user.get_username())
        except ValidationError as exc:
            throttled = True
            # add_error() on the bound form would run full_clean() and check the password anyway.
            form = LocalPasswordChangeForm(user=user)
            form._errors = ErrorDict(
                {NON_FIELD_ERRORS: form.error_class(exc.messages, error_class="nonfield")}
            )
            security_event(
                "AUTHENTICATION_THROTTLED",
                request=request,
                reason="password_change_throttled",
                status=429,
                actor=user,
            )
    # Run Argon2id verification and new-password hashing outside the global user/audit lock.
    initial_password = user.password if submitting else None
    if submitting and not throttled and form.is_valid():
        raw_old_password = form.cleaned_data["old_password"]
        hashed_new_password = make_password(form.cleaned_data["new_password1"])
        with transaction.atomic():
            user = lock_user(request.user.pk)
            if not can_change_local_password(user):
                raise PermissionDenied(gettext("Password changes are only available for local accounts."))
            identity = getattr(user, "identity_metadata", None)
            forced = bool(identity and identity.must_change_password)
            try:
                check_authentication_throttle(request, user.get_username())
            except ValidationError as exc:
                throttled = True
                form = LocalPasswordChangeForm(user=user)
                form._errors = ErrorDict(
                    {NON_FIELD_ERRORS: form.error_class(exc.messages, error_class="nonfield")}
                )
                security_event(
                    "AUTHENTICATION_THROTTLED",
                    request=request,
                    reason="password_change_throttled",
                    status=429,
                    actor=user,
                )
            else:
                if user.password != initial_password and not check_password(raw_old_password, user.password):
                    form.add_error("old_password", form.error_messages["password_incorrect"])
                else:
                    user.password = hashed_new_password
                    user.save(update_fields=["password"])
                    clear_authentication_throttle(request, user.get_username())
                    AccessToken.objects.active().filter(user=user, kind=AccessTokenKind.MCP).update(
                        revoked_at=timezone.now()
                    )
                    if forced:
                        identity.must_change_password = False
                        identity.save(update_fields=["must_change_password", "updated_at"])
                    AuditEvent.append(
                        action="settings.user.password_changed",
                        object_type="auth.user",
                        object_id=str(user.pk),
                        actor=user,
                        source="WEB",
                        request_id=getattr(request, "request_id", None),
                        metadata={"username": user.get_username(), "forced": forced},
                    )
                    request.user = user
                    if isinstance(getattr(request, "_identity_security", None), dict):
                        request._identity_security["must_change_password"] = False
                    update_session_auth_hash(request, user)
                    messages.success(request, gettext("Password updated."))
                    if forced:
                        return redirect(_password_change_success_url(request))
                    return redirect("management:my-access")
    if submitting and not throttled and "old_password" in form.errors:
        record_authentication_failure(request, user.get_username())
        security_event(
            "AUTHENTICATION_FAILED",
            request=request,
            reason="password_change_invalid_password",
            status=400,
            actor=user,
        )

    template = "registration/password_change.html" if forced else "management/password_change.html"
    return render(request, template, {"form": form, "forced": forced})


def _pending_totp_secret(request: HttpRequest, authorization) -> str | None:
    pending = request.session.get(MFA_ENROLLMENT_SECRET_SESSION_KEY)
    if (
        not authorization
        or not isinstance(pending, dict)
        or pending.get("authorization") != str(authorization.pk)
    ):
        return None
    raw_secret = pending.get("secret")
    if not isinstance(raw_secret, str) or not raw_secret:
        return None
    try:
        return decrypt(raw_secret)
    except ImproperlyConfigured:
        request.session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY, None)
        return None


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def totp_setup(request: HttpRequest) -> HttpResponse:
    if not requires_totp(request.user):
        raise PermissionDenied
    if TotpCredential.objects.filter(user=request.user).exists():
        if is_totp_verified(request, request.user):
            return redirect(_totp_enrollment_success_url(request))
        auth_logout(request)
        messages.warning(request, gettext("Sign in again and confirm your TOTP code."))
        return redirect("login")
    authorization = enrollment_authorizations(request.user).first()
    if authorization is None:
        auth_logout(request)
        messages.error(request, gettext("An administrator must reset the account before MFA enrollment."))
        return redirect("login")

    secret = _pending_totp_secret(request, authorization)
    if request.method == "POST" and not secret:
        messages.error(request, gettext("The setup session has expired. Scan the new QR code."))
        return redirect("totp-setup")
    if not secret:
        secret = pyotp.random_base32()
        request.session[MFA_ENROLLMENT_SECRET_SESSION_KEY] = {
            "authorization": str(authorization.pk),
            "secret": encrypt(secret),
        }

    form = TotpSetupForm(request.POST or None, secret=secret)
    valid_form = request.method == "POST" and form.is_valid()
    if request.method == "POST" and not valid_form:
        with transaction.atomic():
            lock_user(request.user.pk)
            current = (
                TotpEnrollmentAuthorization.objects.select_for_update()
                .filter(user=request.user, pk=authorization.pk)
                .first()
            )
            if current and (current.expires_at <= timezone.now() or current.failures >= 5):
                current = None
            if current:
                current.failures += 1
                current.save(update_fields=["failures", "updated_at"])
        security_event("MFA_ENROLLMENT_FAILED", request=request, reason="invalid_code", audit=True)
        if not current or current.failures >= 5:
            request.session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY, None)
            security_event("MFA_ENROLLMENT_EXHAUSTED", request=request, reason="attempt_limit", audit=True)
            auth_logout(request)
            return redirect("login")
    if valid_form:
        with transaction.atomic():
            user = lock_user(request.user.pk)
            current = (
                TotpEnrollmentAuthorization.objects.select_for_update()
                .filter(user=user, pk=authorization.pk)
                .first()
            )
            if not current or current.expires_at <= timezone.now() or current.failures >= 5:
                request.session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY, None)
                auth_logout(request)
                return redirect("login")
            _credential, created = TotpCredential.objects.get_or_create(
                user=user,
                defaults={
                    "secret": secret,
                    "confirmed_at": timezone.now(),
                    "last_counter": form.matched_counter,
                },
            )
            if created:
                TotpEnrollmentAuthorization.objects.filter(user=user).delete()
                revoked_keys = (
                    AccessToken.objects.active()
                    .filter(user=user, kind=AccessTokenKind.MCP)
                    .update(revoked_at=timezone.now())
                )
                AuditEvent.append(
                    action="MFA_TOTP_ENROLLED",
                    object_type="auth.user",
                    object_id=str(user.pk),
                    actor=user,
                    source="WEB",
                    request_id=getattr(request, "request_id", None),
                    metadata={"username": user.get_username(), "revoked_mcp_keys": revoked_keys},
                )
        if not created:
            request.session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY, None)
            auth_logout(request)
            messages.error(request, gettext("MFA was configured in another session. Sign in again."))
            return redirect("login")

        request.session.cycle_key()
        mark_totp_verified(request, request.user)
        clear_authentication_throttle(request, request.user.get_username())
        request.session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY, None)
        messages.success(request, gettext("Authenticator successfully configured."))
        return redirect(_totp_enrollment_success_url(request))

    grouped_secret = " ".join(secret[index : index + 4] for index in range(0, len(secret), 4))
    return render(
        request,
        "registration/totp_setup.html",
        {"form": form, "grouped_secret": grouped_secret},
    )


@login_required
@require_GET
@never_cache
def totp_setup_qr(request: HttpRequest) -> HttpResponse:
    if (
        not requires_totp(request.user)
        or TotpCredential.objects.filter(user=request.user).exists()
        or not enrollment_authorizations(request.user).exists()
    ):
        raise PermissionDenied
    authorization = enrollment_authorizations(request.user).first()
    secret = _pending_totp_secret(request, authorization)
    if not secret:
        return HttpResponse(
            gettext("The setup session has expired."),
            status=410,
            content_type="text/plain; charset=utf-8",
        )
    provisioning_uri = totp_provisioning_uri(request.user, secret)
    image = qrcode.make(provisioning_uri, image_factory=SvgPathFillImage)
    response = HttpResponse(image.to_string(), content_type="image/svg+xml")
    response["Cache-Control"] = "private, no-store"
    response["Pragma"] = "no-cache"
    return response


@require_GET
@cache_control(public=True, max_age=86400)
def organization_logo(request: HttpRequest) -> FileResponse:
    # Public by design: the sign-in pages show it too. Pages link it with ?v=<file name>, so a new logo is a new URL.
    logo = GovernanceSettings.load().logo
    if not logo:
        raise Http404
    try:
        return FileResponse(logo.open("rb"))
    except FileNotFoundError as exc:
        raise Http404 from exc


@require_GET
@never_cache
def health(request):
    from .health import ready

    return ready(request)


def _api_error(request: HttpRequest, status: int, detail: str) -> HttpResponse | None:
    """API clients get the API's JSON error envelope (core.api.exception_handler), not an HTML page."""
    from .models import API_PREFIX

    if not request.path.startswith(API_PREFIX):
        return None
    payload = {"status": status, "detail": detail, "request_id": str(getattr(request, "request_id", ""))}
    return JsonResponse({"error": payload}, status=status)


def _forbidden_context(request: HttpRequest, exception=None) -> dict:
    """Use an explicit denial kind; translated messages cannot identify the failed rule."""
    reason = str(exception) if exception else ""
    kind = getattr(exception, "denied_kind", "access")
    operation = {
        "management:contract-edit": gettext("Edit contract"),
        "management:user-list": gettext("Manage users"),
        "management:finance-entry-create": gettext("Record an expense without a contract"),
    }.get(getattr(request.resolver_match, "view_name", ""), "")
    if kind == "access" and "/suppliers/assessments/" in request.path:
        kind = "role"
    return {"reason": reason, "denied_kind": kind, "denied_operation": operation}


def error_403(request: HttpRequest, exception=None, *, related_record_url=None) -> HttpResponse:
    from core.module_access import ModuleDisabled

    if response := _api_error(
        request, 403, str(exception or "") or gettext("You do not have permission to perform this action.")
    ):
        return response
    if isinstance(exception, ModuleDisabled):
        return render(request, "management/module_disabled.html", {"message": str(exception)}, status=403)
    context = _forbidden_context(request, exception)
    if request.path.startswith("/manage/") and request.user.is_authenticated:
        context["related_url"] = related_record_url(request) if related_record_url else ""
        return render(request, "management/forbidden.html", context, status=403)
    return render(request, "403.html", context, status=403)


def error_404(request: HttpRequest, exception=None) -> HttpResponse:
    if response := _api_error(request, 404, gettext("Not found.")):
        return response
    # Like 403s, a signed-in user keeps the management menu instead of landing in the public portal.
    if request.path.startswith("/manage/") and request.user.is_authenticated:
        return render(request, "management/not_found.html", status=404)
    return render(request, "404.html", status=404)


def error_500(request: HttpRequest) -> HttpResponse:
    # Avoid database-backed context processors while handling a possible database failure.
    request_id = getattr(request, "request_id", "")
    if response := _api_error(request, 500, gettext("A server error occurred.")):
        return response
    return HttpResponse(get_template("500.html").render({"request_id": request_id}), status=500)


@require_POST
def set_language(request: HttpRequest) -> HttpResponse:
    language = request.POST.get("language", "")
    if language not in {"default", *dict(settings.LANGUAGES)}:
        return HttpResponseBadRequest(gettext("Unsupported language."))
    if request.user.is_authenticated:
        UserIdentity.objects.update_or_create(
            user=request.user,
            defaults={"preferred_language": language},
        )
    target = request.POST.get("next", "/")
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "/"
    response = redirect(target)
    response.set_cookie(
        settings.LANGUAGE_COOKIE_NAME,
        language,
        max_age=365 * 24 * 60 * 60,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
    )
    return response


@require_POST
@login_required
def set_display_preferences(request: HttpRequest) -> HttpResponse:
    """Save the theme and density picked in the preferences menu, so every device opens with them."""
    choices = {"theme": ThemePreference.values, "density": DensityPreference.values}
    changes = {name: request.POST[name] for name in choices if name in request.POST}
    if not changes or any(value not in choices[name] for name, value in changes.items()):
        return HttpResponseBadRequest(gettext("Unsupported preference."))
    UserIdentity.objects.update_or_create(user=request.user, defaults=changes)
    return HttpResponse(status=204)
