import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.auth_throttle import _keys, client_address
from core.encryption import decrypt, encrypt
from core.models import AuthenticationThrottle, BackgroundJob, TotpCredential, TotpEnrollmentAuthorization
from integrations.models import GLPIConnection, GLPIWebhookSubscription, WebhookEvent

PASSWORD = "correct-horse-battery-staple"
pytestmark = pytest.mark.django_db


@pytest.fixture
def glpi():
    return GLPIConnection.objects.create(
        name="Secure GLPI", base_url="https://glpi.example", version="11", webhook_secret="s" * 48
    )


@pytest.mark.parametrize("password", ["", None])
def test_incomplete_login_never_clears_account_failures(client, user_factory, password):
    user = user_factory(username="lockout-account")
    for _ in range(4):
        client.post(reverse("login"), {"username": user.username, "password": "wrong"})
    data = {"username": user.username}
    if password is not None:
        data["password"] = password
    client.post(reverse("login"), data)
    request = RequestFactory().get("/")
    key = _keys(request, user.username)[0][0]
    record = AuthenticationThrottle.objects.get(pk=key)
    assert record.failures == 5
    assert record.blocked_until > timezone.now()


def test_wrong_password_shows_only_the_sign_in_error_and_logout_confirms(client, user_factory):
    user = user_factory(username="banner-account")
    page = client.post(reverse("login"), {"username": user.username, "password": "wrong"}).content.decode()
    assert "error-summary" in page and "Review the indicated fields" not in page

    client.force_login(user)
    response = client.post(reverse("logout"), follow=True)
    assert "You have signed out." in response.content.decode()


def test_server_error_page_shows_the_request_id():
    from core.views import error_500

    request = RequestFactory().get("/manage/")
    request.request_id = "0f1e2d3c-request"
    body = error_500(request).content.decode()
    assert "0f1e2d3c-request" in body and reverse("management:index") in body


def test_throttle_canonicalization_and_proxy_boundary(settings):
    req = RequestFactory().get("/", REMOTE_ADDR="192.0.2.1", HTTP_X_REAL_IP="198.51.100.8")
    assert _keys(req, "ａｌｉｃｅ")[0] == _keys(req, "alice")[0]
    assert client_address(req) == "192.0.2.1"
    settings.AUTH_TRUSTED_PROXY_CIDRS = ["192.0.2.0/24"]
    assert client_address(req) == "198.51.100.8"
    req.META["HTTP_X_REAL_IP"] = "invalid, ip"
    assert client_address(req) == "192.0.2.1"


def test_nonstaff_cannot_login_via_admin(client, user_factory):
    user = user_factory()
    response = client.post("/admin/login/", {"username": user.username, "password": PASSWORD})
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


def test_ciphertext_roundtrip_rotation_and_fail_closed(glpi, settings):
    from django.contrib.sessions.backends.db import SessionStore

    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY

    session = SessionStore()
    session[MFA_ENROLLMENT_SECRET_SESSION_KEY] = {
        "authorization": "fixture",
        "secret": encrypt("pending-seed"),
    }
    session.create()
    with connection.cursor() as cursor:
        cursor.execute("SELECT webhook_secret FROM integrations_glpiconnection WHERE name = %s", [glpi.name])
        stored = cursor.fetchone()[0]
    assert stored.startswith("v1:") and "s" * 48 not in stored
    assert decrypt(stored) == glpi.webhook_secret
    old_keys = settings.CREDENTIAL_ENCRYPTION_KEYS
    new_key = Fernet.generate_key().decode()
    settings.CREDENTIAL_ENCRYPTION_KEYS = [new_key, *old_keys]
    call_command("rotate_credential_keys", verbosity=0)
    settings.CREDENTIAL_ENCRYPTION_KEYS = [new_key]
    glpi.refresh_from_db()
    assert glpi.webhook_secret == "s" * 48
    rotated_session = SessionStore(session_key=session.session_key)
    assert decrypt(rotated_session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["secret"]) == "pending-seed"
    for corrupt in ("plaintext", stored[:-2] + "xx"):
        with pytest.raises(ImproperlyConfigured):
            decrypt(corrupt)
    settings.CREDENTIAL_ENCRYPTION_KEYS = []
    with pytest.raises(ImproperlyConfigured):
        encrypt("secret")


def test_expired_authorization_blocks_login(client, user_factory):
    user = user_factory(superuser=True)
    TotpEnrollmentAuthorization.objects.create(user=user, expires_at=timezone.now() - timedelta(seconds=1))
    client.post(reverse("login"), {"username": user.username, "password": PASSWORD})
    assert "_auth_user_id" not in client.session


def test_pending_secret_is_encrypted_and_attempts_are_bounded(client, user_factory):
    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY

    user = user_factory(superuser=True)
    authorization = TotpEnrollmentAuthorization.objects.create(user=user)
    client.force_login(user)
    client.get(reverse("totp-setup"))
    pending = client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]
    assert pending["authorization"] == str(authorization.pk)
    assert pending["secret"].startswith("v1:")
    assert len(decrypt(pending["secret"])) == 32
    for _ in range(5):
        client.post(reverse("totp-setup"), {"totp": "malformed"})
    authorization.refresh_from_db()
    assert authorization.failures == 5
    assert not TotpCredential.objects.filter(user=user).exists()
    assert "_auth_user_id" not in client.session


def _webhook(client, url, secret, payload, **headers):
    body = json.dumps(payload).encode()
    stamp = str(int(time.time()))
    signature = hmac.new(secret.encode(), body + stamp.encode(), hashlib.sha256).hexdigest()
    return client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_TIMESTAMP=stamp,
        HTTP_X_GLPI_SIGNATURE=signature,
        **headers,
    )


def test_delivery_headers_do_not_bypass_replay_guard(client, glpi):
    url = reverse("integrations:glpi-webhook", args=[glpi.pk])
    with patch("time.time", return_value=time.time()):
        assert (
            _webhook(
                client,
                url,
                glpi.webhook_secret,
                {"itemtype": "Computer", "id": 1},
                HTTP_X_GLPI_DELIVERY="first",
            ).status_code
            == 202
        )
        result = _webhook(
            client, url, glpi.webhook_secret, {"itemtype": "Computer", "id": 1}, HTTP_X_GLPI_DELIVERY="second"
        )
    assert result.json()["duplicate"]
    assert WebhookEvent.objects.count() == 1
    assert BackgroundJob.objects.filter(job_type="glpi.process_webhook").count() == 1


def test_native_subscription_binds_routing_to_credential(client, glpi):
    computer = GLPIWebhookSubscription.objects.create(connection=glpi, item_type="Computer")
    ticket = GLPIWebhookSubscription.objects.create(connection=glpi, item_type="Ticket")
    url = reverse("integrations:glpi-subscription-webhook", args=[glpi.pk, computer.pk])
    other_url = reverse("integrations:glpi-subscription-webhook", args=[glpi.pk, ticket.pk])
    payload = {"event": "item_update", "item": {"id": 1}}
    assert _webhook(client, url, computer.secret, payload).status_code == 202
    assert WebhookEvent.objects.get().payload["itemtype"] == "Computer"
    assert _webhook(client, other_url, computer.secret, payload).status_code == 401
    assert _webhook(client, url, computer.secret, {**payload, "itemtype": "Ticket"}).status_code == 400
    assert _webhook(client, url + "?itemtype=Ticket", computer.secret, payload).status_code == 400


def test_sync_admission_reuses_active_and_allows_later_jobs(glpi):
    from core.admission import AdmissionLimited
    from integrations.services import request_connection_sync

    first = request_connection_sync(glpi, request_id="a")
    assert request_connection_sync(glpi, request_id="b").pk == first.pk
    first.status = "DONE"
    first.save()
    with pytest.raises(AdmissionLimited):
        request_connection_sync(glpi)
    BackgroundJob.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(minutes=6))
    assert request_connection_sync(glpi).pk != first.pk


@pytest.mark.parametrize("address", ["169.254.169.254", "224.0.0.1", "64:ff9b::a00:1", "2002:a00:1::", "::"])
def test_outbound_rejects_forbidden_answers_even_for_private_origin(address):
    from core.outbound import resolve_destination

    with patch("core.outbound.socket.getaddrinfo", return_value=[(0, 0, 0, "", (address, 443))]):
        with pytest.raises(ValidationError):
            resolve_destination("https://glpi.example", allowed=set(), private={"https://glpi.example"})


@pytest.mark.locale("en")
def test_artifact_snapshot_is_verified_and_independent(tmp_path, user_factory, unit):
    from django.core.files.base import ContentFile

    from core.models import Role
    from governance.release_models import TechnicalDocument
    from governance.services.artifacts import ArtifactIntegrityError, verified_artifact
    from governance.services.releases import approve_version, create_version

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = TechnicalDocument.objects.create(code="secure-doc", title="Test", unit=unit, owner=actor)
    version = create_version(actor=actor, target=document, label="1.0.0")
    version.file.save("content.bin", ContentFile(b"verified"), save=False)
    version.sha256 = hashlib.sha256(b"verified").hexdigest()
    version.size = 8
    version.save()
    snapshot = verified_artifact(version)
    with version.file.open("wb") as artifact:
        artifact.write(b"tampered")
    assert snapshot.read() == b"verified"
    snapshot.close()
    with pytest.raises(ArtifactIntegrityError):
        verified_artifact(version)
    with pytest.raises(ValidationError, match="reviewer"):
        approve_version(actor=actor, version=version)


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_real_tls_connection_uses_pinned_ip_and_original_sni(tmp_path, settings, monkeypatch, address):
    import datetime
    import socket
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import httpx
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from integrations.glpi import GLPIError, _bounded_request

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pinned.example")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("pinned.example")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "ca.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers["Host"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"verified TLS")

        def log_message(self, *args):
            pass

    class FixtureServer(HTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET

    server = FixtureServer((address, 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    tls.set_servername_callback(lambda sock, name, context: seen.append(name))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"https://pinned.example:{server.server_port}"
    settings.GLPI_ALLOWED_PRIVATE_ORIGINS = {origin}
    settings.GLPI_ALLOWED_ORIGINS = set()
    settings.GLPI_CA_BUNDLE = str(cert_path)
    original_resolve = socket.getaddrinfo
    dns_calls = []

    def resolve(host, port, *args, **kwargs):
        dns_calls.append(host)
        if host == "pinned.example":
            assert dns_calls.count(host) == 1, "hostname must not be resolved again at connect time"
            host = address
        return original_resolve(host, port, *args, **kwargs)

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    try:
        with patch("socket.getaddrinfo", side_effect=resolve):
            response = _bounded_request("GET", origin + "/artifact", timeout=httpx.Timeout(2), verify=True)
        assert response.content == b"verified TLS"
        assert seen == ["pinned.example", f"pinned.example:{server.server_port}"]
        assert dns_calls.count("pinned.example") == 1
        settings.GLPI_CA_BUNDLE = ""
        with patch("integrations.glpi.validate_outbound_url", return_value=address):
            with pytest.raises(GLPIError):
                _bounded_request("GET", origin, timeout=httpx.Timeout(2), verify=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_enrollment_reset_invalidates_existing_qr_session(client, user_factory):
    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY

    user = user_factory(superuser=True)
    authorization = TotpEnrollmentAuthorization.objects.create(user=user)
    client.force_login(user)
    client.get(reverse("totp-setup"))
    pending = client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]
    authorization.delete()
    TotpEnrollmentAuthorization.objects.create(user=user)
    assert client.get(reverse("totp-setup-qr")).status_code == 410
    response = client.post(reverse("totp-setup"), {"totp": "000000"})
    assert response.status_code == 302
    assert not TotpCredential.objects.filter(user=user).exists()
    client.get(reverse("totp-setup"))
    assert client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]["authorization"] != pending["authorization"]


def test_export_admission_rejects_without_orphan_request(user_factory):
    from core.admission import AdmissionLimited
    from core.models import Role
    from governance.models import ExportRequest
    from governance.services.exports import request_export

    actor = user_factory(role=Role.CONTRACT_MANAGER)
    request_export(actor=actor, format="CSV")
    request_export(actor=actor, format="CSV")
    with pytest.raises(AdmissionLimited):
        request_export(actor=actor, format="CSV")
    assert ExportRequest.objects.filter(requested_by=actor).count() == 2


def test_csv_limit_rejected_before_persisting_upload(user_factory, settings):
    from governance.models import ImportBatch
    from governance.services.imports import ImportLimitExceeded, create_import_upload

    settings.MAX_IMPORT_ROWS = 1
    content = b"number;year;supplier_name;object\n1;2026;Supplier;First\n2;2026;Supplier;Second\n"
    with pytest.raises(ImportLimitExceeded):
        create_import_upload(content, "over-limit.csv", user_factory())
    assert not ImportBatch.objects.exists()


def test_secret_views_and_serialization_do_not_disclose_credentials(client, user_factory, glpi):
    from core.audit import serialize_instance
    from core.models import Role
    from integrations.serializers import GLPIConnectionSerializer

    actor = user_factory(role=Role.ADMIN)
    actor.is_staff = True
    actor.save()
    glpi.access_token = "private-access-token-never-render"
    glpi.refresh_token = "private-refresh-token-never-render"
    glpi.save()
    assert "webhook_secret" not in GLPIConnectionSerializer(glpi).data
    assert glpi.webhook_secret not in json.dumps(serialize_instance(glpi))
    client.force_login(actor)
    response = client.get(reverse("admin:integrations_glpiconnection_change", args=[glpi.pk]))
    assert response.status_code == 200
    assert glpi.access_token.encode() not in response.content
    assert glpi.refresh_token.encode() not in response.content
    assert glpi.webhook_secret.encode() not in response.content
    assert b'name="verify_tls"' not in response.content
    assert client.get(reverse("admin:integrations_glpiwebhooksubscription_add")).status_code == 200


def test_webhook_provisioning_secret_is_returned_only_on_create(client, user_factory, glpi):
    from core.models import Role

    actor = user_factory(role=Role.ADMIN)
    client.force_login(actor)
    url = "/api/v1/settings/integrations/webhook-subscriptions/"
    response = client.post(url, {"connection": str(glpi.pk), "item_type": "Computer"})
    assert response.status_code == 201
    secret = response.json()["secret"]
    assert "no-store" in response["Cache-Control"]
    listed = client.get(url)
    assert listed.status_code == 200 and secret.encode() not in listed.content
    client.logout()
    assert client.post(url, {"connection": str(glpi.pk), "item_type": "Ticket"}).status_code == 403


RETENTION_SCENARIOS = {
    "retention_zero": "0",
    "retention_negative": "-30",
    "retention_under_the_date_window": "7",  # date events would start a record's date twice
    "retention_configured": "8",
}


@pytest.mark.parametrize(
    "scenario",
    [
        "missing_secret",
        "missing_key_ring",
        "invalid_ldap",
        "empty_bind_password",
        "plain_ldap",
        "valid_default",
        "explicit_development",
        *RETENTION_SCENARIOS,
    ],
)
def test_security_configuration_fails_closed_in_subprocess(scenario):
    import os
    import subprocess
    import sys

    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("DJANGO_", "LDAP_", "CREDENTIAL_ENCRYPTION_"))
    }
    env.update(
        DJANGO_SECRET_KEY="isolated-configuration-check-key",
        POSTGRES_PASSWORD="isolated-test-password",
        CREDENTIAL_ENCRYPTION_KEYS=Fernet.generate_key().decode(),
    )
    if scenario == "missing_secret":
        env.pop("DJANGO_SECRET_KEY")
    elif scenario == "missing_key_ring":
        env.pop("CREDENTIAL_ENCRYPTION_KEYS")
    elif scenario == "invalid_ldap":
        env["LDAP_URI"] = "http://directory.example"
    elif scenario == "empty_bind_password":
        env.update(LDAP_URI="ldaps://directory.example", LDAP_BIND_DN="cn=service")
    elif scenario == "plain_ldap":
        env["LDAP_URI"] = "ldap://directory.example"
    elif scenario == "explicit_development":
        env.update(DJANGO_DEBUG="true", LDAP_URI="ldap://directory.example")
    elif scenario in RETENTION_SCENARIOS:  # below 8 days a date event may start twice; below 1, wipe all
        env["BPMS_RETENTION_DAYS"] = RETENTION_SCENARIOS[scenario]
    result = subprocess.run(
        [sys.executable, "-c", "from config import settings; print(settings.DEBUG)"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if scenario in {"valid_default", "explicit_development", "retention_configured"}:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(scenario == "explicit_development")
    else:
        assert result.returncode != 0 and "ImproperlyConfigured" in result.stderr


def test_enrollment_login_retains_failures_until_confirmation(client, user_factory):
    import pyotp

    from core.mfa import MFA_ENROLLMENT_SECRET_SESSION_KEY

    user = user_factory(superuser=True)
    TotpEnrollmentAuthorization.objects.create(user=user)
    client.post(reverse("login"), {"username": user.username, "password": "wrong"})
    client.post(reverse("login"), {"username": user.username, "password": PASSWORD})
    account_key, source_key = [key for key, _ in _keys(RequestFactory().get("/"), user.username)]
    assert AuthenticationThrottle.objects.get(pk=account_key).failures == 1
    client.get(reverse("totp-setup"))
    pending = client.session[MFA_ENROLLMENT_SECRET_SESSION_KEY]
    token = pyotp.TOTP(decrypt(pending["secret"])).now()
    client.post(reverse("totp-setup"), {"totp": token})
    assert not AuthenticationThrottle.objects.filter(pk=account_key).exists()
    assert AuthenticationThrottle.objects.get(pk=source_key).failures == 1


def test_risk_owner_choices_and_validation_share_unit_scope(user_factory, unit, other_unit):
    from core.models import Role, RoleAssignment
    from governance.forms import GovernanceRiskForm
    from governance.services.risks import eligible_risk_owners, validate_risk_owner

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    elsewhere = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    inactive = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    inactive.is_active = False
    inactive.save()
    # A configuration role must not remove an independently granted business role.
    RoleAssignment.objects.create(user=owner, role_id=Role.ADMIN)
    assert owner in GovernanceRiskForm().fields["owner"].queryset
    choices = GovernanceRiskForm(data={"unit": str(unit.pk)}).fields["owner"].queryset
    assert list(choices) == [owner]
    assert list(eligible_risk_owners(unit.pk)) == [owner]
    validate_risk_owner(owner, unit.pk)
    for invalid in (elsewhere, inactive):
        with pytest.raises(ValidationError):
            validate_risk_owner(invalid, unit.pk)


@pytest.mark.parametrize("version", ["10", "11"])
def test_glpi_error_messages_do_not_expose_echoed_credentials(glpi, version):
    import httpx

    from integrations.glpi import GLPIError, LegacyGLPIClient, V11GLPIClient

    glpi.version = version
    client = LegacyGLPIClient(glpi) if version == "10" else V11GLPIClient(glpi)
    response = httpx.Response(403, text="Echoed password and token: must-not-appear")
    with patch("integrations.glpi._bounded_request", return_value=response):
        with pytest.raises(GLPIError) as error:
            client._session_token() if version == "10" else client._access_token()
    assert "403" in str(error.value)
    assert "must-not-appear" not in str(error.value)


def test_outbound_validates_every_dns_answer():
    from core.outbound import resolve_destination

    answers = [(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", "169.254.169.254")]
    with patch("core.outbound.socket.getaddrinfo", return_value=answers):
        with pytest.raises(ValidationError):
            resolve_destination("https://glpi.example", allowed={"https://glpi.example"}, private=set())


def test_periodic_sync_cannot_bypass_recent_manual_admission(glpi):
    from core.scheduler import schedule_periodic_jobs
    from integrations.services import request_connection_sync

    job = request_connection_sync(glpi)
    job.status = "SUCCEEDED"
    job.save()
    schedule_periodic_jobs()
    assert BackgroundJob.objects.filter(job_type="glpi.sync_connection").count() == 1
