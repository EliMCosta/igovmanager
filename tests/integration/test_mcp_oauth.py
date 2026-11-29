import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pyotp
import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessToken, GovernanceSettings, Role, TotpCredential
from tests.support.access_tokens import mcp_key, rpc

pytestmark = pytest.mark.django_db

REDIRECT = "http://127.0.0.1:43123/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def register(client, uris):
    return client.post(
        reverse("oauth-register"),
        json.dumps({"client_name": "Codex", "redirect_uris": uris}),
        content_type="application/json",
    )


def exchange(client, client_id, code, verifier=VERIFIER):
    return client.post(
        reverse("oauth-token"),
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
    )


@pytest.mark.parametrize("mfa_enrolled", [False, True])
def test_oauth_flow_issues_a_personal_mcp_key(client, user_factory, mfa_enrolled):
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": True})
    challenge = client.post(reverse("mcp"), "{}", content_type="application/json")["WWW-Authenticate"]
    assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource"' in challenge
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == "http://testserver/mcp"
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["code_challenge_methods_supported"] == ["S256"]

    for bad in (
        "http://evil.example/callback",
        "http://[::1]:43123/callback",
        "https://trusted.example@evil.example/callback",
        "https://a.example; report-uri https://evil.example;/callback",
    ):
        assert register(client, [bad]).status_code == 400, bad
    client_id = register(client, [REDIRECT]).json()["client_id"]

    authorize = (
        server["authorization_endpoint"]
        + "?"
        + "&".join(
            f"{key}={value}"
            for key, value in {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "xyz",
                "resource": "http://testserver/mcp",
            }.items()
        )
    )
    assert client.get(authorize).status_code == 302  # Sign in first.
    user = user_factory(role=Role.CONTRACT_MANAGER)
    credentials = {"username": user.username, "password": "correct-horse-battery-staple"}
    if mfa_enrolled:
        secret = pyotp.random_base32()
        TotpCredential.objects.create(user=user, secret=secret, confirmed_at=timezone.now())
        credentials["totp"] = pyotp.TOTP(secret).now()
    assert client.post(reverse("login"), credentials).status_code == 302
    page = client.get(authorize)
    assert page.status_code == 200
    assert page["Content-Security-Policy"].endswith("form-action 'self' http://127.0.0.1:43123")

    def approve(**extra):
        approved = client.post(authorize, {"name": "Codex", "days": 30, **extra})
        query = parse_qs(urlsplit(approved["Location"]).query)
        assert approved["Location"].startswith(REDIRECT) and query["state"] == ["xyz"]
        return query["code"][0]

    # A posted key id is ignored, so a code can never name, and on replay revoke, another person's key.
    other, _ = mcp_key(user_factory(role=Role.CONTRACT_MANAGER))
    code = approve(key_id=other.key_id)
    resubmitted = approve()

    client.logout()
    assert exchange(client, client_id, code, verifier="w" * 64).json()["error"] == "invalid_grant"
    issued = exchange(client, client_id, code)
    assert issued.status_code == 200, issued.content
    assert "no-store" in issued["Cache-Control"]
    raw = issued.json()["access_token"]
    key = AccessToken.objects.get(user=user)
    assert key.key_id != other.key_id and not key.allow_write
    tools = {tool["name"] for tool in rpc(client, raw, "tools/list").json()["result"]["tools"]}
    assert "write" not in tools

    # A replayed code is refused and the key it issued stops working.
    assert exchange(client, client_id, code).json()["error"] == "invalid_grant"
    key.refresh_from_db()
    assert key.revoked_at is not None
    other.refresh_from_db()
    assert other.revoked_at is None
    # A resubmitted consent page issues its own key and leaves the first one alone.
    assert exchange(client, client_id, resubmitted).status_code == 200
    assert AccessToken.objects.filter(user=user).count() == 2
    assert 'resource_metadata="' in rpc(client, raw, "ping")["WWW-Authenticate"]


def test_denied_consent_goes_back_to_the_client_but_bad_requests_do_not(client, user_factory):
    client_id = register(client, [REDIRECT]).json()["client_id"]
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    url = reverse("management:mcp-oauth-authorize")
    base = {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT}
    # Registration is open, so a request that fails before consent stays here (no open redirect).
    bad = client.get(url, {**base, "response_type": "bogus"})
    assert bad.status_code == 400 and not bad.has_header("Location")
    assert client.get(url, base).status_code == 400
    pkce = {**base, "code_challenge": CHALLENGE, "code_challenge_method": "S256"}
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": False})
    assert "MCP access is turned off" in client.get(url, pkce).content.decode()
    assert client.get(url, {**pkce, "redirect_uri": "http://127.0.0.1:1/other"}).status_code == 400
    query = "&".join(f"{key}={value}" for key, value in pkce.items())
    assert "error=access_denied" in client.post(f"{url}?{query}", {"deny": "1"})["Location"]


def test_replayed_code_revokes_its_key_even_at_the_key_limit(client, user_factory):
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": True})
    user = user_factory(role=Role.CONTRACT_MANAGER)
    for _ in range(4):
        mcp_key(user)
    client_id = register(client, [REDIRECT]).json()["client_id"]
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    client.force_login(user)
    query = "&".join(f"{key}={value}" for key, value in params.items())
    approved = client.post(
        f"{reverse('management:mcp-oauth-authorize')}?{query}", {"name": "Codex", "days": 30}
    )
    code = parse_qs(urlsplit(approved["Location"]).query)["code"][0]
    client.logout()
    assert exchange(client, client_id, code).status_code == 200
    issued = AccessToken.objects.get(user=user, name="Codex")
    assert exchange(client, client_id, code).json()["error"] == "invalid_grant"
    issued.refresh_from_db()
    assert issued.revoked_at is not None
