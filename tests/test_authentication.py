from __future__ import annotations

import pyotp
import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError

from core.auth import LDAPBackend
from core.forms import TotpAuthenticationForm
from core.models import AuditEvent, Role, RoleAssignment


def test_totp_field_accepts_exactly_six_digits():
    field = TotpAuthenticationForm().fields["totp"]

    assert field.clean("123456") == "123456"
    assert field.widget.attrs["pattern"] == "[0-9]{6}"
    with pytest.raises(ValidationError, match="6 dígitos"):
        field.clean("12345678")
    with pytest.raises(ValidationError, match="6 dígitos"):
        field.clean("abcdef")


@pytest.mark.django_db
def test_local_superuser_requires_totp_on_management_and_admin_login(client, settings, user_factory):
    settings.LOCAL_ADMIN_TOTP_SECRET = pyotp.random_base32()
    admin = user_factory(superuser=True, username="contingencia")
    credentials = {"username": admin.username, "password": "correct-horse-battery-staple"}

    denied = client.post("/conta/entrar/", credentials)
    assert denied.status_code == 200
    assert not denied.wsgi_request.user.is_authenticated

    accepted = client.post(
        "/admin/login/?next=/admin/",
        {**credentials, "totp": pyotp.TOTP(settings.LOCAL_ADMIN_TOTP_SECRET).now(), "next": "/admin/"},
    )
    assert accepted.status_code == 302
    assert accepted.url == "/admin/"
    assert AuditEvent.objects.filter(action="AUTH_LOGIN", actor=admin).exists()


@pytest.mark.django_db
def test_failed_authentication_is_audited_without_password(client):
    client.post("/conta/entrar/", {"username": "desconhecido", "password": "segredo"})
    event = AuditEvent.objects.filter(action="AUTH_LOGIN_FAILED").latest("id")
    assert event.metadata["username"] == "desconhecido"
    assert "segredo" not in str(event.metadata)


@pytest.mark.django_db
def test_invalid_ldap_unit_mapping_never_becomes_a_global_role(settings, user_factory):
    user = user_factory(role=None)
    settings.LDAP_GROUP_ROLE_MAP = {
        "govtic-arquitetos": {"role": Role.SERVICE_ARCHITECT, "unit": "INEXISTENTE"}
    }

    with pytest.raises(ImproperlyConfigured, match="unidade 'INEXISTENTE' inexistente"):
        LDAPBackend._sync_roles(user, ["govtic-arquitetos"])

    assert not RoleAssignment.objects.filter(user=user).exists()
