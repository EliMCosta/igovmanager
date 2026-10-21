from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessToken,
    AccessTokenKind,
    AuditEvent,
    GovernanceSettings,
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    Role,
    RoleAssignment,
    ServiceAccount,
)
from core.positions import save_position
from tests.support.access_tokens import bearer, mcp_key, service_token
from tests.support.client import refused_post

pytestmark = pytest.mark.django_db
SUPPLIERS = "/api/v1/portfolio/suppliers/"


def test_service_token_reads_with_its_roles_and_only_writes_when_allowed(client, user_factory):
    owner = user_factory(role=Role.ADMIN)
    token, raw = service_token(owner)
    assert raw.startswith(f"gtc_sa_{token.key_id}_")
    assert raw.split("_", 3)[3] not in token.hashed_secret

    assert client.get(SUPPLIERS, **bearer(raw)).status_code == 200
    payload = {"legal_name": "Global supplier", "tax_id": "AB-1", "tax_country": "US"}
    assert client.post(SUPPLIERS, payload, content_type="application/json", **bearer(raw)).status_code == 403

    token.allow_write = True
    token.save()
    created = client.post(SUPPLIERS, payload, content_type="application/json", **bearer(raw))
    assert created.status_code == 201, created.content
    event = AuditEvent.objects.filter(object_id=created.json()["id"], action="CREATE").get()
    assert (event.actor, event.source, event.metadata["access_key"]) == (token.user, "API", token.key_id)
    token.refresh_from_db()
    assert token.last_used_at is not None


def test_service_token_without_roles_sees_nothing(client, user_factory):
    _token, raw = service_token(user_factory(role=Role.ADMIN), role=None)
    response = client.get(SUPPLIERS, **bearer(raw))
    assert response.status_code == 403 or not response.json()["results"]


@pytest.mark.parametrize(
    "state", ["expired", "revoked", "inactive_user", "inactive_owner", "owner_not_admin"]
)
def test_unusable_service_tokens_are_rejected(client, user_factory, state):
    owner = user_factory(role=Role.ADMIN)
    token, raw = service_token(owner)
    if state == "expired":
        AccessToken.objects.filter(pk=token.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    elif state == "revoked":
        token.revoke(owner)
    elif state == "inactive_user":
        token.user.is_active = False
        token.user.save()
    elif state == "inactive_owner":
        owner.is_active = False
        owner.save()
    else:
        RoleAssignment.objects.filter(user=owner).delete()
    response = client.get(SUPPLIERS, **bearer(raw))
    assert response.status_code == 401
    assert response["WWW-Authenticate"].startswith("Bearer")


def test_forged_and_malformed_tokens_are_rejected(client, user_factory):
    token, raw = service_token(user_factory(role=Role.ADMIN))
    for candidate in (raw[:-1] + ("A" if raw[-1] != "A" else "B"), f"gtc_sa_{token.key_id}_", "garbage"):
        assert client.get(SUPPLIERS, **bearer(candidate)).status_code == 401


def test_superuser_tokens_are_rejected(client, user_factory):
    root = user_factory(superuser=True)
    _token, raw = mcp_key(root)
    assert client.get(SUPPLIERS, **bearer(raw)).status_code == 401


def test_each_kind_only_reaches_its_own_surface(client, user_factory):
    _token, service = service_token(user_factory(role=Role.ADMIN))
    assert (
        client.post(reverse("mcp"), {}, content_type="application/json", **bearer(service)).status_code == 403
    )
    _key, personal = mcp_key(user_factory(role=Role.CONTRACT_MANAGER))
    assert client.get(SUPPLIERS, **bearer(personal)).status_code == 200  # MCP tool calls re-enter here
    assert client.get("/api/v1/settings/users/", **bearer(personal)).status_code == 403


def test_bearer_requests_need_no_csrf_and_override_the_session(user_factory):
    from django.test import Client

    browser = Client(enforce_csrf_checks=True)
    browser.force_login(user_factory(role=None))
    token, raw = service_token(user_factory(role=Role.ADMIN), allow_write=True)
    payload = {"legal_name": "Supplier", "tax_id": "AB-2", "tax_country": "US"}
    response = browser.post(SUPPLIERS, payload, content_type="application/json", **bearer(raw))
    assert response.status_code == 201, response.content
    assert AuditEvent.objects.get(object_id=response.json()["id"], action="CREATE").actor == token.user


def test_service_accounts_cannot_sign_in_and_owner_is_permanent(client, user_factory):
    owner, other = user_factory(role=Role.ADMIN), user_factory(role=Role.ADMIN)
    account = ServiceAccount.provision(owner=owner, username="svc-a", display_name="A", purpose="Sync")
    account.user.set_password("correct-horse-battery-staple")
    account.user.save()
    response = client.post(
        reverse("login"), {"username": "svc-a", "password": "correct-horse-battery-staple"}
    )
    assert "_auth_user_id" not in client.session
    assert b"Service accounts cannot sign in" in response.content
    account.owner = other
    with pytest.raises(Exception, match="cannot be transferred"):
        account.save()


def test_admin_provisions_an_account_and_only_the_owner_issues_tokens(client, user_factory):
    owner, other = user_factory(role=Role.ADMIN), user_factory(role=Role.ADMIN)
    client.force_login(owner)
    created = client.post(
        reverse("management:service-account-create"),
        {"username": "ERP", "display_name": "ERP", "purpose": "Supplier sync"},
    )
    account = ServiceAccount.objects.get(user__username="svc-erp")
    assert created.status_code == 302 and account.owner == owner
    assert account.user.identity_metadata.technical_account and not account.user.has_usable_password()
    issue_url = reverse("management:service-account-token-issue", args=[account.pk])
    issued = client.post(issue_url, {"name": "prod", "days": 90})
    assert issued.status_code == 200 and "no-store" in issued["Cache-Control"]
    token = AccessToken.objects.get(user=account.user)
    raw = issued.context["raw"]
    assert (
        raw.startswith(f"gtc_sa_{token.key_id}_")
        and raw not in client.get(issued.context["back_url"]).content.decode()
    )
    assert not token.allow_write

    client.force_login(other)
    assert (
        client.get(reverse("management:service-account-detail", args=[account.pk])).context["token_form"]
        is None
    )
    assert refused_post(client.post(issue_url, {"name": "mine", "days": 30}))
    assert AccessToken.objects.filter(user=account.user).count() == 1
    assert client.post(reverse("management:access-token-revoke", args=[token.pk])).status_code == 302
    token.refresh_from_db()
    assert token.revoked_by == other


def test_machine_access_settings_are_for_user_administrators_only(client, user_factory):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    for name in ("management:api-access", "management:service-account-create"):
        assert client.get(reverse(name)).status_code == 403
    assert client.post(reverse("management:mcp-access-toggle"), {"enabled": "1"}).status_code == 403
    client.force_login(user_factory(role=Role.ADMIN))
    assert client.get(reverse("management:api-access")).status_code == 200
    client.post(reverse("management:mcp-access-toggle"), {"enabled": "1"})
    assert GovernanceSettings.load().mcp_enabled


def test_people_manage_only_their_own_mcp_keys(client, user_factory):
    user, other = user_factory(role=Role.VIEWER), user_factory(role=Role.VIEWER)
    client.force_login(user)
    url = reverse("management:my-mcp-keys")
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": False})
    assert client.get(url).context["form"] is None
    assert client.post(url, {"name": "laptop", "days": 30}).status_code == 403
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": True})
    issued = client.post(url, {"name": "laptop", "days": 30, "allow_write": "on"})
    assert issued.status_code == 200 and "no-store" in issued["Cache-Control"]
    assert "claude mcp add --transport http govtic" in issued.context["claude_command"]
    key = AccessToken.objects.get(user=user, kind=AccessTokenKind.MCP)
    assert key.allow_write and key.created_by == user
    foreign, _raw = mcp_key(other)
    assert client.post(reverse("management:my-mcp-key-revoke", args=[foreign.pk])).status_code == 404
    assert client.post(reverse("management:my-mcp-key-revoke", args=[key.pk])).status_code == 302
    key.refresh_from_db()
    assert key.revoked_at is not None
    from governance.management_views.access_tokens import _personal_keys_allowed

    assert not _personal_keys_allowed(user_factory(superuser=True))


def test_personal_key_tabs_partition_states_and_keep_ownership(client, user_factory):
    user, other = user_factory(), user_factory()
    active, _ = mcp_key(user)
    expired, _ = mcp_key(user)
    boundary, _ = mcp_key(user)
    revoked, _ = mcp_key(user)
    revoked.revoke(user)
    foreign, _ = mcp_key(other)
    service, _ = AccessToken.issue(
        user=user,
        kind=AccessTokenKind.SERVICE,
        name="Other kind",
        days=30,
        allow_write=False,
        created_by=user,
    )
    now = timezone.now()
    AccessToken.objects.filter(pk=expired.pk).update(expires_at=now - timedelta(seconds=1))
    AccessToken.objects.filter(pk=boundary.pk).update(expires_at=now)
    client.force_login(user)
    url = reverse("management:my-mcp-keys")
    with patch("governance.management_views.access_tokens.timezone.now", return_value=now):
        response = client.get(url)
        assert response.context["selected_tab"] == "active"
        assert [key.pk for key in response.context["page"]] == [active.pk]
        inactive = client.get(url, {"tab": "inactive"})
        assert {key.pk for key in inactive.context["page"]} == {expired.pk, boundary.pk, revoked.pk}
        assert b"Expired" in inactive.content and b"Revoked" in inactive.content
        assert reverse("management:my-mcp-key-revoke", args=[revoked.pk]).encode() not in inactive.content
        assert client.get(url, {"tab": "unknown"}).context["selected_tab"] == "active"
    for result in (response, inactive):
        assert foreign.key_id.encode() not in result.content
        assert service.key_id.encode() not in result.content


def test_personal_keys_paginate_in_creation_order_with_stable_ties(client, user_factory):
    from html import unescape
    from re import findall
    from urllib.parse import parse_qs, urlsplit

    from core.list_filters import PAGE_SIZE

    user = user_factory()
    keys = [mcp_key(user)[0] for _ in range(PAGE_SIZE + 2)]
    now = timezone.now()
    # The oldest ID has the newest date; all remaining dates tie.
    AccessToken.objects.filter(user=user).update(created_at=now - timedelta(days=2), expires_at=now)
    AccessToken.objects.filter(pk=keys[0].pk).update(created_at=now - timedelta(days=1))
    expected = [keys[0].pk, *[key.pk for key in reversed(keys[1:])]]
    client.force_login(user)
    url = reverse("management:my-mcp-keys")
    response = client.get(url, {"tab": "inactive", "scope_unit": "all", "scope_mode": "subtree"})
    page = response.context["page"]
    assert page.paginator.per_page == 30
    assert [key.pk for key in page] == expected[:PAGE_SIZE]
    assert page.paginator.count == PAGE_SIZE + 2
    links = [unescape(href) for href in findall(r'href="([^"]+)"', response.content.decode())]
    next_link = next(href for href in links if parse_qs(urlsplit(href).query).get("page") == ["2"])
    query = parse_qs(urlsplit(next_link).query)
    assert query["tab"] == ["inactive"] and query["scope_unit"] == ["all"]
    assert query["scope_mode"] == ["subtree"]
    second = client.get(url + next_link)
    assert [key.pk for key in second.context["page"]] == expected[PAGE_SIZE:]
    tabs = second.content.decode().split('<nav class="ui-tabs', 1)[1].split("</nav>", 1)[0]
    tab_links = findall(r'href="([^"]+)"', tabs)
    assert len(tab_links) == 2
    assert all("page" not in parse_qs(urlsplit(unescape(href)).query) for href in tab_links)
    assert tabs.count('aria-current="page"') == 1
    for candidate, expected_page in [("invalid", 1), ("999", 2), ("0", 2)]:
        assert client.get(url, {"tab": "inactive", "page": candidate}).context["page"].number == expected_page


@pytest.mark.parametrize(
    "tab,message", [("active", b"No active keys."), ("inactive", b"No revoked or expired keys.")]
)
def test_personal_key_tabs_have_specific_empty_states(client, user_factory, tab, message):
    client.force_login(user_factory())
    response = client.get(reverse("management:my-mcp-keys"), {"tab": tab})
    assert message in response.content
    assert b'class="list-pagination' not in response.content


def test_inactive_key_tab_does_not_bypass_issue_limit_and_returns_to_active(client, user_factory):
    from tests.support.client import without_analysis

    user = user_factory()
    keys = [mcp_key(user)[0] for _ in range(5)]
    client.force_login(user)
    url = reverse("management:my-mcp-keys")
    inactive_url = f"{url}?tab=inactive&page=2"
    response = client.get(inactive_url)
    assert response.context["at_limit"] and response.context["form"] is None
    assert client.post(inactive_url, {"name": "too many", "days": 30}).status_code == 403
    revoked = client.post(reverse("management:my-mcp-key-revoke", args=[keys[0].pk]))
    assert without_analysis(revoked.url) == url
    assert not client.get(inactive_url).context["at_limit"]
    issued = client.post(inactive_url, {"name": "replacement", "days": 30})
    assert issued.status_code == 200 and issued.context["back_url"] == url
    assert AccessToken.objects.filter(user=user).active().count() == 5


def test_people_who_issued_or_revoked_tokens_can_still_be_deleted(user_factory):
    admin, person = user_factory(role=Role.ADMIN), user_factory(role=Role.VIEWER)
    key, _raw = mcp_key(person)
    key.revoke(admin)
    admin.delete()
    key.refresh_from_db()
    assert key.revoked_by is None
    person.delete()
    assert not AccessToken.objects.filter(pk=key.pk).exists()


def test_a_refused_deactivation_still_revokes_the_account_tokens(client, user_factory):
    owner = user_factory(role=Role.ADMIN)
    token, _raw = service_token(owner)
    unit = OrganizationUnit.objects.create(code="STI", name="Technology")
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI", name="IT Analyst")
    save_position(Position(unit=unit, career_position=career, occupant=token.user), [])
    client.force_login(owner)
    client.post(reverse("management:service-account-toggle", args=[token.user.service_account.pk]))
    token.refresh_from_db()
    token.user.refresh_from_db()
    assert token.user.is_active and token.revoked_by == owner


def test_resubmitting_the_new_key_form_issues_no_second_key(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": True})
    client.force_login(user)
    url = reverse("management:my-mcp-keys")
    data = {"name": "laptop", "days": 30, "key_id": client.get(url).context["form"]["key_id"].value()}
    assert client.post(url, data).status_code == 200
    assert client.post(url, data).status_code == 302
    assert list(AccessToken.objects.filter(user=user).values_list("key_id", flat=True)) == [data["key_id"]]


def test_mcp_access_is_on_by_default():
    GovernanceSettings.objects.filter(singleton=1).delete()
    assert GovernanceSettings.load().mcp_enabled


def test_mcp_migration_turns_access_on_once_with_audit_unless_switched_off():
    from importlib import import_module

    from django.db import connection
    from django.db.migrations.loader import MigrationLoader

    enable_mcp = import_module("core.migrations.0004_mcp_enabled_by_default").enable_mcp
    # Historical models, as inside the migration: their writes are not audited.
    apps = MigrationLoader(connection).project_state(("core", "0004_mcp_enabled_by_default")).apps
    rows = apps.get_model("core", "GovernanceSettings").objects
    pk = GovernanceSettings.load().pk
    rows.filter(pk=pk).update(mcp_enabled=False)
    enable_mcp(apps, None)
    assert GovernanceSettings.objects.get(pk=pk).mcp_enabled
    event = AuditEvent.objects.latest("id")
    assert (event.object_type, event.before, event.after) == (
        "core.governancesettings",
        {"mcp_enabled": False},
        {"mcp_enabled": True},
    )
    GovernanceSettings.objects.filter(pk=pk).update(mcp_enabled=False)  # audited, as the settings page
    enable_mcp(apps, None)
    assert not GovernanceSettings.objects.get(pk=pk).mcp_enabled
