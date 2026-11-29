"""OAuth 2.1 for the MCP endpoint, so clients that only connect through OAuth can sign people in.

The consent page issues an ordinary personal MCP key and the token endpoint returns it as the
access token: expiry, read-only by default, the key limit, the organization switch and revocation
in My MCP keys all apply unchanged. Clients register dynamically (RFC 7591) and must use PKCE S256.
Client ids and authorization codes are signed, not stored; a code is single-use because its key id
is unique and chosen by the server, and a replayed code revokes the key it issued. Registration is
open, so the server never redirects to a client before the person acts on the consent page.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from urllib.parse import urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from core.audit import audit_actor_id
from core.mfa import requires_totp
from core.middleware import CONTENT_SECURITY_POLICY
from core.models import AccessToken, AccessTokenKind, GovernanceSettings, TotpCredential, lock_user
from core.parsers import load_bounded_json
from core.security_events import security_event
from governance.forms import AccessTokenForm
from governance.management_views.access_tokens import (
    MAX_MCP_KEYS,
    MCP_KEY_DAYS,
    _personal_keys_allowed,
    require_current_personal_key_session,
)

CLIENT_SALT = "govtic.mcp-oauth.client"
CODE_SALT = "govtic.mcp-oauth.code"
CLIENT_MAX_AGE = 90 * 24 * 60 * 60
CODE_SECONDS = 120
MAX_REDIRECT_URIS = 5
# No [::1]: CSP host sources cannot name IPv6 literals, so form-action would block the redirect.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1"}
# The authority goes into the consent page's CSP and is shown to the person: a plain host and port only.
AUTHORITY = re.compile(r"^[A-Za-z0-9.\-]*(:[0-9]{1,5})?$")
# RFC 8252 7.1: private-use schemes of native apps are reverse domain names, e.g. com.example.app.
PRIVATE_SCHEME = re.compile(r"^[a-z][a-z0-9+\-]*(\.[a-z0-9+\-]+)+$")
VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")


def _origin(request) -> str:
    return request.build_absolute_uri("/").rstrip("/")


def _mcp_url(request) -> str:
    return request.build_absolute_uri(reverse("mcp"))


def _no_store(response: HttpResponse) -> HttpResponse:
    add_never_cache_headers(response)
    return response


def _oauth_error(error: str, description: str, status: int = 400) -> JsonResponse:
    return _no_store(JsonResponse({"error": error, "error_description": description}, status=status))


def _redirect_allowed(uri: str) -> bool:
    if not uri or len(uri) > 500 or any(ord(ch) < 33 or ord(ch) == 127 for ch in uri):
        return False
    parts = urlsplit(uri)
    if parts.fragment or not AUTHORITY.match(parts.netloc):
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    host = parts.hostname or ""
    if host and (host.startswith(".") or host.endswith(".") or ".." in host):
        return False
    if parts.scheme == "https":
        return bool(host)
    if parts.scheme == "http":
        return host in LOOPBACK_HOSTS
    return bool(PRIVATE_SCHEME.match(parts.scheme))


def _redirect_display(uri: str) -> str:
    """Display the full scheme + authority so custom app schemes cannot spoof an https/localhost origin."""
    parts = urlsplit(uri)
    if parts.scheme == "https" and parts.netloc:
        return parts.netloc
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else f"{parts.scheme}:"


def _user_auth_digest(user) -> str:
    credential_id = TotpCredential.objects.filter(user=user).values_list("pk", flat=True).first()
    mfa_state = credential_id or requires_totp(user)
    return hashlib.sha256(f"{user.get_session_auth_hash()}:{mfa_state}".encode()).hexdigest()


class _ClientRedirect(HttpResponseRedirect):
    """A redirect to the client's registered URI, which may be a native app's private scheme."""

    def __init__(self, uri: str, **params):
        self.allowed_schemes = [urlsplit(uri).scheme]
        separator = "&" if urlsplit(uri).query else "?"
        super().__init__(f"{uri}{separator}{urlencode(params)}")


@require_GET
def protected_resource_metadata(request: HttpRequest) -> JsonResponse:
    """RFC 9728: where MCP clients find the authorization server for /mcp."""
    return JsonResponse(
        {
            "resource": _mcp_url(request),
            "authorization_servers": [_origin(request)],
            "bearer_methods_supported": ["header"],
            "resource_name": "iGovManager",
        }
    )


@require_GET
def authorization_server_metadata(request: HttpRequest) -> JsonResponse:
    """RFC 8414."""
    return JsonResponse(
        {
            "issuer": _origin(request),
            "authorization_endpoint": request.build_absolute_uri(reverse("management:mcp-oauth-authorize")),
            "token_endpoint": request.build_absolute_uri(reverse("oauth-token")),
            "registration_endpoint": request.build_absolute_uri(reverse("oauth-register")),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        }
    )


@csrf_exempt
@require_POST
def register(request: HttpRequest) -> JsonResponse:
    """RFC 7591 for public clients; nothing is stored, the client id carries its own registration."""
    try:
        metadata = load_bounded_json(request.body)
    except ValueError:
        metadata = None
    if not isinstance(metadata, dict):
        return _oauth_error("invalid_client_metadata", "Send the client metadata as a JSON object.")
    uris = metadata.get("redirect_uris")
    if (
        not isinstance(uris, list)
        or not 0 < len(uris) <= MAX_REDIRECT_URIS
        or not all(isinstance(uri, str) and _redirect_allowed(uri) for uri in uris)
    ):
        return _oauth_error(
            "invalid_redirect_uri",
            "Use 1 to 5 redirect URIs: https, http on a loopback address, or a reverse-domain app scheme.",
        )
    name = metadata.get("client_name")
    name = name.strip()[:80] if isinstance(name, str) and name.strip() else "MCP client"
    client_id = signing.dumps({"n": name, "r": uris}, salt=CLIENT_SALT, compress=True)
    security_event(
        "OAUTH_CLIENT_REGISTERED",
        request=request,
        reason="dynamic_registration",
        status=201,
        level=logging.INFO,
    )
    response = JsonResponse(
        {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        status=201,
    )
    return _no_store(response)


def _client(client_id: str) -> dict | None:
    try:
        return signing.loads(client_id, salt=CLIENT_SALT, max_age=CLIENT_MAX_AGE)
    except signing.BadSignature:
        return None


def _client_digest(client_id: str) -> str:
    """The code names its client by digest; the client id itself carries every redirect URI."""
    return hashlib.sha256(client_id.encode()).hexdigest()


def _refusal(user) -> str:
    """Why this person cannot connect an assistant now; empty when they can."""
    if not GovernanceSettings.load().mcp_enabled:
        return gettext("MCP access is turned off for the organization. Ask an administrator to enable it.")
    if not user.is_active or not _personal_keys_allowed(user):
        return gettext("This account cannot have personal MCP keys.")
    if user.access_tokens.filter(kind=AccessTokenKind.MCP).active().count() >= MAX_MCP_KEYS:
        return gettext(
            "You already have the maximum number of active MCP keys. Revoke one you no longer use."
        )
    return ""


@login_required
@never_cache
def authorize(request: HttpRequest) -> HttpResponse:
    params = request.GET
    client = _client(params.get("client_id", ""))
    redirect_uri = params.get("redirect_uri", "")
    if client is None or redirect_uri not in client["r"]:
        # Without a registered redirect URI the error cannot go back to the client (RFC 6749 4.1.2.1).
        return _no_store(
            render(
                request,
                "management/mcp_oauth_authorize.html",
                {"error": gettext("This connection request is invalid. Start again from your assistant.")},
                status=400,
            )
        )

    def back(**result) -> HttpResponse:
        if state := params.get("state"):
            result["state"] = state
        result["iss"] = _origin(request)  # RFC 9207
        return _no_store(_ClientRedirect(redirect_uri, **result))

    resource = params.get("resource")
    if (
        params.get("response_type") != "code"
        or params.get("code_challenge_method") != "S256"
        or not VERIFIER.match(params.get("code_challenge", ""))
        or (resource and resource.rstrip("/") != _mcp_url(request).rstrip("/"))
    ):
        # Anyone can register a redirect URI, so a request that fails before consent must not
        # redirect there automatically (RFC 9700 4.11.2).
        return _no_store(
            render(
                request,
                "management/mcp_oauth_authorize.html",
                {"error": gettext("This connection request is invalid. Start again from your assistant.")},
                status=400,
            )
        )
    if request.method == "POST" and "deny" in request.POST:
        return back(error="access_denied")
    refusal = _refusal(request.user)
    form = None
    if not refusal:
        form = AccessTokenForm(
            request.POST or None,
            initial={"name": client["n"]},
            days=MCP_KEY_DAYS,
            title=gettext_lazy("Access for the assistant"),
        )
        if request.method == "POST" and form.is_valid():
            with transaction.atomic():
                user = lock_user(request.user.pk)
                require_current_personal_key_session(request, user)
                auth_digest = _user_auth_digest(user)
            code = signing.dumps(
                {
                    "u": user.pk,
                    "a": auth_digest,
                    "c": _client_digest(params["client_id"]),
                    "r": redirect_uri,
                    "p": params["code_challenge"],
                    # Fresh on every consent, never the posted one: a resubmitted page must not reuse an
                    # issued key id, and nobody may name another person's key.
                    "k": form.fields["key_id"].initial,
                    "n": form.cleaned_data["name"],
                    "d": form.cleaned_data["days"],
                    "w": form.cleaned_data["allow_write"],
                },
                salt=CODE_SALT,
                compress=True,
            )
            return back(code=code)
    response = render(
        request,
        "management/mcp_oauth_authorize.html",
        {
            "client_name": client["n"],
            "redirect_host": _redirect_display(redirect_uri),
            "form": form,
            "refusal": refusal,
        },
        status=400 if form is not None and form.errors else 200,
    )
    # form-action governs the redirect after the consent post too, so the client's URI must be allowed.
    target = urlsplit(redirect_uri)
    source = f"{target.scheme}://{target.netloc}" if target.netloc else f"{target.scheme}:"
    response["Content-Security-Policy"] = f"{CONTENT_SECURITY_POLICY} {source}"
    return _no_store(response)


@csrf_exempt
@require_POST
def token(request: HttpRequest) -> JsonResponse:
    data = request.POST
    if data.get("grant_type") != "authorization_code":
        security_event("OAUTH_TOKEN_REJECTED", request=request, reason="unsupported_grant_type", status=400)
        return _oauth_error("unsupported_grant_type", "Only authorization_code is supported.")
    try:
        code = signing.loads(data.get("code", ""), salt=CODE_SALT, max_age=CODE_SECONDS)
    except signing.BadSignature:
        security_event("OAUTH_TOKEN_REJECTED", request=request, reason="invalid_or_expired_code", status=400)
        return _oauth_error("invalid_grant", "The code is invalid or expired.")
    verifier = data.get("code_verifier", "")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    if (
        _client_digest(data.get("client_id", "")) != code["c"]
        or data.get("redirect_uri") != code["r"]
        or not VERIFIER.match(verifier)
        or not hmac.compare_digest(challenge, code["p"])
    ):
        security_event("OAUTH_TOKEN_REJECTED", request=request, reason="pkce_or_client_mismatch", status=400)
        return _oauth_error("invalid_grant", "The code does not match this client, redirect URI or verifier.")
    user = None
    actor = audit_actor_id.set(code["u"])  # The client is anonymous; the key is the person's own.
    try:
        with transaction.atomic():
            # Password changes, MFA enrollment and key issuance all take this lock.
            user = lock_user(code["u"])
            if not hmac.compare_digest(code.get("a", ""), _user_auth_digest(user)):
                security_event(
                    "OAUTH_TOKEN_REJECTED",
                    request=request,
                    actor=user,
                    reason="credentials_changed",
                    status=400,
                )
                return _oauth_error(
                    "invalid_grant", "The code is no longer valid after an account credential change."
                )
            # Before any refusal: a replayed code may have leaked, and the key it already issued stops
            # working even when the person can get no new one (RFC 6749 4.1.2).
            issued = AccessToken.objects.filter(key_id=code["k"], user=user, kind=AccessTokenKind.MCP).first()
            if issued is not None:
                issued.revoke(user)
                security_event(
                    "OAUTH_CODE_REPLAY",
                    request=request,
                    actor=user,
                    reason="code_already_used",
                    status=400,
                    audit=True,
                )
                return _oauth_error("invalid_grant", "The code was already used.")
            if refusal := _refusal(user):
                security_event(
                    "OAUTH_TOKEN_REJECTED", request=request, actor=user, reason="access_refused", status=403
                )
                return _oauth_error("access_denied", refusal, status=403)
            key, raw = AccessToken.issue(
                user=user,
                kind=AccessTokenKind.MCP,
                name=code["n"],
                days=code["d"],
                allow_write=code["w"],
                created_by=user,
                key_id=code["k"],
            )
    except get_user_model().DoesNotExist:
        security_event("OAUTH_TOKEN_REJECTED", request=request, reason="unknown_user", status=403)
        return _oauth_error("access_denied", "Unknown user.", status=403)
    except IntegrityError:
        if user is None:
            raise
        issued = AccessToken.objects.filter(key_id=code["k"], user=user, kind=AccessTokenKind.MCP).first()
        if issued is None:
            raise
        # A replayed code may have leaked; the key it already issued stops working (RFC 6749 4.1.2).
        issued.revoke(user)
        security_event(
            "OAUTH_CODE_REPLAY",
            request=request,
            actor=user,
            reason="code_already_used_race",
            status=400,
            audit=True,
        )
        return _oauth_error("invalid_grant", "The code was already used.")
    finally:
        audit_actor_id.reset(actor)
    return _no_store(
        JsonResponse(
            {
                "access_token": raw,
                "token_type": "Bearer",
                "expires_in": int((key.expires_at - key.created_at).total_seconds()),
            }
        )
    )
