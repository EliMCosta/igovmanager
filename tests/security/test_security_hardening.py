from __future__ import annotations

import io
import socket
import tarfile
import zipfile
from unittest.mock import Mock, call, patch

import httpx
import pyotp
import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from pypdf import PdfWriter

from compliance.services.evidence import inspect_evidence_file
from core.auth import LDAPBackend
from core.models import AuditEvent, AuthenticationThrottle, TotpCredential, UserIdentitySource
from core.spreadsheets import neutralize_spreadsheet_cell
from deploy.restore_media import restore
from integrations.glpi import GLPIError, LegacyGLPIClient, _bounded_request
from integrations.models import GLPIConnection, GLPIVersion
from integrations.security import validate_outbound_url

PASSWORD = "correct-horse-battery-staple"


def _pdf_with_javascript() -> bytes:
    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_js("app.alert('active')")
    writer.write(output)
    return output.getvalue()


def _office_with_external_relationship() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        archive.writestr(
            "word/document.xml",
            '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
        )
        archive.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="hyperlink" Target="https://attacker.invalid/" '
            'TargetMode="External"/></Relationships>',
        )
    return output.getvalue()


def test_spreadsheet_neutralizer_handles_unicode_controls_and_whitespace():
    assert neutralize_spreadsheet_cell('\u200b\t=HYPERLINK("https://attacker.invalid")').startswith("'")
    assert neutralize_spreadsheet_cell(" ordinary text") == " ordinary text"
    assert neutralize_spreadsheet_cell(42) == 42


def test_evidence_parser_rejects_active_pdf_and_external_office_relationships():
    with pytest.raises(ValidationError, match="actions|content"):
        inspect_evidence_file(
            SimpleUploadedFile("active.pdf", _pdf_with_javascript(), content_type="application/pdf")
        )
    with pytest.raises(ValidationError, match="external relationships"):
        inspect_evidence_file(
            SimpleUploadedFile(
                "active.docx",
                _office_with_external_relationship(),
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        )


def test_restore_rejects_symlinks_before_replacing_existing_media(tmp_path):
    archive_path = tmp_path / "private-media.tar"
    with tarfile.open(archive_path, "w") as archive:
        link = tarfile.TarInfo("evidence.pdf")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
    media_root = tmp_path / "media"
    media_root.mkdir()
    existing = media_root / "existing.txt"
    existing.write_text("preserved", encoding="utf-8")

    with pytest.raises(ValueError, match="Unsupported entry type"):
        restore(archive_path, media_root)

    assert existing.read_text(encoding="utf-8") == "preserved"


@pytest.mark.django_db
def test_directory_subject_cannot_rebind_a_local_privileged_alias(user_factory):
    local_admin = user_factory(superuser=True, username="contingencia")
    with pytest.raises(ImproperlyConfigured, match="conflicts with a local account"):
        LDAPBackend._resolve_directory_user(
            {"uid": "contingencia"},
            provider="corporate",
            subject="immutable-1",
        )

    directory_user, created = LDAPBackend._resolve_directory_user(
        {"uid": "directory-user"},
        provider="corporate",
        subject="immutable-2",
    )
    assert created
    directory_user.identity_metadata.source = UserIdentitySource.LDAP
    directory_user.identity_metadata.provider = "corporate"
    directory_user.identity_metadata.subject = "immutable-2"
    directory_user.identity_metadata.save()
    rebound, created = LDAPBackend._resolve_directory_user(
        {"uid": "renamed-directory-user"},
        provider="corporate",
        subject="immutable-2",
    )
    assert not created
    assert rebound == directory_user
    assert rebound != local_admin


@pytest.mark.django_db
def test_content_security_policy_carries_no_inline_script_hash(client):
    response = client.get("/account/login/")
    assert "sha256-" not in response["Content-Security-Policy"]


def test_starttls_is_applied_before_every_ldap_bind(settings):
    settings.LDAP_START_TLS = True
    connection = Mock()
    connection.open.return_value = None
    connection.closed = False
    connection.start_tls.return_value = True
    connection.bind.return_value = True
    connection.unbind.return_value = True
    with patch("core.auth.Connection", return_value=connection):
        with LDAPBackend._bound_connection(Mock(), user="uid=user", password="secret"):
            pass
    assert connection.method_calls[:3] == [
        call.open(),
        call.start_tls(),
        call.bind(),
    ]


@override_settings(
    GLPI_ALLOWED_ORIGINS={"https://glpi.example"},
    GLPI_ALLOWED_PRIVATE_ORIGINS=set(),
)
def test_glpi_destination_rejects_private_dns_answers():
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    with patch("core.outbound.socket.getaddrinfo", return_value=answer):
        with pytest.raises(ValidationError, match="unauthorized network"):
            validate_outbound_url("https://glpi.example/api.php")


@override_settings(
    GLPI_ALLOWED_ORIGINS={"https://glpi.example"},
    GLPI_ALLOWED_PRIVATE_ORIGINS=set(),
    GLPI_MAX_RESPONSE_BYTES=3,
)
def test_glpi_response_limit_stops_streaming_before_unbounded_buffering():
    streamed = Mock(status_code=200, headers={})
    streamed.iter_bytes.return_value = iter([b"12", b"34"])
    stream_context = Mock()
    stream_context.__enter__ = Mock(return_value=streamed)
    stream_context.__exit__ = Mock(return_value=False)
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.stream.return_value = stream_context
    public_answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    with (
        patch("core.outbound.socket.getaddrinfo", return_value=public_answer),
        patch("integrations.glpi.httpx.Client", return_value=client),
        pytest.raises(GLPIError, match="size limit"),
    ):
        _bounded_request(
            "GET",
            "https://glpi.example/api.php",
            timeout=httpx.Timeout(5),
            verify=True,
        )


def test_legacy_pagination_rejects_repeated_full_pages(settings):
    settings.GLPI_SYNC_MAX_PAGES = 3
    settings.GLPI_SYNC_MAX_ITEMS = 1_000
    connection = GLPIConnection(
        name="GLPI",
        base_url="https://glpi.example",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )
    client = LegacyGLPIClient(connection)
    repeated = [{"id": index} for index in range(200)]
    with patch.object(client, "_raw_list", return_value=repeated):
        with pytest.raises(GLPIError, match="did not advance"):
            client._all_raw("Computer")


@pytest.mark.django_db
def test_login_throttle_bounds_backend_and_audit_work(client, user_factory):
    user = user_factory(username="throttled-user")
    for _attempt in range(5):
        client.post("/account/login/", {"username": user.username, "password": "wrong-password"})
    blocked = client.post("/account/login/", {"username": user.username, "password": "wrong-password"})

    assert "Many authentication attempts" in blocked.content.decode()
    assert AuthenticationThrottle.objects.filter(blocked_until__gt=timezone.now()).exists()
    assert AuditEvent.objects.filter(action="AUTH_LOGIN_FAILED", object_id=user.username).count() == 5


@pytest.mark.django_db
def test_accepted_totp_counter_cannot_be_replayed(client, user_factory):
    admin = user_factory(superuser=True, username="replay-admin")
    secret = pyotp.random_base32()
    TotpCredential.objects.create(user=admin, secret=secret, confirmed_at=timezone.now())
    code = pyotp.TOTP(secret).now()

    accepted = client.post(
        "/account/login/",
        {"username": admin.username, "password": PASSWORD, "totp": code},
    )
    assert accepted.status_code == 302
    client.post("/account/logout/")
    replayed = client.post(
        "/account/login/",
        {"username": admin.username, "password": PASSWORD, "totp": code},
    )

    assert replayed.status_code == 200
    assert "Invalid TOTP code" in replayed.content.decode()
