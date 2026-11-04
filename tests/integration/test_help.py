from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import timezone

from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
from core.models import Role, TotpCredential, TotpEnrollmentAuthorization
from core.navigation import HELP_ANCHORS, ITEMS
from tests.support.frontend import Elements as Elements
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.paths import REPO_ROOT


@pytest.mark.django_db
def test_help_requires_login(client):
    response = client.get(reverse("management:help"))
    assert response.status_code == 302
    assert response.url == f"{reverse('login')}?next={reverse('management:help')}"


@pytest.mark.django_db
@pytest.mark.parametrize("role", [*Role.values, None])
def test_help_is_available_to_all_authenticated_roles(client, user_factory, role):
    client.force_login(user_factory(role=role))
    response = client.get(reverse("management:help"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "Help Center" in body
    assert 'class="help-link active"' in body
    assert response.context["management_navigation"]["breadcrumbs"][-1] == {
        "label": "Help Center",
        "current": True,
    }
    assert_references_resolve(body)
    guide = body[body.index('<div class="help-center">') :]
    for _, attrs in Elements(guide).elements:
        href = attrs.get("href", "")
        if href.startswith("/"):
            assert client.get(href).status_code == 200, (role, href)


@pytest.mark.django_db
def test_help_preserves_mfa_enforcement(client, user_factory):
    admin = user_factory(superuser=True)
    TotpEnrollmentAuthorization.objects.create(user=admin)
    client.force_login(admin)
    response = client.get(reverse("management:help"))
    assert response.status_code == 302
    assert response.url == reverse("totp-setup")

    TotpCredential.objects.create(user=admin, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
    response = client.get(reverse("management:help"))
    assert response.status_code == 302
    assert response.url.startswith(reverse("login"))

    client.force_login(admin)
    session = client.session
    session[MFA_VERIFIED_USER_SESSION_KEY] = str(admin.pk)
    session.save()
    assert client.get(reverse("management:help")).status_code == 200


@pytest.mark.django_db
def test_help_does_not_offer_restricted_shortcuts_without_capabilities(client, user_factory):
    client.force_login(user_factory(role=None))
    response = client.get(reverse("management:help"))
    guide = response.content.decode().split('<div class="help-center">', 1)[1]
    for route in (
        "management:settings-overview",
        "management:integration-list",
        "compliance:program-list",
    ):
        assert f'href="{reverse(route)}"' not in guide
    assert "GLPI integration and conflicts" in guide
    assert "Compliance programs and baselines" in guide
    assert client.post(reverse("management:help")).status_code == 405


@pytest.mark.django_db
def test_login_mentions_an_expired_session_only_to_a_browser_that_had_one(client, settings):
    login = reverse("login") + "?next=/manage/"
    assert "Your session expired" not in client.get(login).content.decode()
    client.cookies[settings.SESSION_COOKIE_NAME] = "stale"
    assert "Your session expired" in client.get(login).content.decode()


def test_every_destination_opens_an_existing_help_section():
    elements = Elements((REPO_ROOT / "templates/management/help.html").read_text()).elements
    sections = {attrs["id"] for _, attrs in elements if "id" in attrs}
    assert (
        sorted(anchor for anchor in HELP_ANCHORS.values() if anchor.removeprefix("#") not in sections) == []
    )
    assert sorted(set(ITEMS) - set(HELP_ANCHORS) - {"index", "help"}) == []
