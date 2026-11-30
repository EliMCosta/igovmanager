from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from inspect import currentframe
from threading import Barrier
from urllib.parse import urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.test import Client, override_settings
from django.urls import reverse
from django.views.debug import get_exception_reporter_filter

from core.auth import LDAPBackend
from core.local_accounts import PASSWORD_CHANGE_NEXT_SESSION_KEY
from core.models import AuditEvent, Role, ServiceAccount, UserIdentity, UserIdentitySource
from governance.forms import ResponsibleForm
from governance.serializers import ResponsibleSerializer
from governance.services.audit_presentation import action_label

pytestmark = pytest.mark.django_db

INITIAL_PASSWORD = "Initial-Local-Password!2026"
PERSONAL_PASSWORD = "Personal-Updated-Password!2026"
SECOND_PASSWORD = "Another-Strong-Password!2026"


def _assert_report_masks_passwords(request, *field_names):
    with override_settings(DEBUG=False):
        reporter = get_exception_reporter_filter(request)
        reported_post = reporter.get_post_parameters(request)
        for name in field_names:
            assert reported_post[name] == reporter.cleansed_substitute
        assert not dict(reporter.get_traceback_frame_variables(request, currentframe()))


def _create_local_user_via_form(
    client,
    *,
    username: str = "carla.local",
    password: str = INITIAL_PASSWORD,
    password_confirm: str | None = None,
    account_type: str = UserIdentitySource.LOCAL,
    first_name: str = "Carla",
    last_name: str = "Local",
    email: str = "carla@example.gov.br",
    is_active: bool = True,
    registration: str = "",
):
    payload = {
        "account_type": account_type,
        "username": username,
        "first_name": first_name,
        "last_name": last_name,
        "email": email,
        "password": password,
        "password_confirm": password if password_confirm is None else password_confirm,
        "registration": registration,
    }
    if is_active:
        payload["is_active"] = "on"
    return client.post(reverse("management:responsible-create"), payload)


def test_admin_creates_local_user_with_forced_first_login_password_change(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = _create_local_user_via_form(client, username="carla.local", registration="REG-42")

    assert response.status_code == 302
    _assert_report_masks_passwords(response.wsgi_request, "password", "password_confirm")
    user = get_user_model().objects.get(username="carla.local")
    assert urlsplit(response.url).path == reverse("management:user-detail", args=[user.pk])
    assert user.has_usable_password()
    assert user.check_password(INITIAL_PASSWORD)
    identity = user.identity_metadata
    assert identity.source == UserIdentitySource.LOCAL
    assert identity.must_change_password is True
    assert identity.registration == "REG-42"

    event = AuditEvent.objects.filter(action="settings.user.saved", object_id=str(user.pk)).latest("id")
    assert event.after["identity_source"] == UserIdentitySource.LOCAL
    assert event.after["password_change_required"] is True
    assert INITIAL_PASSWORD not in str(event.after)
    assert INITIAL_PASSWORD not in str(event.metadata)

    detail = client.get(reverse("management:user-detail", args=[user.pk]))
    assert detail.status_code == 200
    assert b"Local account" in detail.content
    assert b"Change required on next sign-in" in detail.content


def test_default_create_remains_passwordless_local_reference(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = client.post(
        reverse("management:responsible-create"),
        {
            "username": "ref.person",
            "first_name": "Ref",
            "last_name": "Person",
            "email": "ref@example.gov.br",
            "is_active": "on",
        },
    )

    assert response.status_code == 302
    user = get_user_model().objects.get(username="ref.person")
    assert not user.has_usable_password()
    assert user.identity_metadata.source == UserIdentitySource.REFERENCE
    assert user.identity_metadata.must_change_password is False


@pytest.mark.parametrize(
    ("kwargs", "error_field", "expected_fragment"),
    [
        ({"password": "", "password_confirm": ""}, "password", "Enter an initial password"),
        (
            {"password": INITIAL_PASSWORD, "password_confirm": ""},
            "password_confirm",
            "Confirm the initial password",
        ),
        (
            {"password": INITIAL_PASSWORD, "password_confirm": "Different-Password!2026"},
            "password_confirm",
            "match",
        ),
        ({"password": "short", "password_confirm": "short"}, "password", "14 characters"),
        (
            {"password": "12345678901234", "password_confirm": "12345678901234"},
            "password",
            "numeric",
        ),
        (
            {
                "username": "carla.similarity",
                "password": "carla.similarity123",
                "password_confirm": "carla.similarity123",
            },
            "password",
            "similar",
        ),
        (
            {
                "account_type": UserIdentitySource.REFERENCE,
                "password": INITIAL_PASSWORD,
                "password_confirm": INITIAL_PASSWORD,
            },
            "password",
            "Select Local account",
        ),
    ],
)
def test_local_user_creation_validates_passwords_and_account_type(
    client, user_factory, kwargs, error_field, expected_fragment
):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    response = _create_local_user_via_form(client, **kwargs)

    assert response.status_code == 200
    form = response.context["form"]
    assert error_field in form.errors
    assert any(expected_fragment.lower() in message.lower() for message in form.errors[error_field])
    assert not get_user_model().objects.filter(username=kwargs.get("username", "carla.local")).exists()


def test_local_user_creation_rejects_case_insensitive_duplicate_username(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    user_factory(username="existing.user")
    client.force_login(admin)

    response = _create_local_user_via_form(client, username="Existing.User")

    assert response.status_code == 200
    assert "username" in response.context["form"].errors


@pytest.mark.parametrize("via_api", [False, True], ids=["management", "api"])
def test_rename_checks_normalized_username_and_excludes_self(client, user_factory, via_api):
    client.force_login(user_factory(role=Role.ADMIN))
    user_factory(username="existing.user")
    target = user_factory(username="editable.user")

    def rename(username):
        if via_api:
            return client.patch(
                f"/api/v1/settings/users/{target.pk}/",
                {"username": username},
                content_type="application/json",
            )
        return client.post(
            reverse("management:responsible-edit", args=[target.pk]),
            {"username": username, "is_active": "on"},
        )

    def assert_name_rejected(username):
        rejected = rename(username)
        if via_api:
            assert rejected.status_code == 400
            assert "username" in rejected.json()["error"]["detail"]
        else:
            assert rejected.status_code == 200
            assert "username" in rejected.context["form"].errors

    # Fullwidth E normalizes to E in Django's login form.
    assert_name_rejected("Ｅxisting.User")
    target.refresh_from_db()
    assert target.username == "editable.user"

    assert rename("Editable.User").status_code == (200 if via_api else 302)
    target.refresh_from_db()
    assert target.username == "Editable.User"

    # Case variants already present before the policy must still allow unrelated profile edits.
    user_factory(username="editable.user")
    assert rename(target.username).status_code == (200 if via_api else 302)

    # A raw legacy value that normalizes to a different stored identifier is a rename.
    get_user_model().objects.filter(pk=target.pk).update(username="Ｅditable.User")
    assert_name_rejected("Ｅditable.User")


@pytest.mark.parametrize("via_api", [False, True], ids=["management", "api"])
def test_pending_profile_edit_preserves_rotated_password(client, user_factory, via_api):
    client.force_login(user_factory(role=Role.ADMIN))
    assert _create_local_user_via_form(client).status_code == 302
    user = get_user_model().objects.get(username="carla.local")
    data = {"username": user.username, "first_name": "Updated", "is_active": True}
    if via_api:
        profile = ResponsibleSerializer(instance=user, data=data, partial=True)
    else:
        profile = ResponsibleForm(instance=user, data=data)
    assert profile.is_valid(), profile.errors

    client.force_login(user)
    rotated = client.post(
        reverse("password-change"),
        {
            "old_password": INITIAL_PASSWORD,
            "new_password1": PERSONAL_PASSWORD,
            "new_password2": PERSONAL_PASSWORD,
        },
    )
    assert rotated.status_code == 302
    profile.save()
    user.refresh_from_db()
    assert user.first_name == "Updated"
    assert user.check_password(PERSONAL_PASSWORD)
    assert not user.identity_metadata.must_change_password


def test_non_admin_cannot_create_local_user(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    client.force_login(viewer)

    response = _create_local_user_via_form(client, username="blocked.local")

    assert response.status_code == 403
    assert not get_user_model().objects.filter(username="blocked.local").exists()


def test_edit_form_hides_account_type_and_password_and_preserves_local_source(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="edit.local").status_code == 302
    target = get_user_model().objects.get(username="edit.local")

    get_resp = client.get(reverse("management:responsible-edit", args=[target.pk]))
    assert get_resp.status_code == 200
    form = get_resp.context["form"]
    assert "account_type" not in form.fields
    assert "password" not in form.fields
    assert "password_confirm" not in form.fields

    post_resp = client.post(
        reverse("management:responsible-edit", args=[target.pk]),
        {
            "username": target.username,
            "first_name": "Updated",
            "last_name": "Local",
            "email": "updated@example.gov.br",
            "is_active": "on",
            "registration": "REG-99",
        },
    )
    assert post_resp.status_code == 302
    target.refresh_from_db()
    assert target.first_name == "Updated"
    assert target.check_password(INITIAL_PASSWORD)
    assert target.identity_metadata.source == UserIdentitySource.LOCAL
    assert target.identity_metadata.must_change_password is True


def test_user_list_filters_by_local_account_origin(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="filter.local").status_code == 302
    ref_user = user_factory(username="filter.ref")
    ldap_user = user_factory(username="filter.ldap")
    UserIdentity.objects.filter(user=ldap_user).update(source=UserIdentitySource.LDAP)

    response = client.get(reverse("management:user-list"), {"source": UserIdentitySource.LOCAL})

    assert response.status_code == 200
    usernames = {item.username for item in response.context["page"]}
    assert "filter.local" in usernames
    assert ref_user.username not in usernames
    assert ldap_user.username not in usernames


def test_first_login_enforces_password_change_without_totp_and_redirects_to_safe_next(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="first.local").status_code == 302
    local_user = get_user_model().objects.get(username="first.local")
    UserIdentity.objects.filter(user=local_user).update(preferred_language="en")

    # Open a second session for the same user to verify password change invalidates other sessions.
    other_client = Client()
    other_client.force_login(local_user)

    user_client = Client()
    next_url = reverse("management:my-access")
    login_resp = user_client.post(
        f"{reverse('login')}?next={next_url}",
        {"username": "first.local", "password": INITIAL_PASSWORD, "next": next_url},
    )
    assert login_resp.status_code == 302
    assert login_resp.url == reverse("password-change")
    assert user_client.session[PASSWORD_CHANGE_NEXT_SESSION_KEY] == next_url

    # Blocked from management, admin, API, and HTMX until password is changed.
    assert user_client.get(reverse("management:my-access")).url == reverse("password-change")
    assert user_client.get("/admin/").url == reverse("password-change")
    api_resp = user_client.get("/api/v1/schema/")
    assert api_resp.status_code == 403
    assert api_resp.json() == {"detail": "Password change is required."}
    htmx_resp = user_client.get(reverse("management:my-access"), HTTP_HX_REQUEST="true")
    assert htmx_resp.status_code == 204
    assert htmx_resp["HX-Redirect"] == reverse("password-change")
    assert user_client.get(reverse("session-status")).status_code == 401
    assert user_client.get(reverse("health")).status_code == 200

    # Forced password change page renders standalone layout (with Sign out, without management sidebar).
    page = user_client.get(reverse("password-change"))
    assert page.status_code == 200
    assert b"Set your personal password" in page.content
    assert b"managementSidebar" not in page.content

    # Rejects reusing the initial password.
    same_resp = user_client.post(
        reverse("password-change"),
        {
            "old_password": INITIAL_PASSWORD,
            "new_password1": INITIAL_PASSWORD,
            "new_password2": INITIAL_PASSWORD,
        },
    )
    assert same_resp.status_code == 200
    assert "new_password2" in same_resp.context["form"].errors

    # Rejects wrong current password.
    wrong_resp = user_client.post(
        reverse("password-change"),
        {
            "old_password": "Wrong-Initial-Password!2026",
            "new_password1": PERSONAL_PASSWORD,
            "new_password2": PERSONAL_PASSWORD,
        },
    )
    assert wrong_resp.status_code == 200
    assert "old_password" in wrong_resp.context["form"].errors

    # Accepts valid new password, unlocks access, keeps current session, invalidates other session.
    ok_resp = user_client.post(
        reverse("password-change"),
        {
            "old_password": INITIAL_PASSWORD,
            "new_password1": PERSONAL_PASSWORD,
            "new_password2": PERSONAL_PASSWORD,
        },
    )
    assert ok_resp.status_code == 302
    assert ok_resp.url == next_url
    _assert_report_masks_passwords(ok_resp.wsgi_request, "old_password", "new_password1", "new_password2")

    local_user.refresh_from_db()
    assert local_user.check_password(PERSONAL_PASSWORD)
    assert local_user.identity_metadata.must_change_password is False
    assert user_client.get(next_url).status_code == 200

    # Other session's auth hash is now stale so it is redirected to login.
    other_resp = other_client.get(next_url)
    assert other_resp.status_code == 302
    assert other_resp.url.startswith(reverse("login"))

    event = AuditEvent.objects.filter(
        action="settings.user.password_changed",
        object_id=str(local_user.pk),
        actor=local_user,
    ).latest("id")
    assert event.metadata == {"username": "first.local", "forced": True}
    assert PERSONAL_PASSWORD not in str(event.metadata)
    assert INITIAL_PASSWORD not in str(event.metadata)
    assert action_label("settings.user.password_changed") == "Password changed"

    # Admin detail page now shows Configured.
    detail = client.get(reverse("management:user-detail", args=[local_user.pk]))
    assert b"Configured" in detail.content
    assert b"Change required on next sign-in" not in detail.content


def test_forced_password_change_ignores_unsafe_external_next_and_allows_logout(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="safe.next").status_code == 302
    local_user = get_user_model().objects.get(username="safe.next")
    UserIdentity.objects.filter(user=local_user).update(preferred_language="en")

    user_client = Client()
    login_resp = user_client.post(
        f"{reverse('login')}?next=https://evil.example/steal",
        {"username": "safe.next", "password": INITIAL_PASSWORD, "next": "https://evil.example/steal"},
    )
    assert login_resp.status_code == 302
    assert login_resp.url == reverse("password-change")

    # Can sign out before changing password.
    logout_resp = user_client.post(reverse("logout"))
    assert logout_resp.status_code == 302
    assert "_auth_user_id" not in user_client.session

    # Sign in again and complete forced change -> falls back to LOGIN_REDIRECT_URL.
    user_client.post(reverse("login"), {"username": "safe.next", "password": INITIAL_PASSWORD})
    done_resp = user_client.post(
        reverse("password-change"),
        {
            "old_password": INITIAL_PASSWORD,
            "new_password1": PERSONAL_PASSWORD,
            "new_password2": PERSONAL_PASSWORD,
        },
    )
    assert done_resp.status_code == 302
    assert done_resp.url == reverse("management:index")


def test_voluntary_self_service_password_change_and_menu_visibility(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="voluntary.local").status_code == 302
    local_user = get_user_model().objects.get(username="voluntary.local")
    UserIdentity.objects.filter(user=local_user).update(must_change_password=False, preferred_language="en")

    user_client = Client()
    user_client.force_login(local_user)

    my_access = user_client.get(reverse("management:my-access"))
    assert my_access.status_code == 200
    assert reverse("password-change").encode() in my_access.content

    change_page = user_client.get(reverse("password-change"))
    assert change_page.status_code == 200
    assert b"managementSidebar" in change_page.content

    post_resp = user_client.post(
        reverse("password-change"),
        {
            "old_password": INITIAL_PASSWORD,
            "new_password1": SECOND_PASSWORD,
            "new_password2": SECOND_PASSWORD,
        },
    )
    assert post_resp.status_code == 302
    assert post_resp.url == reverse("management:my-access")

    local_user.refresh_from_db()
    assert local_user.check_password(SECOND_PASSWORD)
    event = AuditEvent.objects.filter(
        action="settings.user.password_changed", object_id=str(local_user.pk)
    ).latest("id")
    assert event.metadata == {"username": "voluntary.local", "forced": False}


def test_password_change_form_verifies_old_hash_without_saving(user_factory, settings, monkeypatch):
    from django.contrib.auth.hashers import PBKDF2PasswordHasher, verify_password

    from core.forms import LocalPasswordChangeForm

    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.PBKDF2PasswordHasher"]
    user = user_factory()
    user.password = PBKDF2PasswordHasher().encode(INITIAL_PASSWORD, "test-salt", iterations=100)
    assert verify_password(INITIAL_PASSWORD, user.password) == (True, True)

    def unexpected_save(*args, **kwargs):
        pytest.fail("Credential validation must not save the user")

    monkeypatch.setattr(user, "save", unexpected_save)
    form = LocalPasswordChangeForm(
        user=user,
        data={
            "old_password": INITIAL_PASSWORD,
            "new_password1": SECOND_PASSWORD,
            "new_password2": SECOND_PASSWORD,
        },
    )
    assert form.is_valid(), form.errors


def test_non_local_users_cannot_access_password_change_or_see_link(client, user_factory):
    # LDAP user
    ldap_user = user_factory(role=Role.VIEWER, username="ldap.person")
    ldap_user.set_unusable_password()
    ldap_user.save(update_fields=["password"])
    UserIdentity.objects.filter(user=ldap_user).update(source=UserIdentitySource.LDAP)
    client.force_login(ldap_user, backend="core.auth.LDAPBackend")
    my_access = client.get(reverse("management:my-access"))
    assert reverse("password-change").encode() not in my_access.content
    assert client.get(reverse("password-change")).status_code == 403

    # Passwordless reference user
    ref_user = user_factory(role=Role.VIEWER, username="ref.nopass")
    ref_user.set_unusable_password()
    ref_user.save(update_fields=["password"])
    client.force_login(ref_user)
    assert reverse("password-change").encode() not in client.get(reverse("management:my-access")).content
    assert client.get(reverse("password-change")).status_code == 403

    # Service account
    admin = user_factory(role=Role.ADMIN)
    sa = ServiceAccount.provision(owner=admin, username="svc.bot", display_name="Bot", purpose="Sync")
    sa.user.set_password(INITIAL_PASSWORD)
    sa.user.save(update_fields=["password"])
    client.force_login(sa.user)
    assert client.get(reverse("password-change")).status_code == 403


def test_ldap_cannot_bind_or_overwrite_existing_local_account(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    assert _create_local_user_via_form(client, username="shared.login").status_code == 302

    with pytest.raises(ImproperlyConfigured, match="conflicts with a local account"):
        LDAPBackend._resolve_directory_user(
            {"uid": "shared.login"},
            provider="corporate",
            subject="ldap-subject-999",
        )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_simultaneous_first_password_changes_have_one_winner(client, user_factory, monkeypatch):
    from core import views

    client.force_login(user_factory(role=Role.ADMIN))
    assert _create_local_user_via_form(client).status_code == 302
    user = get_user_model().objects.get(username="carla.local")
    sessions = [Client(), Client()]
    for session in sessions:
        session.force_login(user)

    # Both requests have authenticated with the same initial password before either takes the lock.
    ready = Barrier(2)
    lock_user = views.lock_user

    def simultaneous_lock(pk):
        ready.wait(timeout=15)
        return lock_user(pk)

    monkeypatch.setattr(views, "lock_user", simultaneous_lock)

    def submit(session, new_password):
        try:
            response = session.post(
                reverse("password-change"),
                {
                    "old_password": INITIAL_PASSWORD,
                    "new_password1": new_password,
                    "new_password2": new_password,
                },
            )
            return response.status_code
        finally:
            connections.close_all()

    passwords = [PERSONAL_PASSWORD, SECOND_PASSWORD]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(submit, sessions, passwords))
    assert sorted(statuses) == [200, 302]
    user.refresh_from_db()
    assert user.check_password(passwords[statuses.index(302)])
    assert not user.identity_metadata.must_change_password
    events = AuditEvent.objects.filter(action="settings.user.password_changed", actor=user)
    assert events.get().metadata["forced"] is True
