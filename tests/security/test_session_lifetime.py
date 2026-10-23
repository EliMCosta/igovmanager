from time import time
from unittest.mock import patch

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import reverse

from core.models import Role, UserIdentity
from core.sessions import ACTIVE, STARTED
from tests.support.access_tokens import bearer, service_token

pytestmark = pytest.mark.django_db


def clocks(client, *, age=0, idle=0, **values):
    now = time()
    session = client.session
    session[STARTED] = now - age
    session[ACTIVE] = now - idle
    session.update(values)
    # Exercise the lifetime boundary even if some unrelated session write extended DB expiry.
    session.set_expiry(86400)
    session.save()
    return now


def test_session_policy_defaults(settings):
    assert settings.SESSION_IDLE_TIMEOUT == settings.SESSION_COOKIE_AGE == 1800
    assert settings.SESSION_ABSOLUTE_TIMEOUT == 28800
    assert settings.SESSION_EXPIRE_AT_BROWSER_CLOSE


def test_real_login_initializes_clocks_and_browser_cookie(client, user_factory):
    user = user_factory()
    response = client.post(
        reverse("login"), {"username": user.username, "password": "correct-horse-battery-staple"}
    )
    assert response.status_code == 302
    assert 0 <= time() - client.session[STARTED] < 5
    assert client.session[ACTIVE] == client.session[STARTED]
    assert not response.cookies["sessionid"]["expires"]


@pytest.mark.parametrize("age,idle", [(1800, 1800), (28800, 0), (28800, 1700)])
def test_exact_deadlines_reject_mutation_and_invalidate_replay(client, user_factory, age, idle):
    user = user_factory()
    client.force_login(user)
    now = clocks(client, age=age, idle=idle)
    key = client.session.session_key
    with patch("core.sessions.time", return_value=now):
        response = client.post(reverse("set-language"), {"language": "pt-br"})
    assert response.status_code == 302 and response.url.startswith(reverse("login"))
    assert UserIdentity.objects.get(user=user).preferred_language == "en"
    assert not Session.objects.filter(session_key=key).exists()
    client.cookies["sessionid"] = key
    assert client.get(reverse("session-status")).status_code == 401


@pytest.mark.parametrize(
    "field,value",
    [
        (STARTED, None),
        (ACTIVE, "bad"),
        (ACTIVE, float("inf")),
        (STARTED, float("nan")),
        (ACTIVE, 1e100),
    ],
)
def test_legacy_and_malformed_clocks_require_login(client, user_factory, field, value):
    client.force_login(user_factory())
    clocks(client, age=30, idle=10)
    session = client.session
    session[field] = value
    session.save()
    assert client.get(reverse("session-status")).status_code == 401


@pytest.mark.parametrize(
    "path,headers",
    [
        ("/account/session/", {}),
        ("/manage/help/", {"HTTP_HX_REQUEST": "true"}),
        ("/manage/help/", {"HTTP_SEC_FETCH_MODE": "same-origin"}),
        ("/api/v1/portfolio/suppliers/", {}),
    ],
)
def test_background_gets_do_not_renew_idle(client, user_factory, path, headers):
    client.force_login(user_factory())
    clocks(client, age=300, idle=200)
    before = client.session[ACTIVE]
    response = client.get(path, **headers)
    assert response.status_code == 200
    assert client.session[ACTIVE] == before


def test_activity_renews_idle_but_preserves_absolute_deadline(client, user_factory):
    client.force_login(user_factory())
    now = clocks(client, age=28700, idle=1200)
    started = client.session[STARTED]
    with patch("core.sessions.time", return_value=now):
        response = client.post(reverse("session-status"))
    assert response.status_code == 200
    assert response.json()["idle"] == 1800
    assert response.json()["absolute"] == 100
    assert client.session[STARTED] == started
    assert client.session.get_expiry_date().timestamp() == pytest.approx(started + 28800)


def test_csrf_rejection_cannot_renew_session(user_factory):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user_factory())
    clocks(client, age=300, idle=200)
    before = client.session[ACTIVE]
    assert client.post(reverse("session-status")).status_code == 403
    assert client.session[ACTIVE] == before
    state = client.get(reverse("session-status")).json()
    assert client.post(reverse("session-status"), HTTP_X_CSRFTOKEN=state["csrf"]).status_code == 200
    assert client.session[ACTIVE] > before


def test_drf_csrf_rejection_cannot_renew_session(user_factory):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    clocks(client, age=300, idle=200)
    before = client.session[ACTIVE]
    path = "/api/v1/portfolio/suppliers/"
    payload = {"legal_name": "Institutional supplier", "tax_id": "SESSION-1", "tax_country": "US"}
    assert client.post(path, payload).status_code == 403
    assert client.session[ACTIVE] == before
    state = client.get(reverse("session-status")).json()
    assert client.post(path, payload, HTTP_X_CSRFTOKEN=state["csrf"]).status_code == 201
    assert client.session[ACTIVE] > before


def test_session_writes_do_not_extend_absolute_limit(client, user_factory):
    user = user_factory()
    client.force_login(user)
    now = clocks(client, age=28799, idle=5)
    with patch("core.sessions.time", return_value=now):
        assert client.post(reverse("set-language"), {"language": "pt-br"}).status_code == 302
    with patch("core.sessions.time", return_value=now + 1):
        assert client.post(reverse("set-language"), {"language": "en"}).url.startswith(reverse("login"))
    assert UserIdentity.objects.get(user=user).preferred_language == "pt-br"


@pytest.mark.parametrize(
    "path,headers", [("/manage/help/", {"HTTP_HX_REQUEST": "true"}), ("/api/v1/portfolio/suppliers/", {})]
)
def test_expiry_is_machine_readable_without_page_redirect(client, user_factory, path, headers):
    client.force_login(user_factory())
    now = clocks(client, age=1800, idle=1800)
    with patch("core.sessions.time", return_value=now):
        response = client.get(path, **headers)
    assert response.status_code == 401
    assert response["X-Session-Expired"] == "1"
    assert "HX-Redirect" not in response


def test_bearer_authentication_remains_independent_of_expired_cookie(client, user_factory):
    owner = user_factory(role=Role.ADMIN)
    _token, raw = service_token(owner)
    client.force_login(user_factory())
    clocks(client, age=28801, idle=1801)
    before = client.session[ACTIVE]
    response = client.get("/api/v1/portfolio/suppliers/", **bearer(raw))
    assert response.status_code == 200
    assert client.session[ACTIVE] == before


def test_reauthentication_resets_clocks_and_other_browser_is_preserved(client, user_factory):
    user = user_factory()
    client.force_login(user)
    second = Client()
    second.force_login(user)
    clocks(client, age=28700, idle=10)
    assert (
        client.post(
            reverse("login"), {"username": user.username, "password": "correct-horse-battery-staple"}
        ).status_code
        == 302
    )
    assert 0 <= time() - client.session[STARTED] < 5
    assert second.get(reverse("session-status")).status_code == 200


def test_admin_shell_has_session_warning_only_after_mfa(client, user_factory):
    import pyotp
    from django.utils import timezone

    from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
    from core.models import TotpCredential

    user = user_factory(superuser=True)
    TotpCredential.objects.create(user=user, secret=pyotp.random_base32(), confirmed_at=timezone.now())
    client.force_login(user)
    assert client.get(reverse("session-status")).status_code == 401
    session = client.session
    session[MFA_VERIFIED_USER_SESSION_KEY] = str(user.pk)
    session.save()
    assert client.get(reverse("session-status")).status_code == 200
    response = client.get(reverse("admin:index"))
    assert response.status_code == 200
    assert b'id="session-dialog"' in response.content


def test_mfa_enrollment_preserves_absolute_login_clock(client, user_factory):
    import pyotp

    from core.encryption import decrypt
    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY
    from core.models import TotpEnrollmentAuthorization

    user = user_factory(superuser=True)
    TotpEnrollmentAuthorization.objects.create(user=user)
    response = client.post(
        reverse("login"), {"username": user.username, "password": "correct-horse-battery-staple"}
    )
    assert response.url == reverse("totp-setup")
    assert client.get(response.url).status_code == 200
    started = client.session[STARTED]
    secret = decrypt(client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["secret"])
    assert client.post(reverse("totp-setup"), {"totp": pyotp.TOTP(secret).now()}).status_code == 302
    assert client.session[STARTED] == started
