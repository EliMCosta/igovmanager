from __future__ import annotations

from contextlib import contextmanager

import httpx
import pytest
from cryptography.fernet import Fernet
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.urls import reverse

from core.models import (
    AuditEvent,
    BackgroundJob,
    EmailApiAuthType,
    EmailApiProvider,
    EmailServiceConfiguration,
    EmailSmtpSecurity,
    EmailState,
    EmailTransport,
    Role,
)
from core.review import notify
from governance.jobs import send_notification_digests, send_notification_email

pytestmark = pytest.mark.django_db


def test_email_service_permissions_for_admin_auditor_and_viewer(client, user_factory):
    web_url = reverse("management:email-settings")
    test_url = reverse("management:email-settings-test")
    api_url = "/api/v1/settings/email/"
    api_test_url = "/api/v1/settings/email/test/"

    # Ordinary role cannot access admin e-mail service settings.
    viewer = user_factory(role=Role.VIEWER, unit=None)
    client.force_login(viewer)
    assert client.get(web_url).status_code == 403
    assert client.get(api_url).status_code == 403
    assert client.post(api_url, {"transport": "DISABLED"}, content_type="application/json").status_code == 403

    # Auditor (SETTINGS_INTEGRATIONS_VIEW) can read, but cannot update or run test sends.
    auditor = user_factory(role=Role.AUDITOR, unit=None)
    client.force_login(auditor)
    assert client.get(web_url).status_code == 200
    assert client.post(web_url, {"transport": "DISABLED"}).status_code == 403
    assert client.post(test_url, {"recipient_email": "auditor@example.org"}).status_code == 403
    api_read = client.get(api_url)
    assert api_read.status_code == 200
    assert "smtp_password" not in api_read.json()
    assert "api_secret" not in api_read.json()
    assert client.post(api_url, {"transport": "DISABLED"}, content_type="application/json").status_code == 403
    assert (
        client.post(api_test_url, {"recipient_email": "auditor@example.org"}, content_type="application/json")
        .status_code
        == 403
    )

    # Global Admin can open settings overview card, configure, and test.
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    overview = client.get(reverse("management:settings-overview")).content.decode()
    assert "E-mail service" in overview
    assert client.get(web_url).status_code == 200


def test_smtp_config_encryption_audit_redaction_secret_reentry_and_key_rotation(client, user_factory, settings):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    url = reverse("management:email-settings")

    res = client.post(
        url,
        {
            "transport": EmailTransport.SMTP,
            "from_email": "notifications@example.gov.br",
            "from_name": "iGovManager",
            "reply_to_email": "helpdesk@example.gov.br",
            "timeout_seconds": "15",
            "smtp_host": "smtp.example.gov.br",
            "smtp_port": "587",
            "smtp_security": EmailSmtpSecurity.STARTTLS,
            "smtp_username": "mailer",
            "smtp_password": "super-secret-smtp-password",
            "api_provider": EmailApiProvider.RESEND,
            "api_auth_type": EmailApiAuthType.BEARER,
        },
    )
    assert res.status_code == 302
    cfg = EmailServiceConfiguration.load()
    assert cfg.transport == EmailTransport.SMTP
    assert cfg.smtp_password == "super-secret-smtp-password"

    # Stored encrypted in the database, not plaintext.
    with connection.cursor() as cursor:
        cursor.execute("SELECT smtp_password FROM core_emailserviceconfiguration WHERE singleton = 1")
        raw_ciphertext = cursor.fetchone()[0]
    assert raw_ciphertext.startswith("v1:")
    assert "super-secret-smtp-password" not in raw_ciphertext

    # Audit trail redacts the password.
    audit_event = (
        AuditEvent.objects.filter(object_type="core.emailserviceconfiguration").order_by("-pk").first()
    )
    assert audit_event is not None
    assert "super-secret-smtp-password" not in str(audit_event.after)
    assert str(audit_event.after.get("smtp_password", "")).startswith("<protected:")

    # Saving a non-destination field with blank password preserves the stored secret.
    res_keep = client.post(
        url,
        {
            "transport": EmailTransport.SMTP,
            "from_email": "notifications@example.gov.br",
            "from_name": "iGovManager Portal",
            "reply_to_email": "helpdesk@example.gov.br",
            "timeout_seconds": "20",
            "smtp_host": "smtp.example.gov.br",
            "smtp_port": "587",
            "smtp_security": EmailSmtpSecurity.STARTTLS,
            "smtp_username": "mailer",
            "smtp_password": "",
            "api_provider": EmailApiProvider.RESEND,
            "api_auth_type": EmailApiAuthType.BEARER,
        },
    )
    assert res_keep.status_code == 302
    cfg = EmailServiceConfiguration.load()
    assert cfg.from_name == "iGovManager Portal"
    assert cfg.smtp_password == "super-secret-smtp-password"

    # Changing the SMTP host with blank password is rejected to prevent credential exfiltration.
    res_host_change = client.post(
        url,
        {
            "transport": EmailTransport.SMTP,
            "from_email": "notifications@example.gov.br",
            "from_name": "iGovManager Portal",
            "timeout_seconds": "20",
            "smtp_host": "attacker.example.net",
            "smtp_port": "587",
            "smtp_security": EmailSmtpSecurity.STARTTLS,
            "smtp_username": "mailer",
            "smtp_password": "",
            "api_provider": EmailApiProvider.RESEND,
            "api_auth_type": EmailApiAuthType.BEARER,
        },
    )
    assert res_host_change.status_code == 200
    assert "Retype this secret" in res_host_change.content.decode()

    # Key rotation re-encrypts smtp_password under the newest key.
    new_key = Fernet.generate_key().decode("ascii")
    settings.CREDENTIAL_ENCRYPTION_KEYS = [new_key, *settings.CREDENTIAL_ENCRYPTION_KEYS]
    call_command("rotate_credential_keys")
    with connection.cursor() as cursor:
        cursor.execute("SELECT smtp_password FROM core_emailserviceconfiguration WHERE singleton = 1")
        rotated_ciphertext = cursor.fetchone()[0]
    assert rotated_ciphertext != raw_ciphertext
    assert EmailServiceConfiguration.load().smtp_password == "super-secret-smtp-password"


def test_rest_api_config_and_end_to_end_notification_and_test_delivery(client, user_factory, monkeypatch):
    admin = user_factory(role=Role.ADMIN, unit=None)
    recipient = user_factory(role=Role.VIEWER)
    type(recipient).objects.filter(pk=recipient.pk).update(email="maria@example.gov.br")
    recipient.refresh_from_db()
    client.force_login(admin)

    # Configure Resend REST API via REST API endpoint.
    saved = client.post(
        "/api/v1/settings/email/",
        {
            "transport": EmailTransport.REST_API,
            "from_email": "alerts@example.gov.br",
            "from_name": "iGovManager",
            "timeout_seconds": 12,
            "api_provider": EmailApiProvider.RESEND,
            "api_secret": "re_live_secret_999",
        },
        content_type="application/json",
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["transport"] == EmailTransport.REST_API
    assert body["effective_api_endpoint"] == "https://api.resend.com/emails"
    assert body["has_api_secret"] is True
    assert "api_secret" not in body

    captured = []
    monkeypatch.setattr(
        "core.email_transport.resolve_https_destination",
        lambda *args, **kwargs: "93.184.216.34",
    )

    class FakeResponse:
        status_code = 200
        headers = {"Content-Length": "19"}

        def iter_bytes(self):
            yield b'{"id":"msg_001"}'

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @contextmanager
        def stream(self, method, url, **kwargs):
            captured.append((method, str(url), kwargs["headers"], kwargs["content"]))
            yield FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)

    # 1. Send admin test e-mail via API.
    test_res = client.post(
        "/api/v1/settings/email/test/",
        {"recipient_email": "admin@example.gov.br"},
        content_type="application/json",
    )
    assert test_res.status_code == 200
    assert test_res.json()["provider_message_id"] == "msg_001"
    cfg = EmailServiceConfiguration.load()
    assert cfg.last_test_ok is True
    assert cfg.last_tested_at is not None
    assert AuditEvent.objects.filter(action="EMAIL_SERVICE_TESTED").exists()

    # 2. Emit a notification and process the durable email job through REST API.
    notice = notify(
        recipient,
        key="work:task:task-9:assigned:2026-11-24T12:00:00",
        title="New assigned task",
        message="Prepare security review",
        link="/manage/tasks/9/",
    )
    assert send_notification_email({"notification_id": str(notice.pk)}) == {"sent": 1}
    notice.refresh_from_db()
    assert notice.email_state == EmailState.SENT
    assert len(captured) == 2
    assert captured[1][2]["Authorization"] == "Bearer re_live_secret_999"
    assert b"Prepare security review" in captured[1][3]
    assert b"<!DOCTYPE html>" in captured[1][3]


def test_disabled_transport_skips_notifications_and_digests_cleanly(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="user@example.org")
    client.force_login(admin)

    res = client.post(
        reverse("management:email-settings"),
        {
            "transport": EmailTransport.DISABLED,
            "timeout_seconds": "10",
            "smtp_port": "587",
            "smtp_security": EmailSmtpSecurity.STARTTLS,
            "api_provider": EmailApiProvider.RESEND,
            "api_auth_type": EmailApiAuthType.BEARER,
        },
    )
    assert res.status_code == 302
    assert EmailServiceConfiguration.load().transport == EmailTransport.DISABLED

    mail.outbox.clear()
    notice = notify(user, key="work:task:d1:assigned:1", title="Task", message="Body", link="/manage/")
    assert notice.email_state == EmailState.SKIPPED
    assert not BackgroundJob.objects.filter(unique_key="email:work:task:d1:assigned:1").exists()

    # Even if a notification was previously marked DIGEST, digest job marks it SKIPPED cleanly.
    notice.email_state = EmailState.DIGEST
    notice.save(update_fields=["email_state"])
    assert send_notification_digests({}) == {"digests": 0}
    notice.refresh_from_db()
    assert notice.email_state == EmailState.SKIPPED
    assert len(mail.outbox) == 0


def test_environment_transport_sends_multipart_html_and_plain_text(user_factory, settings):
    settings.GOVTIC_PUBLIC_URL = "https://igov.example.gov.br"
    user = user_factory(role=Role.VIEWER)
    type(user).objects.filter(pk=user.pk).update(email="env-user@example.org")
    mail.outbox.clear()

    notice = notify(
        user,
        key="work:task:e1:assigned:1",
        title="New assigned task",
        message="Review contract deliverables",
        link="/manage/tasks/e1/",
    )
    assert send_notification_email({"notification_id": str(notice.pk)}) == {"sent": 1}
    assert len(mail.outbox) == 1
    sent_msg = mail.outbox[0]
    assert "Review contract deliverables" in sent_msg.body
    assert len(sent_msg.alternatives) == 1
    html_content, mime_type = sent_msg.alternatives[0]
    assert mime_type == "text/html"
    assert "Review contract deliverables" in html_content
    assert "https://igov.example.gov.br/manage/notifications/settings/" in html_content


def test_inactive_transport_still_binds_credentials_to_destination(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    url = "/api/v1/settings/email/"
    cfg = EmailServiceConfiguration.objects.create(
        transport=EmailTransport.DISABLED,
        smtp_host="relay.example.org",
        smtp_password="stored",
        api_provider=EmailApiProvider.RESEND,
        api_secret="stored-api",
    )
    for field, value in (("smtp_host", "new-relay.example.org"), ("api_provider", EmailApiProvider.BREVO)):
        response = client.post(url, {field: value}, content_type="application/json")
        assert response.status_code == 400
    cfg.refresh_from_db()
    assert (cfg.smtp_host, cfg.api_provider) == ("relay.example.org", EmailApiProvider.RESEND)

    response = client.post(
        url,
        {"smtp_host": "new-relay.example.org", "smtp_password": "stored"},
        content_type="application/json",
    )
    assert response.status_code == 200
    cfg.refresh_from_db()
    assert cfg.smtp_password == "stored"
    from django.core.exceptions import ValidationError

    cfg.prepare_update({"smtp_host": "next.example.org", "smtp_password": "replacement"})
    cfg.smtp_host, cfg.smtp_password = "next.example.org", "replacement"
    with pytest.raises(ValidationError, match="Retype"):
        cfg.save(update_fields=["smtp_host"])
    assert EmailServiceConfiguration.load().smtp_host == "new-relay.example.org"


def test_switch_provider_refreshes_preset_and_requires_custom_endpoint_confirmation(client, user_factory):
    client.force_login(user_factory(role=Role.ADMIN, unit=None))
    url = "/api/v1/settings/email/"

    def patch(**fields):
        return client.patch(url + "1/", fields, content_type="application/json")

    assert patch(transport="REST_API", from_email="notify@example.org", api_secret="first").status_code == 200
    updated = patch(api_provider="SENDGRID", api_secret="second")
    assert updated.status_code == 200
    assert updated.json()["api_endpoint"] == ""
    assert updated.json()["effective_api_endpoint"] == "https://api.sendgrid.com/v3/mail/send"
    assert patch(api_endpoint="https://relay.example.org/send", api_secret="third").status_code == 200
    assert patch(api_provider="RESEND", api_secret="fourth").status_code == 400
    assert patch(api_provider="RESEND", api_secret="fourth", api_endpoint="").status_code == 200
    assert EmailServiceConfiguration.load().effective_api_endpoint == "https://api.resend.com/emails"


def test_stale_form_cannot_overwrite_newer_settings_on_resubmission(client, user_factory):
    admin = user_factory(role=Role.ADMIN, unit=None)
    client.force_login(admin)
    url = reverse("management:email-settings")
    cfg = EmailServiceConfiguration.objects.create()
    post = {
        "configuration_revision": cfg.updated_at.isoformat(),
        "transport": "ENVIRONMENT",
        "timeout_seconds": "10",
        "smtp_port": "587",
        "smtp_security": "STARTTLS",
        "from_name": "Earlier",
    }
    cfg.from_name = "Newer"
    cfg.save()
    for _ in range(2):
        response = client.post(url, post)
        assert response.status_code == 200
        assert b"Reload the page" in response.content
        assert (
            f'name="configuration_revision" value="{post["configuration_revision"]}"'
            in response.content.decode()
        )
        assert EmailServiceConfiguration.load().from_name == "Newer"


def test_test_outcomes_follow_configuration_edits_and_test_order(user_factory, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from core import email_transport

    actor = user_factory(role=Role.ADMIN, unit=None)
    cfg = EmailServiceConfiguration.objects.create()
    result_args = dict(active_config=cfg, recipient_email="admin@example.org", actor=actor)
    later = timezone.now()
    email_transport._record_test_outcome(**result_args, tested_at=later, ok=True, error="")
    email_transport._record_test_outcome(
        **result_args, tested_at=later - timedelta(seconds=1), ok=False, error="Earlier"
    )
    assert EmailServiceConfiguration.load().last_test_ok is True

    def edit_during_send(*args, **kwargs):
        current = EmailServiceConfiguration.load()
        current.from_email = "updated@example.org"
        current.save()
        return email_transport.DeliveryResult(sent=1)

    monkeypatch.setattr(email_transport, "deliver_email", edit_during_send)
    assert (
        email_transport.send_test_email(recipient_email="admin@example.org", actor=actor, config=cfg).sent
        == 1
    )
    current = EmailServiceConfiguration.load()
    assert current.from_email == "updated@example.org"
    assert (current.last_test_ok, current.last_tested_at, current.last_test_error) == (None, None, "")
    assert AuditEvent.objects.filter(action="EMAIL_SERVICE_TESTED").count() == 3


def test_digest_identity_depends_on_batch_membership(user_factory, monkeypatch):
    from datetime import date

    from core.email_templates import render_digest_email

    user = user_factory()
    notices = [notify(user, key=f"work:item:{i}", title="Notice", message="m", link="") for i in range(3)]
    first = render_digest_email(user, notices[:2])
    monkeypatch.setattr("core.email_templates.timezone.localdate", lambda: date(2099, 1, 1))
    replay = render_digest_email(user, notices[:2])
    assert replay.idempotency_key == first.idempotency_key
    assert replay.metadata == first.metadata
    assert render_digest_email(user, notices[1:]).idempotency_key != first.idempotency_key


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_partial_updates_keep_both_changes(user_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections
    from rest_framework.test import APIClient

    admin = user_factory(role=Role.ADMIN, unit=None)
    barrier = Barrier(2, timeout=15)

    def patch(fields):
        try:
            client = APIClient()
            client.force_authenticate(admin)
            barrier.wait()
            response = client.patch("/api/v1/settings/email/1/", fields, format="json")
            assert response.status_code == 200, response.content
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(patch, ({"from_name": "Updated sender"}, {"smtp_password": "rotated"})))
    cfg = EmailServiceConfiguration.load()
    assert (cfg.from_name, cfg.smtp_password) == ("Updated sender", "rotated")
