import base64
import json
from contextlib import contextmanager
from urllib.parse import parse_qs

import httpx
import pytest
from django.core.exceptions import ValidationError

from core.email_templates import render_digest_email, render_notification_email
from core.email_transport import (
    EmailDeliveryError,
    TransactionalEmail,
    build_rest_api_request,
    deliver_email,
)
from core.models import (
    EmailApiAuthType,
    EmailApiProvider,
    EmailServiceConfiguration,
    EmailSmtpSecurity,
    EmailTransport,
    Notification,
    NotificationCategory,
    NotificationEventType,
    NotificationSeverity,
)
from core.outbound import resolve_https_destination, resolve_smtp_host


def _sample_email() -> TransactionalEmail:
    return TransactionalEmail(
        to_email="alice@example.org",
        to_name="Alice Silva",
        subject="[GovOrg] New assigned task",
        text_body="Plain text body",
        html_body="<p>HTML body</p>",
        idempotency_key="notification:123",
        metadata={"kind": "notification", "event_type": "WORK_TASK_ASSIGNED"},
    )


def _rest_config(**overrides) -> EmailServiceConfiguration:
    defaults = {
        "singleton": 1,
        "transport": EmailTransport.REST_API,
        "from_email": "noreply@example.gov.br",
        "from_name": "GovOrg",
        "reply_to_email": "support@example.gov.br",
        "timeout_seconds": 10,
        "api_provider": EmailApiProvider.RESEND,
        "api_secret": "secret-token-123",
        "api_extra_headers": {},
    }
    defaults.update(overrides)
    return EmailServiceConfiguration(**defaults)


def test_build_rest_api_request_resend():
    config = _rest_config(api_provider=EmailApiProvider.RESEND)
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://api.resend.com/emails"
    assert content_type == "application/json"
    assert headers["Authorization"] == "Bearer secret-token-123"
    assert headers["Idempotency-Key"] == "notification:123"
    payload = json.loads(body)
    assert payload["from"] == "GovOrg <noreply@example.gov.br>"
    assert payload["to"] == ["alice@example.org"]
    assert payload["reply_to"] == "support@example.gov.br"
    assert payload["text"] == "Plain text body"
    assert payload["html"] == "<p>HTML body</p>"


def test_build_rest_api_request_sendgrid():
    config = _rest_config(api_provider=EmailApiProvider.SENDGRID)
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://api.sendgrid.com/v3/mail/send"
    assert content_type == "application/json"
    assert headers["Authorization"] == "Bearer secret-token-123"
    payload = json.loads(body)
    assert payload["personalizations"][0]["to"][0] == {"email": "alice@example.org", "name": "Alice Silva"}
    assert payload["from"] == {"email": "noreply@example.gov.br", "name": "GovOrg"}
    assert payload["reply_to"] == {"email": "support@example.gov.br"}
    assert [c["type"] for c in payload["content"]] == ["text/plain", "text/html"]


def test_build_rest_api_request_brevo():
    config = _rest_config(api_provider=EmailApiProvider.BREVO)
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://api.brevo.com/v3/smtp/email"
    assert content_type == "application/json"
    assert headers["api-key"] == "secret-token-123"
    payload = json.loads(body)
    assert payload["sender"] == {"email": "noreply@example.gov.br", "name": "GovOrg"}
    assert payload["to"] == [{"email": "alice@example.org", "name": "Alice Silva"}]
    assert payload["replyTo"] == {"email": "support@example.gov.br"}
    assert payload["textContent"] == "Plain text body"
    assert payload["htmlContent"] == "<p>HTML body</p>"


def test_build_rest_api_request_mailgun():
    config = _rest_config(api_provider=EmailApiProvider.MAILGUN, api_domain="mg.example.gov.br")
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://api.mailgun.net/v3/mg.example.gov.br/messages"
    assert content_type == "application/x-www-form-urlencoded"
    expected_basic = "Basic " + base64.b64encode(b"api:secret-token-123").decode("ascii")
    assert headers["Authorization"] == expected_basic
    parsed = parse_qs(body.decode("utf-8"))
    assert parsed["from"] == ["GovOrg <noreply@example.gov.br>"]
    assert parsed["to"] == ["Alice Silva <alice@example.org>"]
    assert parsed["h:Reply-To"] == ["support@example.gov.br"]
    assert parsed["text"] == ["Plain text body"]
    assert parsed["html"] == ["<p>HTML body</p>"]


def test_build_rest_api_request_postmark():
    config = _rest_config(api_provider=EmailApiProvider.POSTMARK)
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://api.postmarkapp.com/email"
    assert content_type == "application/json"
    assert headers["X-Postmark-Server-Token"] == "secret-token-123"
    payload = json.loads(body)
    assert payload["From"] == "GovOrg <noreply@example.gov.br>"
    assert payload["To"] == "Alice Silva <alice@example.org>"
    assert payload["ReplyTo"] == "support@example.gov.br"
    assert payload["MessageStream"] == "outbound"
    assert payload["TextBody"] == "Plain text body"
    assert payload["HtmlBody"] == "<p>HTML body</p>"


@pytest.mark.parametrize(
    ("auth_type", "extra", "expected_header", "expected_value"),
    [
        (EmailApiAuthType.BEARER, {}, "Authorization", "Bearer secret-token-123"),
        (EmailApiAuthType.HEADER, {"api_auth_header": "X-Mail-Key"}, "X-Mail-Key", "secret-token-123"),
        (
            EmailApiAuthType.BASIC,
            {"api_username": "svc"},
            "Authorization",
            "Basic " + base64.b64encode(b"svc:secret-token-123").decode("ascii"),
        ),
        (EmailApiAuthType.NONE, {}, None, None),
    ],
)
def test_build_rest_api_request_generic_modes(auth_type, extra, expected_header, expected_value):
    config = _rest_config(
        api_provider=EmailApiProvider.GENERIC,
        api_endpoint="https://mailer.example.gov.br/api/send",
        api_auth_type=auth_type,
        api_extra_headers={"X-Tenant": "it-gov"},
        **extra,
    )
    endpoint, headers, body, content_type = build_rest_api_request(config, _sample_email())
    assert endpoint == "https://mailer.example.gov.br/api/send"
    assert content_type == "application/json"
    assert headers["X-Tenant"] == "it-gov"
    assert headers["Idempotency-Key"] == "notification:123"
    if expected_header:
        assert headers[expected_header] == expected_value
    else:
        assert "Authorization" not in headers
    payload = json.loads(body)
    assert payload["metadata"] == {"kind": "notification", "event_type": "WORK_TASK_ASSIGNED"}


def test_rest_api_ssrf_and_allowlist_protection(monkeypatch):
    # Non-HTTPS URLs are always rejected.
    with pytest.raises(ValidationError):
        resolve_https_destination("http://api.resend.com/emails", require_allowlist=False)

    # Private / loopback IPs are blocked unless explicitly in private allowlist.
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("10.0.0.5", port))],
    )
    with pytest.raises(ValidationError, match="unauthorized network"):
        resolve_https_destination("https://internal.example/send", require_allowlist=False)

    assert (
        resolve_https_destination(
            "https://internal.example/send",
            private={"https://internal.example"},
            require_allowlist=False,
        )
        == "10.0.0.5"
    )

    # Link-local cloud metadata IP is always forbidden, even if origin is in private allowlist.
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("169.254.169.254", port))],
    )
    with pytest.raises(ValidationError, match="unauthorized network"):
        resolve_https_destination(
            "https://metadata.internal/send",
            private={"https://metadata.internal"},
            require_allowlist=False,
        )

    # Public IP succeeds when allowlist is empty, and enforces allowlist when configured.
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("93.184.216.34", port))],
    )
    assert (
        resolve_https_destination("https://api.resend.com/emails", require_allowlist=False) == "93.184.216.34"
    )
    with pytest.raises(ValidationError, match="not approved"):
        resolve_https_destination(
            "https://api.resend.com/emails",
            allowed={"https://api.sendgrid.com"},
            require_allowlist=False,
        )


def test_resolve_smtp_host_blocks_link_local_and_production_loopback(monkeypatch):
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("10.20.30.40", port))],
    )
    assert resolve_smtp_host("smtp.corp.internal", 587, allow_loopback=False) == "10.20.30.40"

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("127.0.0.1", port))],
    )
    with pytest.raises(ValidationError, match="loopback"):
        resolve_smtp_host("localhost", 587, allow_loopback=False)
    assert resolve_smtp_host("localhost", 587, allow_loopback=True) == "127.0.0.1"

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda host, port, type=None: [(None, None, None, None, ("169.254.169.254", port))],
    )
    with pytest.raises(ValidationError, match="unauthorized network"):
        resolve_smtp_host("meta.internal", 587, allow_loopback=True)


def test_email_service_configuration_clean_validates_smtp_and_headers(settings):
    settings.DEBUG = False
    cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.SMTP,
        from_email="noreply@example.gov.br",
        smtp_host="localhost",
        smtp_port=587,
        smtp_security=EmailSmtpSecurity.NONE,
        smtp_password="secret",
    )
    with pytest.raises(ValidationError) as exc:
        cfg.clean()
    assert "smtp_host" in exc.value.message_dict
    assert "smtp_security" in exc.value.message_dict

    crlf_cfg = EmailServiceConfiguration(
        singleton=1,
        transport=EmailTransport.SMTP,
        from_email="noreply@example.gov.br",
        from_name="Evil\r\nBcc: victim@example.org",
        smtp_host="smtp.example.gov.br",
        smtp_port=587,
    )
    with pytest.raises(ValidationError) as exc2:
        crlf_cfg.clean()
    assert "from_name" in exc2.value.message_dict

    bad_header_cfg = _rest_config(
        api_provider=EmailApiProvider.GENERIC,
        api_endpoint="https://mailer.example.gov.br/send",
        api_extra_headers={"Authorization": "spoofed"},
    )
    with pytest.raises(ValidationError) as exc3:
        bad_header_cfg.clean()
    assert "api_extra_headers" in exc3.value.message_dict


def test_deliver_rest_api_handles_success_permanent_and_transient_errors(monkeypatch):
    monkeypatch.setattr(
        "core.email_transport.resolve_https_destination",
        lambda *args, **kwargs: "93.184.216.34",
    )
    config = _rest_config(api_provider=EmailApiProvider.RESEND)

    def _mock_client(status_code: int, body: bytes):
        class FakeResponse:
            def __init__(self):
                self.status_code = status_code
                self.headers = {"Content-Length": str(len(body))}

            def iter_bytes(self):
                yield body

        class FakeClient:
            def __init__(self, **kwargs):
                assert kwargs["follow_redirects"] is False
                assert kwargs["trust_env"] is False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @contextmanager
            def stream(self, method, url, **kwargs):
                assert method == "POST"
                assert "93.184.216.34" in str(url)
                assert kwargs["headers"]["Host"] == "api.resend.com"
                assert kwargs["extensions"]["sni_hostname"] == "api.resend.com"
                yield FakeResponse()

        return FakeClient

    monkeypatch.setattr(httpx, "Client", _mock_client(200, b'{"id":"re_abc123"}'))
    result = deliver_email(_sample_email(), config=config)
    assert result.sent == 1
    assert result.provider_message_id == "re_abc123"

    monkeypatch.setattr(httpx, "Client", _mock_client(422, b'{"message":"Invalid recipient"}'))
    with pytest.raises(EmailDeliveryError) as perm_exc:
        deliver_email(_sample_email(), config=config)
    assert perm_exc.value.permanent is True
    assert "Invalid recipient" in str(perm_exc.value)

    monkeypatch.setattr(httpx, "Client", _mock_client(503, b'{"message":"Upstream overloaded"}'))
    with pytest.raises(EmailDeliveryError) as trans_exc:
        deliver_email(_sample_email(), config=config)
    assert trans_exc.value.permanent is False
    assert "503" in str(trans_exc.value)

    padded_detail = f"{'x' * 287} {config.api_secret}"
    body = json.dumps({"error": {"detail": padded_detail}}).encode()
    monkeypatch.setattr(httpx, "Client", _mock_client(422, body))
    with pytest.raises(EmailDeliveryError) as redacted:
        deliver_email(_sample_email(), config=config)
    assert "[REDACTED]" in str(redacted.value)
    assert config.api_secret[:8] not in str(redacted.value)

    # Oversized response is rejected.
    monkeypatch.setattr(httpx, "Client", _mock_client(200, b"x" * (65 * 1024)))
    with pytest.raises(EmailDeliveryError, match="maximum allowed size"):
        deliver_email(_sample_email(), config=config)


@pytest.mark.django_db
def test_multipart_templates_escape_untrusted_html_and_localize(user_factory, settings):
    settings.GOVTIC_PUBLIC_URL = "https://igov.example.gov.br"
    user = user_factory()
    type(user).objects.filter(pk=user.pk).update(email="ana@example.org")
    user.refresh_from_db()
    notification = Notification.objects.create(
        recipient=user,
        title="Task <script>alert(1)</script>",
        message="Check <b>this</b> & verify",
        severity=NotificationSeverity.WARNING,
        category=NotificationCategory.WORK,
        event_type=NotificationEventType.WORK_TASK_DUE_SOON,
        link="/manage/tasks/123/",
        dedup_key="work:due_date:123:2026-12-01:D-3:1",
    )
    rendered = render_notification_email(notification)
    assert "<script>" not in rendered.html_body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered.html_body
    assert "https://igov.example.gov.br/manage/tasks/123/" in rendered.html_body
    assert "https://igov.example.gov.br/manage/notifications/settings/" in rendered.html_body
    assert "Check <b>this</b> & verify" in rendered.text_body

    digest = render_digest_email(user, [notification])
    assert "<script>" not in digest.html_body
    assert "https://igov.example.gov.br/manage/notifications/settings/" in digest.html_body
    assert "Task <script>alert(1)</script>" in digest.text_body

    # Also check Portuguese translation renders cleanly.
    from core.models import UserIdentity

    UserIdentity.objects.filter(user=user).update(preferred_language="pt-br")
    pt_rendered = render_notification_email(notification)
    assert "Gerenciar preferências de notificação por e-mail" in pt_rendered.html_body
    assert "Gerenciar preferências de notificação por e-mail" in pt_rendered.text_body


@pytest.mark.parametrize(
    "security", [EmailSmtpSecurity.STARTTLS, EmailSmtpSecurity.SSL, EmailSmtpSecurity.NONE]
)
def test_configured_smtp_uses_pinned_address_and_only_its_own_credentials(monkeypatch, settings, security):
    import smtplib
    from unittest.mock import Mock

    from core.email_transport import _smtp_backend

    settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD = "environment-user", "environment-password"
    settings.EMAIL_ALLOW_INSECURE_SMTP = security == EmailSmtpSecurity.NONE
    cfg = EmailServiceConfiguration(smtp_host="relay.example.org", smtp_security=security)
    resolve = Mock(return_value="192.0.2.10")
    monkeypatch.setattr("core.email_transport.resolve_smtp_host", resolve)
    connect = Mock()
    monkeypatch.setattr("socket.create_connection", connect)
    monkeypatch.setattr(smtplib.SMTP, "getreply", lambda self: (220, b"Ready"))
    monkeypatch.setattr(smtplib.SMTP, "ehlo_or_helo_if_needed", lambda self: None)
    monkeypatch.setattr(smtplib.SMTP, "has_extn", lambda self, name: name == "starttls")
    monkeypatch.setattr(smtplib.SMTP, "docmd", lambda *args: (220, b"Ready"))
    login = Mock()
    monkeypatch.setattr(smtplib.SMTP, "login", login)
    conn = _smtp_backend(cfg)
    tls = Mock()
    conn.ssl_context = tls
    assert conn.open()
    resolve.assert_called_once_with("relay.example.org", 587, allow_loopback=settings.DEBUG)
    assert connect.call_args.args[0] == ("192.0.2.10", 587)
    login.assert_not_called()
    if security == EmailSmtpSecurity.NONE:
        tls.wrap_socket.assert_not_called()
    else:
        tls.wrap_socket.assert_called_once_with(connect.return_value, server_hostname="relay.example.org")
    cfg.smtp_username, cfg.smtp_password = "configured", "configured-password"
    assert _smtp_backend(cfg).username == "configured"
    assert _smtp_backend(cfg).password == "configured-password"


@pytest.mark.parametrize(
    ("port", "security", "message"),
    [
        (587, EmailSmtpSecurity.NONE, "Unencrypted SMTP cannot be used"),
        (2526, EmailSmtpSecurity.STARTTLS, "SMTP port must be a standard mail port"),
    ],
)
def test_saved_smtp_configuration_is_checked_before_delivery(monkeypatch, settings, port, security, message):
    settings.DEBUG = False
    monkeypatch.setattr(
        "core.email_transport.resolve_smtp_host",
        lambda *args, **kwargs: pytest.fail("Rejected SMTP configurations must not connect"),
    )
    config = EmailServiceConfiguration(
        transport=EmailTransport.SMTP, smtp_host="relay.example.org", smtp_port=port, smtp_security=security
    )
    with pytest.raises(EmailDeliveryError, match=message):
        deliver_email(_sample_email(), config=config)


@pytest.mark.parametrize("transport", [EmailTransport.ENVIRONMENT, EmailTransport.SMTP])
@pytest.mark.parametrize(("code", "permanent"), [(450, False), (451, False), (550, True)])
def test_smtp_recipient_status_controls_retries(monkeypatch, transport, code, permanent):
    from smtplib import SMTPRecipientsRefused

    def refused(*args, **kwargs):
        raise SMTPRecipientsRefused({"person@example.org": (code, b"Refused")})

    monkeypatch.setattr("core.email_transport.resolve_smtp_host", lambda *args, **kwargs: "192.0.2.10")
    monkeypatch.setattr("django.core.mail.EmailMultiAlternatives.send", refused)
    with pytest.raises(EmailDeliveryError) as error:
        deliver_email(_sample_email(), config=EmailServiceConfiguration(transport=transport))
    assert error.value.permanent is permanent


def test_environment_sender_uses_inherited_mailbox_and_configured_reply_to(settings, mailoutbox):
    settings.DEFAULT_FROM_EMAIL = "Platform <platform@example.org>"
    config = EmailServiceConfiguration(from_name="Council", reply_to_email="support@example.org")
    assert deliver_email(_sample_email(), config=config).sent == 1
    assert mailoutbox[0].message()["From"] == "Council <platform@example.org>"
    assert mailoutbox[0].message()["Reply-To"] == "support@example.org"
    assert mailoutbox[0].alternatives[0].mimetype == "text/html"
