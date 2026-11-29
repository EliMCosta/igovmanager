"""Machine access: administrator-owned service accounts for the REST API and personal MCP keys."""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.mfa import is_totp_verified, requires_totp
from core.models import (
    AccessToken,
    AccessTokenKind,
    AuditEvent,
    CapabilityCode,
    GovernanceSettings,
    ServiceAccount,
    active_token_filter,
    lock_user,
)
from core.permissions import has_action_capability
from governance.forms import AccessTokenForm, ServiceAccountForm
from governance.management_views.common import _page, global_capabilities_required

MANAGE = CapabilityCode.SETTINGS_USERS_MANAGE
SERVICE_TOKEN_DAYS = (30, 90, 180, 365)
MCP_KEY_DAYS = (7, 30, 90)
MAX_MCP_KEYS = 5


def _can(request, action: str) -> bool:
    return has_action_capability(request.user, MANAGE, action, unit_id="")


def _require(request, action: str) -> None:
    if not _can(request, action):
        raise PermissionDenied


def _already_issued(request, form, back_url: str, *, user=None) -> HttpResponse | None:
    """A reloaded or resubmitted form names a key that exists; its secret was shown once already."""
    key_id = form.cleaned_data["key_id"]
    qs = AccessToken.objects.filter(key_id=key_id)
    if user is not None:
        qs = qs.filter(user=user)
    if key_id and qs.exists():
        messages.info(
            request,
            gettext(
                "That key was already created and its secret is shown only once. Revoke it if you did not copy it."
            ),
        )
        return redirect(back_url)
    return None


def _issued(request, token: AccessToken, raw: str, back_url: str) -> HttpResponse:
    """Show a new secret exactly once; nothing is stored that could show it again."""
    api_url = request.build_absolute_uri(reverse("api-root"))
    mcp_url = request.build_absolute_uri(reverse("mcp"))
    context = {"token": token, "raw": raw, "back_url": back_url, "api_url": api_url, "mcp_url": mcp_url}
    if token.kind == AccessTokenKind.MCP:
        context["claude_command"] = (
            f'claude mcp add --transport http govtic {mcp_url} --header "Authorization: Bearer {raw}"'
        )
        context["client_config"] = json.dumps(
            {
                "mcpServers": {
                    "govtic": {"type": "http", "url": mcp_url, "headers": {"Authorization": f"Bearer {raw}"}}
                }
            },
            indent=2,
        )
    else:
        context["curl_command"] = f'curl -H "Authorization: Bearer {raw}" {api_url}'
    response = render(request, "management/access_token_issued.html", context)
    add_never_cache_headers(response)
    response["Cache-Control"] = "no-store, private"
    return response


@global_capabilities_required(MANAGE)
def api_access(request: HttpRequest) -> HttpResponse:
    accounts = ServiceAccount.objects.select_related("user", "owner").annotate(
        active_tokens=Count("user__access_tokens", filter=active_token_filter("user__access_tokens__")),
        last_used=Max("user__access_tokens__last_used_at"),
    )
    query = request.GET.get("q", "").strip()
    keys = AccessToken.objects.active().filter(kind=AccessTokenKind.MCP).select_related("user")
    if query:
        keys = keys.filter(
            Q(user__username__icontains=query)
            | Q(user__first_name__icontains=query)
            | Q(user__last_name__icontains=query)
            | Q(name__icontains=query)
        )
    return render(
        request,
        "management/api_access.html",
        {
            "accounts": accounts,
            "page": _page(request, keys),
            "query": query,
            "mcp_enabled": GovernanceSettings.load().mcp_enabled,
            "can_create": _can(request, "create"),
            "can_update": _can(request, "update"),
        },
    )


@global_capabilities_required(MANAGE)
@require_POST
def mcp_access_toggle(request: HttpRequest) -> HttpResponse:
    _require(request, "update")
    enabled = request.POST.get("enabled") == "1"
    with transaction.atomic():
        singleton = GovernanceSettings.load()
        profile = GovernanceSettings.objects.select_for_update().get(pk=singleton.pk)
        previous = profile.mcp_enabled
        profile.mcp_enabled = enabled
        # Only this column: a concurrent save of the organization profile must not be undone by the switch.
        profile.save(update_fields=["mcp_enabled", "updated_at"])
        AuditEvent.append(
            action="settings.mcp_access.toggled",
            object_type=profile._meta.label_lower,
            object_id=str(profile.pk),
            actor=request.user,
            before={"mcp_enabled": previous},
            after={"mcp_enabled": enabled},
        )
    if enabled:
        messages.success(request, gettext("MCP access is on. People can now create personal keys."))
    else:
        messages.success(
            request, gettext("MCP access is off. Existing keys stop working until it is on again.")
        )
    return redirect("management:api-access")


@global_capabilities_required(MANAGE)
def service_account_create(request: HttpRequest) -> HttpResponse:
    _require(request, "create")
    form = ServiceAccountForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        account = ServiceAccount.provision(
            owner=request.user,
            username=form.cleaned_data["username"],
            display_name=form.cleaned_data["display_name"],
            purpose=form.cleaned_data["purpose"],
        )
        messages.success(request, gettext("Service account created. Assign its roles, then issue a token."))
        return redirect("management:service-account-detail", pk=account.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New service account"),
            "description": gettext_lazy(
                "A named identity for another system. It cannot sign in and acts only through the "
                "tokens you issue, with the roles you assign to it."
            ),
            "cancel_url": reverse("management:api-access"),
        },
    )


def _account_detail(request, account: ServiceAccount, form=None, status=200) -> HttpResponse:
    is_owner = account.owner_id == request.user.pk
    can_issue = is_owner and account.user.is_active and account.owner_has_access and _can(request, "update")
    if can_issue and form is None:
        form = AccessTokenForm(days=SERVICE_TOKEN_DAYS, title=gettext_lazy("Issue a token"))
    return render(
        request,
        "management/service_account_detail.html",
        {
            "account": account,
            "managed_user": account.user,
            "tokens": account.user.access_tokens.select_related("revoked_by"),
            "assignments": account.user.role_assignments.select_related("role", "unit"),
            "read_only": True,
            "token_form": form if can_issue else None,
            "is_owner": is_owner,
            "can_update": _can(request, "update"),
            "now": timezone.now(),
        },
        status=status,
    )


@global_capabilities_required(MANAGE)
def service_account_detail(request: HttpRequest, pk) -> HttpResponse:
    account = get_object_or_404(ServiceAccount.objects.select_related("user", "owner"), pk=pk)
    return _account_detail(request, account)


@global_capabilities_required(MANAGE)
@require_POST
def service_account_token_issue(request: HttpRequest, pk) -> HttpResponse:
    account = get_object_or_404(ServiceAccount.objects.select_related("user", "owner"), pk=pk)
    _require(request, "update")
    if account.owner_id != request.user.pk:
        raise PermissionDenied(gettext("Only the responsible owner can issue tokens for this account."))
    if not account.user.is_active:
        raise PermissionDenied(gettext("Reactivate the account before issuing tokens."))
    form = AccessTokenForm(request.POST, days=SERVICE_TOKEN_DAYS, title=gettext_lazy("Issue a token"))
    if not form.is_valid():
        return _account_detail(request, account, form, status=400)
    back_url = reverse("management:service-account-detail", args=[account.pk])
    if response := _already_issued(request, form, back_url, user=account.user):
        return response
    cleaned = dict(form.cleaned_data)
    with transaction.atomic():
        AuditEvent.lock_trail()
        if response := _already_issued(request, form, back_url, user=account.user):
            return response
        if cleaned.get("key_id") and AccessToken.objects.filter(key_id=cleaned["key_id"]).exists():
            cleaned["key_id"] = ""
        token, raw = AccessToken.issue(
            user=account.user, kind=AccessTokenKind.SERVICE, created_by=request.user, **cleaned
        )
    return _issued(request, token, raw, back_url)


@global_capabilities_required(MANAGE)
@require_POST
def service_account_toggle(request: HttpRequest, pk) -> HttpResponse:
    account = get_object_or_404(ServiceAccount.objects.select_related("user"), pk=pk)
    _require(request, "update")
    if not account.user.is_active:
        account.user.is_active = True
        account.user.save(update_fields=["is_active"])
        messages.success(request, gettext("Service account reactivated. Its unexpired tokens work again."))
        return redirect("management:service-account-detail", pk=account.pk)
    try:
        with transaction.atomic():
            account.user.is_active = False
            account.user.save(update_fields=["is_active"])
    except ValidationError as error:
        # Deactivating stops a leak, so a guard that keeps the account active still cuts its tokens.
        for token in account.user.access_tokens.active():
            token.revoke(request.user)
        messages.warning(
            request,
            gettext("Its tokens were revoked, but the account stays active: {reason}").format(
                reason=" ".join(error.messages)
            ),
        )
    else:
        messages.success(
            request, gettext("Service account deactivated. Its tokens stop working immediately.")
        )
    return redirect("management:service-account-detail", pk=account.pk)


@global_capabilities_required(MANAGE)
@require_POST
def access_token_revoke(request: HttpRequest, pk) -> HttpResponse:
    """Any administrator revokes any token: stopping a leak never waits for its owner."""
    token = get_object_or_404(AccessToken.objects.select_related("user"), pk=pk)
    _require(request, "update")
    token.revoke(request.user)
    messages.success(request, gettext("Token revoked. It stopped working immediately."))
    account = ServiceAccount.objects.filter(user=token.user).first()
    if account is not None:
        return redirect("management:service-account-detail", pk=account.pk)
    return redirect("management:api-access")


def _personal_keys_allowed(user) -> bool:
    return not user.is_superuser and not ServiceAccount.objects.filter(user=user).exists()


def require_current_personal_key_session(request, user) -> None:
    if (
        not user.is_active
        or not _personal_keys_allowed(user)
        or not constant_time_compare(request.user.get_session_auth_hash(), user.get_session_auth_hash())
        or (requires_totp(user) and not is_totp_verified(request, user))
    ):
        raise PermissionDenied


@login_required
def my_mcp_keys(request: HttpRequest) -> HttpResponse:
    if not _personal_keys_allowed(request.user):
        raise PermissionDenied(gettext("This account cannot have personal MCP keys."))
    enabled = GovernanceSettings.load().mcp_enabled
    keys = request.user.access_tokens.filter(kind=AccessTokenKind.MCP)
    at_limit = keys.active().count() >= MAX_MCP_KEYS
    back_url = reverse("management:my-mcp-keys")
    form = None
    if enabled and not at_limit:
        form = AccessTokenForm(request.POST or None, days=MCP_KEY_DAYS, title=gettext_lazy("New key"))
        if request.method == "POST" and form.is_valid():
            if response := _already_issued(request, form, back_url, user=request.user):
                return response
            cleaned = dict(form.cleaned_data)
            with transaction.atomic():
                user = lock_user(request.user.pk)
                require_current_personal_key_session(request, user)
                if keys.active().count() >= MAX_MCP_KEYS:
                    raise PermissionDenied
                if response := _already_issued(request, form, back_url, user=request.user):
                    return response
                if cleaned.get("key_id") and AccessToken.objects.filter(key_id=cleaned["key_id"]).exists():
                    # Another account owns this key_id; issue a fresh random id without leaking existence.
                    cleaned["key_id"] = ""
                token, raw = AccessToken.issue(
                    user=user, kind=AccessTokenKind.MCP, created_by=user, **cleaned
                )
            return _issued(request, token, raw, back_url)
    elif request.method == "POST":
        raise PermissionDenied
    selected_tab = request.GET.get("tab", "active")
    if selected_tab not in {"active", "inactive"}:
        selected_tab = "active"
    now = timezone.now()
    active = Q(revoked_at__isnull=True, expires_at__gt=now)
    listed_keys = keys.filter(active if selected_tab == "active" else ~active)
    return render(
        request,
        "management/my_mcp_keys.html",
        {
            "page": _page(request, listed_keys.order_by("-created_at", "-pk")),
            "selected_tab": selected_tab,
            "form": form,
            "mcp_enabled": enabled,
            "at_limit": at_limit,
            "max_keys": MAX_MCP_KEYS,
            "mcp_url": request.build_absolute_uri(reverse("mcp")),
            "now": now,
        },
        status=400 if form is not None and form.errors else 200,
    )


@login_required
@require_POST
def my_mcp_key_revoke(request: HttpRequest, pk) -> HttpResponse:
    token = get_object_or_404(AccessToken, pk=pk, user=request.user, kind=AccessTokenKind.MCP)
    token.revoke(request.user)
    messages.success(request, gettext("Key revoked. Agents using it lose access immediately."))
    return redirect("management:my-mcp-keys")
