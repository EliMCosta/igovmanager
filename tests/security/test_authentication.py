from __future__ import annotations

from io import StringIO
from unittest.mock import Mock, patch

import pyotp
import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from ldap3.core.exceptions import LDAPException

from core.audit import serialize_instance
from core.auth import LDAPBackend
from core.encryption import decrypt
from core.forms import TotpAuthenticationForm
from core.mfa import (
    MFA_ENROLLMENT_NEXT_SESSION_KEY,
    MFA_ENROLLMENT_SECRET_SESSION_KEY,
    MFA_VERIFIED_USER_SESSION_KEY,
    totp_provisioning_uri,
)
from core.models import (
    AssignmentSource,
    AuditEvent,
    Role,
    RoleAssignment,
    TotpCredential,
    TotpEnrollmentAuthorization,
)

PASSWORD = "correct-horse-battery-staple"


@pytest.mark.parametrize("result_code", [3, 4, 50, 52])
def test_ldap_group_search_rejects_failed_or_partial_results(settings, result_code):
    settings.LDAP_GROUP_BASE_DN = "ou=groups,dc=example,dc=org"
    connection = Mock()
    connection.result = {"result": result_code}
    connection.entries = [Mock(entry_dn="cn=managers,ou=groups,dc=example,dc=org")]
    with pytest.raises(LDAPException):
        LDAPBackend()._groups(connection, "uid=alice,dc=example,dc=org")


@pytest.mark.parametrize("group_dns", [[], [" CN=Managers,DC=example,DC=org "]])
def test_ldap_group_search_accepts_successful_empty_and_nonempty_results(settings, group_dns):
    settings.LDAP_GROUP_BASE_DN = "ou=groups,dc=example,dc=org"
    connection = Mock()
    connection.search.return_value = bool(group_dns)
    connection.result = {"result": 0}
    connection.entries = [Mock(entry_dn=dn) for dn in group_dns]
    assert LDAPBackend()._groups(connection, "uid=alice,dc=example,dc=org") == [
        dn.strip().casefold() for dn in group_dns
    ]


@pytest.mark.django_db
def test_ldap_resync_preserves_assignment_used_by_open_task(settings, user_factory):
    from work.models import Task

    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    assignment = user.role_assignments.get()
    assignment.source = AssignmentSource.LDAP
    assignment.save()
    task = Task.objects.create(
        assignee=user,
        title="Responsibility in progress",
        required_role=assignment.role,
        created_by=user,
        updated_by=user,
    )
    settings.LDAP_GROUP_ROLE_MAP = {"cn=managers": Role.GOVERNANCE_MANAGER}

    LDAPBackend._sync_roles(user, ["cn=managers"])

    assert user.role_assignments.get().pk == assignment.pk
    task.refresh_from_db()
    assert task.assignee == user


@pytest.mark.django_db
def test_ldap_resync_removes_obsolete_roles_and_preserves_manual_roles(settings, user_factory):
    user = user_factory(role=Role.VIEWER)
    manual = user.role_assignments.get()
    obsolete = RoleAssignment.objects.create(
        user=user, role=Role.SERVICE_ARCHITECT, source=AssignmentSource.LDAP
    )
    settings.LDAP_GROUP_ROLE_MAP = {"cn=managers": Role.GOVERNANCE_MANAGER}

    LDAPBackend._sync_roles(user, ["cn=managers"])

    assert user.role_assignments.filter(pk=manual.pk).exists()
    assert not user.role_assignments.filter(pk=obsolete.pk).exists()
    assert user.role_assignments.filter(role=Role.GOVERNANCE_MANAGER, source=AssignmentSource.LDAP).exists()


@pytest.mark.django_db
def test_ldap_required_role_removal_is_configuration_failure_and_rolls_back(settings, user_factory):
    from work.models import Task

    user = user_factory(role=Role.GOVERNANCE_MANAGER)
    assignment = user.role_assignments.get()
    assignment.source = AssignmentSource.LDAP
    assignment.save()
    Task.objects.create(
        assignee=user,
        title="Open task",
        required_role=assignment.role,
        created_by=user,
        updated_by=user,
    )
    settings.LDAP_GROUP_ROLE_MAP = {}

    with pytest.raises(ImproperlyConfigured):
        LDAPBackend._sync_roles(user, [])

    assert user.role_assignments.get().pk == assignment.pk


def _admin_credentials(admin, *, totp: str = "") -> dict[str, str]:
    return {"username": admin.username, "password": PASSWORD, "totp": totp}


def _start_enrollment(client, admin, *, next_url: str = "/manage/governance/overview/") -> str:
    TotpEnrollmentAuthorization.objects.get_or_create(user=admin)
    response = client.post(
        f"/account/login/?next={next_url}",
        {**_admin_credentials(admin), "next": next_url},
    )
    assert response.status_code == 302
    assert response.url == "/account/mfa/setup/"
    setup = client.get(response.url)
    assert setup.status_code == 200
    return decrypt(client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["secret"])


def _different_totp(secret: str) -> str:
    totp = pyotp.TOTP(secret)
    candidate = "000000"
    while totp.verify(candidate, valid_window=1):
        candidate = f"{(int(candidate) + 1) % 1_000_000:06d}"
    return candidate


def test_totp_field_accepts_exactly_six_digits():
    field = TotpAuthenticationForm().fields["totp"]

    assert field.clean("123456") == "123456"
    assert field.widget.attrs["pattern"] == "[0-9]{6}"
    with pytest.raises(ValidationError, match="6 digits"):
        field.clean("12345678")
    with pytest.raises(ValidationError, match="6 digits"):
        field.clean("abcdef")


@pytest.mark.django_db
def test_first_local_superuser_login_is_restricted_until_enrollment(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    TotpEnrollmentAuthorization.objects.create(user=admin)

    response = client.post("/account/login/", _admin_credentials(admin))

    assert response.status_code == 302
    assert response.url == "/account/mfa/setup/"
    assert client.session[MFA_ENROLLMENT_NEXT_SESSION_KEY] == "/manage/"
    assert client.get("/manage/governance/overview/").url == "/account/mfa/setup/"
    assert client.get("/admin/").url == "/account/mfa/setup/"

    api_response = client.get("/api/v1/schema/")
    assert api_response.status_code == 403
    assert api_response.json() == {"detail": "MFA setup is required."}
    assert client.get("/account/health/").status_code == 200

    logout = client.post("/account/logout/")
    assert logout.status_code == 302
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_admin_login_also_redirects_first_access_to_enrollment(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    TotpEnrollmentAuthorization.objects.create(user=admin)

    response = client.post(
        "/admin/login/?next=/admin/",
        {**_admin_credentials(admin), "next": "/admin/"},
    )

    assert response.status_code == 302
    assert response.url == "/account/mfa/setup/"
    assert client.session[MFA_ENROLLMENT_NEXT_SESSION_KEY] == "/admin/"


@pytest.mark.django_db
def test_enrollment_shows_matching_qr_and_manual_secret_then_unlocks_access(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    secret = _start_enrollment(client, admin, next_url="/admin/")
    grouped_secret = " ".join(secret[index : index + 4] for index in range(0, len(secret), 4))

    setup = client.get("/account/mfa/setup/")
    assert grouped_secret.encode() in setup.content
    assert b"GovTIC" in setup.content
    provisioning_uri = totp_provisioning_uri(admin, secret)
    parsed_totp = pyotp.parse_uri(provisioning_uri)
    assert parsed_totp.secret == secret
    assert parsed_totp.issuer == "GovTIC"
    assert parsed_totp.name == admin.username

    with patch("core.views.qrcode.make", wraps=__import__("qrcode").make) as make_qr:
        qr_response = client.get("/account/mfa/setup/qr.svg")
    assert qr_response.status_code == 200
    assert qr_response["Content-Type"] == "image/svg+xml"
    assert "no-store" in qr_response["Cache-Control"]
    assert make_qr.call_args.args[0] == provisioning_uri

    invalid = client.post(
        "/account/mfa/setup/",
        {"totp": _different_totp(secret)},
    )
    assert invalid.status_code == 200
    assert b"Invalid TOTP code" in invalid.content
    assert not TotpCredential.objects.filter(user=admin).exists()

    code = pyotp.TOTP(secret).now()
    accepted = client.post("/account/mfa/setup/", {"totp": code})
    assert accepted.status_code == 302
    assert accepted.url == "/admin/"

    credential = TotpCredential.objects.get(user=admin)
    assert credential.secret == secret
    assert credential.confirmed_at is not None
    assert not TotpEnrollmentAuthorization.objects.filter(user=admin).exists()
    assert client.session[MFA_VERIFIED_USER_SESSION_KEY] == str(admin.pk)
    assert MFA_ENROLLMENT_SECRET_SESSION_KEY not in client.session
    assert client.get("/admin/").status_code == 200

    event = AuditEvent.objects.get(action="MFA_TOTP_ENROLLED", actor=admin)
    serialized = serialize_instance(credential)
    assert serialized["secret"].startswith("<protected:")
    assert secret not in str(event.metadata)
    assert code not in str(event.metadata)


@pytest.mark.django_db
def test_expired_or_concurrent_enrollment_never_overwrites_a_credential(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    secret = _start_enrollment(client, admin)

    session = client.session
    session.pop(MFA_ENROLLMENT_SECRET_SESSION_KEY)
    session.save()
    expired = client.post("/account/mfa/setup/", {"totp": pyotp.TOTP(secret).now()})
    assert expired.status_code == 302
    assert expired.url == "/account/mfa/setup/"
    assert not TotpCredential.objects.filter(user=admin).exists()

    replacement = client.get("/account/mfa/setup/")
    assert replacement.status_code == 200
    replacement_secret = decrypt(client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["secret"])
    TotpCredential.objects.create(
        user=admin,
        secret=pyotp.random_base32(),
        confirmed_at=timezone.now(),
    )
    concurrent = client.post(
        "/account/mfa/setup/",
        {"totp": pyotp.TOTP(replacement_secret).now()},
    )
    assert concurrent.status_code == 302
    assert concurrent.url == "/account/login/"
    assert TotpCredential.objects.get(user=admin).secret != replacement_secret
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_configured_local_superuser_requires_totp_on_both_login_pages(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    secret = pyotp.random_base32()
    TotpCredential.objects.create(user=admin, secret=secret, confirmed_at=timezone.now())

    assert b'class="login-totp mb-3">' in client.get("/account/login/").content  # collapsed by default
    denied = client.post("/account/login/", _admin_credentials(admin))
    assert denied.status_code == 200
    assert not denied.wsgi_request.user.is_authenticated
    assert b'class="login-totp mb-3" open>' in denied.content

    wrong = client.post(
        "/admin/login/?next=/admin/",
        {**_admin_credentials(admin, totp=_different_totp(secret)), "next": "/admin/"},
    )
    assert wrong.status_code == 200
    assert not wrong.wsgi_request.user.is_authenticated

    accepted = client.post(
        "/admin/login/?next=/admin/",
        {**_admin_credentials(admin, totp=pyotp.TOTP(secret).now()), "next": "/admin/"},
    )
    assert accepted.status_code == 302
    assert accepted.url == "/admin/"
    assert client.session[MFA_VERIFIED_USER_SESSION_KEY] == str(admin.pk)
    assert AuditEvent.objects.filter(action="AUTH_LOGIN", actor=admin).exists()

    client.post("/account/logout/")
    next_counter = pyotp.TOTP(secret).timecode(timezone.now()) + 1
    management_login = client.post(
        "/account/login/",
        _admin_credentials(admin, totp=pyotp.TOTP(secret).generate_otp(next_counter)),
    )
    assert management_login.status_code == 302
    assert management_login.url == "/manage/"


@pytest.mark.django_db
def test_configured_superuser_session_without_totp_verification_must_login_again(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")
    TotpCredential.objects.create(
        user=admin,
        secret=pyotp.random_base32(),
        confirmed_at=timezone.now(),
    )
    client.force_login(admin)

    response = client.get("/manage/governance/overview/")

    assert response.status_code == 302
    assert response.url == "/account/login/?next=%2Fmanage%2Fgovernance%2Foverview%2F"
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_existing_superuser_without_enrollment_authorization_fails_closed(client, user_factory):
    admin = user_factory(superuser=True, username="contingency")

    response = client.post("/account/login/", _admin_credentials(admin))

    assert response.status_code == 200
    assert b"explicit administrative redefinition" in response.content
    assert not response.wsgi_request.user.is_authenticated
    assert not TotpCredential.objects.filter(user=admin).exists()

    client.force_login(admin)
    blocked = client.get("/manage/governance/overview/")
    assert blocked.status_code == 302
    assert blocked.url == "/account/login/"
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_totp_verification_survives_switching_from_an_authenticated_user(client, user_factory):
    current_user = user_factory(username="manager")
    admin = user_factory(superuser=True, username="contingency")
    secret = pyotp.random_base32()
    TotpCredential.objects.create(user=admin, secret=secret, confirmed_at=timezone.now())
    client.force_login(current_user)

    response = client.post(
        "/account/login/",
        _admin_credentials(admin, totp=pyotp.TOTP(secret).now()),
    )

    assert response.status_code == 302
    assert response.url == "/manage/"
    assert client.session["_auth_user_id"] == str(admin.pk)
    assert client.session[MFA_VERIFIED_USER_SESSION_KEY] == str(admin.pk)
    assert client.get("/admin/").status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("next_url", "landing"),
    [
        ("", "/manage/"),
        ("/admin/", "/admin/"),
        ("/manage/portfolio/contracts/", "/manage/portfolio/contracts/"),
        ("https://attacker.example/manage/", "/manage/"),
    ],
)
def test_role_admin_and_ldap_style_superuser_are_not_in_totp_scope(client, user_factory, next_url, landing):
    role_admin = user_factory(role=Role.ADMIN, username="manager")
    response = client.post(
        f"/account/login/?next={next_url}",
        {"username": role_admin.username, "password": PASSWORD, "next": next_url},
    )
    assert response.status_code == 302
    assert response.url == landing

    client.post("/account/logout/")
    ldap_superuser = user_factory(superuser=True, username="ldap-admin")
    ldap_superuser.set_unusable_password()
    ldap_superuser.save(update_fields=["password"])
    client.force_login(ldap_superuser)
    assert client.get("/manage/governance/overview/").status_code == 200


@pytest.mark.django_db
def test_bootstrap_preserves_mfa_unless_reset_is_explicit(monkeypatch):
    monkeypatch.setenv("LOCAL_ADMIN_USERNAME", "contingency")
    monkeypatch.setenv("LOCAL_ADMIN_PASSWORD", PASSWORD)
    monkeypatch.delenv("LOCAL_ADMIN_TOTP_SECRET", raising=False)
    output = StringIO()

    call_command("bootstrap_admin", stdout=output)

    admin = get_user_model().objects.get(username="contingency")
    assert admin.is_superuser and admin.is_staff and admin.check_password(PASSWORD)
    assert not TotpCredential.objects.filter(user=admin).exists()
    assert TotpEnrollmentAuthorization.objects.filter(user=admin).exists()
    assert "first login" in output.getvalue()

    credential = TotpCredential.objects.create(
        user=admin,
        secret=pyotp.random_base32(),
        confirmed_at=timezone.now(),
    )
    call_command("bootstrap_admin", stdout=StringIO())
    assert TotpCredential.objects.filter(pk=credential.pk).exists()
    assert not TotpEnrollmentAuthorization.objects.filter(user=admin).exists()

    call_command("bootstrap_admin", "--reset-mfa", stdout=StringIO())
    assert not TotpCredential.objects.filter(user=admin).exists()
    assert TotpEnrollmentAuthorization.objects.filter(user=admin).exists()
    reset_event = AuditEvent.objects.filter(action="MFA_TOTP_RESET").latest("id")
    assert reset_event.source == "SYSTEM"
    assert reset_event.metadata == {
        "username": "contingency",
        "credential_existed": True,
    }


@pytest.mark.django_db
def test_bootstrap_requires_explicit_reset_for_existing_account_without_mfa(monkeypatch):
    admin = get_user_model().objects.create_user(
        username="contingency",
        password="previous-password-longer-than-14-characters",
        is_staff=True,
        is_superuser=True,
    )
    monkeypatch.setenv("LOCAL_ADMIN_USERNAME", admin.username)
    monkeypatch.setenv("LOCAL_ADMIN_PASSWORD", PASSWORD)

    with pytest.raises(CommandError, match="--reset-mfa"):
        call_command("bootstrap_admin", stdout=StringIO())

    admin.refresh_from_db()
    assert admin.check_password("previous-password-longer-than-14-characters")
    assert not TotpEnrollmentAuthorization.objects.filter(user=admin).exists()
    assert not AuditEvent.objects.filter(
        action="EMERGENCY_ADMIN_CONFIGURED",
        object_id=str(admin.pk),
    ).exists()

    call_command("bootstrap_admin", "--reset-mfa", stdout=StringIO())
    admin.refresh_from_db()
    assert admin.check_password(PASSWORD)
    assert TotpEnrollmentAuthorization.objects.filter(user=admin).exists()


@pytest.mark.django_db
def test_failed_authentication_is_audited_without_password(client):
    client.post("/account/login/", {"username": "unknown", "password": "secret-value"})
    event = AuditEvent.objects.filter(action="AUTH_LOGIN_FAILED").latest("id")
    assert event.metadata["username"] == "unknown"
    assert "secret-value" not in str(event.metadata)


@pytest.mark.django_db
def test_invalid_ldap_unit_mapping_never_becomes_a_global_role(settings, user_factory):
    user = user_factory(role=None)
    settings.LDAP_GROUP_ROLE_MAP = {"govtic-architects": {"role": Role.SERVICE_ARCHITECT, "unit": "MISSING"}}

    with pytest.raises(ImproperlyConfigured, match="missing unit 'MISSING'"):
        LDAPBackend._sync_roles(user, ["govtic-architects"])

    assert not RoleAssignment.objects.filter(user=user).exists()


@pytest.mark.django_db
def test_ldap_conflicting_auditor_and_compliance_roles_are_rejected(settings, user_factory):
    user = user_factory(role=Role.SERVICE_ARCHITECT)
    settings.LDAP_GROUP_ROLE_MAP = {
        "govtic-auditors": Role.AUDITOR,
        "govtic-compliance": Role.COMPLIANCE_MANAGER,
    }

    with pytest.raises(ImproperlyConfigured, match="incompatible"):
        LDAPBackend._sync_roles(user, ["govtic-auditors", "govtic-compliance"])

    assignments = list(RoleAssignment.objects.filter(user=user).values_list("role_id", "source"))
    assert assignments == [(Role.SERVICE_ARCHITECT, AssignmentSource.LOCAL)]


def _race_with_audit_lock_holder(user, contender, holder_then=lambda: None):
    """Run contender while another transaction holds the audit lock with an event naming user.

    The holder commits (after holder_then) only once contender waits for the audit lock, so a
    contender that locked the user row first deadlocks with the holder's writes on that row.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import close_old_connections, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("The audit trail serializes appends with a PostgreSQL advisory lock.")
    audit_locked = Event()

    def run(work):
        close_old_connections()
        try:
            work()
            return "ok"
        finally:
            close_old_connections()

    def holder():
        with transaction.atomic():
            AuditEvent.append(action="WORKFLOW", object_type="test.workflow", actor=user)
            audit_locked.set()
            deadline = time.monotonic() + 10
            with connection.cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                        " AND classid = 0 AND objid = 734821047 AND objsubid = 1"
                    )
                    if cursor.fetchone():
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("The contender never waited for the audit lock.")
            holder_then()

    def waiting_contender():
        assert audit_locked.wait(10)
        with transaction.atomic():
            contender()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [executor.submit(run, holder), executor.submit(run, waiting_contender)]
        assert [result.result(timeout=30) for result in results] == ["ok", "ok"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_directory_login_does_not_deadlock_with_the_users_own_audited_write():
    from core.models import UserIdentity, UserIdentitySource

    user = get_user_model().objects.create(username="directory.actor")
    UserIdentity.objects.filter(user=user).update(
        source=UserIdentitySource.LDAP, provider="directory", subject="stable-subject"
    )

    def login():
        directory_user, _ = LDAPBackend._resolve_directory_user(
            {"uid": [user.username]}, provider="directory", subject="stable-subject"
        )
        directory_user.first_name = "Synced"
        directory_user.save()

    _race_with_audit_lock_holder(user, login)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_role_assignment_does_not_deadlock_with_a_save_of_the_same_user():
    from core.models import AccessRole

    user = get_user_model().objects.create(username="assigned.actor")
    role = AccessRole.objects.create(code="LOCK_ORDER_TEST", name="Lock order test")

    def save_user():
        user.refresh_from_db()
        user.first_name = "Concurrent"
        user.save()

    _race_with_audit_lock_holder(
        user,
        lambda: RoleAssignment(user=user, role=role, source=AssignmentSource.LOCAL).save(),
        holder_then=save_user,
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_user_upsert_does_not_deadlock_with_a_save_of_the_same_user():
    user = get_user_model().objects.create(username="upserted.actor")

    def save_user():
        user.refresh_from_db()
        user.last_name = "Saved"
        user.save(update_fields=["last_name"])

    _race_with_audit_lock_holder(
        user,
        lambda: get_user_model().objects.update_or_create(pk=user.pk, defaults={"first_name": "Upsert"}),
        holder_then=save_user,
    )
