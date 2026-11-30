"""Transactional e-mail delivery over server environment, SMTP, or HTTPS REST APIs."""

from __future__ import annotations

import base64
import json
import ssl
from dataclasses import dataclass, field
from email.utils import formataddr, parseaddr
from functools import partial
from smtplib import SMTP, SMTP_SSL, SMTPException, SMTPRecipientsRefused, SMTPResponseException
from typing import Any
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends.smtp import EmailBackend as SmtpEmailBackend
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.models import (
    AuditEvent,
    EmailApiAuthType,
    EmailApiProvider,
    EmailServiceConfiguration,
    EmailSmtpSecurity,
    EmailTransport,
)
from core.outbound import pinned_request, resolve_https_destination, resolve_smtp_host

MAX_EMAIL_API_RESPONSE_BYTES = 64 * 1024
PERMANENT_HTTP_STATUSES = frozenset({400, 404, 422})


class EmailDeliveryError(RuntimeError):
    """Raised when transactional e-mail delivery fails."""

    def __init__(self, message: str, *, permanent: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.permanent = permanent
        self.status_code = status_code


@dataclass(frozen=True)
class TransactionalEmail:
    to_email: str
    subject: str
    text_body: str
    html_body: str = ""
    to_name: str = ""
    idempotency_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveryResult:
    sent: int = 0
    skipped: bool = False
    reason: str = ""
    provider_message_id: str = ""


def _clean_header_value(value: str) -> str:
    return (value or "").replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()


def _format_sender(config: EmailServiceConfiguration) -> str:
    address = _clean_header_value(config.effective_from_email)
    name = _clean_header_value(config.from_name)
    return formataddr((name, parseaddr(address)[1])) if name else address


def _extract_provider_error(body_bytes: bytes) -> str:
    text = body_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        for key in ("message", "Message", "error", "detail", "title"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, dict):
                nested = val.get("message") or val.get("detail")
                if isinstance(nested, str) and nested.strip():
                    return nested
        errors = parsed.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and isinstance(first.get("message"), str):
                return first["message"]
            if isinstance(first, str):
                return first
    return text


def _extract_provider_message_id(body_bytes: bytes) -> str:
    if not body_bytes:
        return ""
    try:
        parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        return ""
    if isinstance(parsed, dict):
        for key in ("id", "messageId", "MessageID", "message_id"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
    return ""


def _basic_auth_header(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


def build_rest_api_request(
    config: EmailServiceConfiguration, email: TransactionalEmail
) -> tuple[str, dict[str, str], bytes, str]:
    """Build (endpoint, headers, body_bytes, content_type) for the selected REST API provider."""
    endpoint = config.effective_api_endpoint
    if not endpoint:
        raise EmailDeliveryError(gettext("The e-mail REST API endpoint is not configured."), permanent=False)

    from_email = _clean_header_value(config.effective_from_email)
    from_name = _clean_header_value(config.from_name)
    from_formatted = _format_sender(config)
    to_email = _clean_header_value(email.to_email)
    to_name = _clean_header_value(email.to_name)
    reply_to = _clean_header_value(config.reply_to_email)
    subject = _clean_header_value(email.subject)

    headers: dict[str, str] = {"Accept": "application/json", "Accept-Encoding": "identity"}
    provider = config.api_provider

    if provider == EmailApiProvider.RESEND:
        headers["Authorization"] = f"Bearer {config.api_secret}"
        if email.idempotency_key:
            headers["Idempotency-Key"] = _clean_header_value(email.idempotency_key)[:256]
        payload: dict[str, Any] = {
            "from": from_formatted,
            "to": [to_email],
            "subject": subject,
            "text": email.text_body,
        }
        if email.html_body:
            payload["html"] = email.html_body
        if reply_to:
            payload["reply_to"] = reply_to
        return endpoint, headers, json.dumps(payload).encode("utf-8"), "application/json"

    if provider == EmailApiProvider.SENDGRID:
        headers["Authorization"] = f"Bearer {config.api_secret}"
        to_entry: dict[str, str] = {"email": to_email}
        if to_name:
            to_entry["name"] = to_name
        from_entry: dict[str, str] = {"email": from_email}
        if from_name:
            from_entry["name"] = from_name
        content = [{"type": "text/plain", "value": email.text_body}]
        if email.html_body:
            content.append({"type": "text/html", "value": email.html_body})
        payload = {
            "personalizations": [{"to": [to_entry]}],
            "from": from_entry,
            "subject": subject,
            "content": content,
        }
        if reply_to:
            payload["reply_to"] = {"email": reply_to}
        return endpoint, headers, json.dumps(payload).encode("utf-8"), "application/json"

    if provider == EmailApiProvider.BREVO:
        headers["api-key"] = config.api_secret
        sender_entry: dict[str, str] = {"email": from_email}
        if from_name:
            sender_entry["name"] = from_name
        recipient_entry: dict[str, str] = {"email": to_email}
        if to_name:
            recipient_entry["name"] = to_name
        payload = {
            "sender": sender_entry,
            "to": [recipient_entry],
            "subject": subject,
            "textContent": email.text_body,
        }
        if email.html_body:
            payload["htmlContent"] = email.html_body
        if reply_to:
            payload["replyTo"] = {"email": reply_to}
        return endpoint, headers, json.dumps(payload).encode("utf-8"), "application/json"

    if provider == EmailApiProvider.MAILGUN:
        headers["Authorization"] = _basic_auth_header("api", config.api_secret)
        form_data: dict[str, str] = {
            "from": from_formatted,
            "to": formataddr((to_name, to_email)) if to_name else to_email,
            "subject": subject,
            "text": email.text_body,
        }
        if email.html_body:
            form_data["html"] = email.html_body
        if reply_to:
            form_data["h:Reply-To"] = reply_to
        encoded = urlencode(form_data).encode()
        return endpoint, headers, encoded, "application/x-www-form-urlencoded"

    if provider == EmailApiProvider.POSTMARK:
        headers["X-Postmark-Server-Token"] = config.api_secret
        payload = {
            "From": from_formatted,
            "To": formataddr((to_name, to_email)) if to_name else to_email,
            "Subject": subject,
            "TextBody": email.text_body,
            "MessageStream": "outbound",
        }
        if email.html_body:
            payload["HtmlBody"] = email.html_body
        if reply_to:
            payload["ReplyTo"] = reply_to
        return endpoint, headers, json.dumps(payload).encode("utf-8"), "application/json"

    if provider == EmailApiProvider.GENERIC:
        for header_name, header_val in (config.api_extra_headers or {}).items():
            headers[_clean_header_value(header_name)] = _clean_header_value(header_val)
        if config.api_auth_type == EmailApiAuthType.BEARER:
            headers["Authorization"] = f"Bearer {config.api_secret}"
        elif config.api_auth_type == EmailApiAuthType.HEADER and config.api_auth_header:
            headers[_clean_header_value(config.api_auth_header)] = config.api_secret
        elif config.api_auth_type == EmailApiAuthType.BASIC:
            headers["Authorization"] = _basic_auth_header(config.api_username, config.api_secret)
        if email.idempotency_key:
            headers["Idempotency-Key"] = _clean_header_value(email.idempotency_key)[:256]
        to_entry = {"email": to_email}
        if to_name:
            to_entry["name"] = to_name
        from_entry = {"email": from_email}
        if from_name:
            from_entry["name"] = from_name
        payload = {
            "from": from_entry,
            "to": [to_entry],
            "subject": subject,
            "text": email.text_body,
            "html": email.html_body,
            "metadata": dict(email.metadata or {}),
        }
        if reply_to:
            payload["reply_to"] = reply_to
        return endpoint, headers, json.dumps(payload).encode("utf-8"), "application/json"

    raise EmailDeliveryError(gettext("Unsupported REST API e-mail provider."), permanent=False)


class _PinnedSocketMixin:
    def __init__(self, *args, address, **kwargs):
        self.address = address
        super().__init__(*args, **kwargs)

    def _get_socket(self, host, port, timeout):
        # smtplib retains the original hostname for SNI and certificate validation.
        return super()._get_socket(self.address, port, timeout)


class _PinnedSMTP(_PinnedSocketMixin, SMTP):
    pass


class _PinnedSMTPSSL(_PinnedSocketMixin, SMTP_SSL):
    pass


class _PinnedEmailBackend(SmtpEmailBackend):
    def __init__(self, *, address, **kwargs):
        super().__init__(**kwargs)
        self.address = address

    @property
    def connection_class(self):
        return partial(_PinnedSMTPSSL if self.use_ssl else _PinnedSMTP, address=self.address)


_SENSITIVE_HEADER_TOKENS = ("auth", "key", "token", "secret", "pass", "cred", "sig")


def _sanitize_email_error(config: EmailServiceConfiguration, text: str) -> str:
    """Scrub configured credentials and auth tokens from SMTP/HTTP error text."""
    cleaned = str(text or "")
    secrets_to_scrub: list[str] = [
        config.smtp_password,
        config.api_secret,
        getattr(settings, "EMAIL_HOST_PASSWORD", ""),
    ]
    if isinstance(config.api_extra_headers, dict):
        for header_name, header_value in config.api_extra_headers.items():
            if isinstance(header_value, str) and any(
                marker in str(header_name).lower() for marker in _SENSITIVE_HEADER_TOKENS
            ):
                secrets_to_scrub.append(header_value)
    for secret in secrets_to_scrub:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    from .audit import redact_secret_text

    return redact_secret_text(cleaned, marker="[REDACTED]")


def _smtp_backend(config: EmailServiceConfiguration) -> SmtpEmailBackend:
    if errors := config.smtp_policy_errors():
        raise EmailDeliveryError("; ".join(errors.values()))
    try:
        address = resolve_smtp_host(
            config.smtp_host,
            int(config.smtp_port),
            allow_loopback=bool(settings.DEBUG),
        )
    except ValidationError as exc:
        raise EmailDeliveryError("; ".join(exc.messages), permanent=False) from exc

    use_tls = config.smtp_security == EmailSmtpSecurity.STARTTLS
    use_ssl = config.smtp_security == EmailSmtpSecurity.SSL
    backend = _PinnedEmailBackend(
        address=address,
        host=config.smtp_host,
        port=int(config.smtp_port),
        username=config.smtp_username,
        password=config.smtp_password,
        use_tls=use_tls,
        use_ssl=use_ssl,
        timeout=int(config.timeout_seconds),
        fail_silently=False,
    )
    if use_tls or use_ssl:
        backend.ssl_context = ssl.create_default_context()

    return backend


def _deliver_django(config, email, *, connection=None) -> DeliveryResult:
    message = EmailMultiAlternatives(
        subject=_clean_header_value(email.subject),
        body=email.text_body,
        from_email=_format_sender(config),
        to=[_clean_header_value(email.to_email)],
        reply_to=[_clean_header_value(config.reply_to_email)] if config.reply_to_email else None,
        connection=connection,
    )
    if email.html_body:
        message.attach_alternative(email.html_body, "text/html")

    try:
        sent = message.send(fail_silently=False)
    except SMTPRecipientsRefused as exc:
        permanent = bool(exc.recipients) and all(500 <= code < 600 for code, _ in exc.recipients.values())
        raise EmailDeliveryError(_sanitize_email_error(config, str(exc)), permanent=permanent) from exc
    except SMTPResponseException as exc:
        permanent = 500 <= exc.smtp_code < 600 and exc.smtp_code not in {535, 530, 534}
        raise EmailDeliveryError(_sanitize_email_error(config, str(exc)), permanent=permanent) from exc
    except (SMTPException, OSError, ssl.SSLError) as exc:
        raise EmailDeliveryError(_sanitize_email_error(config, str(exc)), permanent=False) from exc

    if sent != 1:
        raise EmailDeliveryError(gettext("The e-mail server did not confirm sending the message."))
    return DeliveryResult(sent=sent)


def _deliver_rest_api(
    config: EmailServiceConfiguration,
    email: TransactionalEmail,
    *,
    http_client: httpx.Client | None = None,
    resolved_addresses: dict[str, str] | None = None,
) -> DeliveryResult:
    endpoint, headers, body, content_type = build_rest_api_request(config, email)
    allowed = getattr(settings, "EMAIL_API_ALLOWED_ORIGINS", set())
    private = getattr(settings, "EMAIL_API_ALLOWED_PRIVATE_ORIGINS", set())
    require_allowlist = bool(allowed or private) or (
        config.api_provider == EmailApiProvider.GENERIC and not settings.DEBUG
    )
    try:
        if resolved_addresses is not None and endpoint in resolved_addresses:
            address = resolved_addresses[endpoint]
        else:
            address = resolve_https_destination(
                endpoint,
                allowed=allowed,
                private=private,
                require_allowlist=require_allowlist,
            )
            if resolved_addresses is not None:
                resolved_addresses[endpoint] = address
    except ValidationError as exc:
        raise EmailDeliveryError("; ".join(exc.messages), permanent=False) from exc

    pinned_url, host_headers, extensions = pinned_request(endpoint, address)
    request_headers = {**headers, **host_headers, "Content-Type": content_type}

    owned_client: httpx.Client | None = None
    if http_client is None:
        ca_bundle = getattr(settings, "EMAIL_API_CA_BUNDLE", "") or None
        try:
            ssl_context = ssl.create_default_context(cafile=ca_bundle)
        except (ssl.SSLError, OSError) as exc:
            raise EmailDeliveryError(
                gettext("Invalid TLS CA bundle configuration for the e-mail API."), permanent=False
            ) from exc
        owned_client = httpx.Client(
            timeout=int(config.timeout_seconds),
            verify=ssl_context,
            follow_redirects=False,
            trust_env=False,
        )
        active_client = owned_client
    else:
        active_client = http_client

    try:
        with active_client.stream(
            "POST",
            pinned_url,
            content=body,
            headers=request_headers,
            extensions=extensions,
        ) as response:
            declared = response.headers.get("Content-Length", "")
            if declared:
                try:
                    if int(declared) > MAX_EMAIL_API_RESPONSE_BYTES:
                        raise EmailDeliveryError(
                            gettext("The e-mail API response exceeded the maximum allowed size.")
                        )
                except ValueError as exc:
                    raise EmailDeliveryError(
                        gettext("The e-mail API returned an invalid Content-Length header.")
                    ) from exc
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > MAX_EMAIL_API_RESPONSE_BYTES:
                    raise EmailDeliveryError(
                        gettext("The e-mail API response exceeded the maximum allowed size.")
                    )
                chunks.append(chunk)
            status_code = response.status_code
            raw_body = b"".join(chunks)
    except EmailDeliveryError:
        raise
    except httpx.HTTPError as exc:
        if resolved_addresses is not None:
            resolved_addresses.pop(endpoint, None)
        raise EmailDeliveryError(
            gettext("Could not reach the e-mail API: %(error)s")
            % {"error": _sanitize_email_error(config, str(exc))[:300]},
            permanent=False,
        ) from exc
    finally:
        if owned_client is not None and hasattr(owned_client, "close"):
            owned_client.close()

    if 200 <= status_code < 300:
        return DeliveryResult(sent=1, provider_message_id=_extract_provider_message_id(raw_body))

    sanitized = _sanitize_email_error(config, _extract_provider_error(raw_body))
    detail = " ".join(sanitized.split())[:300]
    message = (
        gettext("The e-mail API returned HTTP %(status)s: %(detail)s")
        % {"status": status_code, "detail": detail}
        if detail
        else gettext("The e-mail API returned HTTP %(status)s.") % {"status": status_code}
    )
    raise EmailDeliveryError(
        message,
        permanent=status_code in PERMANENT_HTTP_STATUSES,
        status_code=status_code,
    )


class EmailBatchTransport:
    """Reuse one SMTP or HTTPS connection across a batch of transactional e-mails."""

    def __init__(self, config: EmailServiceConfiguration) -> None:
        self.config = config
        self._smtp_connection: SmtpEmailBackend | None = None
        self._http_client: httpx.Client | None = None
        self._resolved_addresses: dict[str, str] = {}

    def __enter__(self) -> EmailBatchTransport:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._smtp_connection is not None:
            try:
                self._smtp_connection.close()
            except Exception:
                pass
            finally:
                self._smtp_connection = None
        if self._http_client is not None:
            try:
                self._http_client.close()
            finally:
                self._http_client = None

    def send(self, email: TransactionalEmail) -> DeliveryResult:
        if self.config.transport == EmailTransport.DISABLED:
            return DeliveryResult(
                sent=0,
                skipped=True,
                reason=gettext("E-mail delivery is disabled by the administrator."),
            )
        if self.config.transport == EmailTransport.ENVIRONMENT:
            return _deliver_django(self.config, email)
        if self.config.transport == EmailTransport.SMTP:
            if self._smtp_connection is None:
                self._smtp_connection = _smtp_backend(self.config)
                try:
                    self._smtp_connection.open()
                except (SMTPException, OSError, ssl.SSLError) as exc:
                    try:
                        self._smtp_connection.close()
                    except Exception:
                        pass
                    self._smtp_connection = None
                    raise EmailDeliveryError(
                        _sanitize_email_error(self.config, str(exc)), permanent=False
                    ) from exc
            try:
                return _deliver_django(self.config, email, connection=self._smtp_connection)
            except EmailDeliveryError:
                if self._smtp_connection is not None:
                    try:
                        self._smtp_connection.close()
                    except Exception:
                        pass
                    self._smtp_connection = None
                raise
        if self.config.transport == EmailTransport.REST_API:
            if self._http_client is None:
                ca_bundle = getattr(settings, "EMAIL_API_CA_BUNDLE", "") or None
                try:
                    ssl_context = ssl.create_default_context(cafile=ca_bundle)
                except (ssl.SSLError, OSError) as exc:
                    raise EmailDeliveryError(
                        gettext("Invalid TLS CA bundle configuration for the e-mail API."), permanent=False
                    ) from exc
                self._http_client = httpx.Client(
                    timeout=int(self.config.timeout_seconds),
                    verify=ssl_context,
                    follow_redirects=False,
                    trust_env=False,
                )
            return _deliver_rest_api(
                self.config,
                email,
                http_client=self._http_client,
                resolved_addresses=self._resolved_addresses,
            )
        raise EmailDeliveryError(gettext("Unsupported e-mail transport configuration."))


def deliver_email(
    email: TransactionalEmail,
    *,
    config: EmailServiceConfiguration | None = None,
) -> DeliveryResult:
    """Deliver a transactional e-mail using the active admin configuration."""
    active_config = config if config is not None else EmailServiceConfiguration.load()
    if active_config.transport == EmailTransport.DISABLED:
        return DeliveryResult(
            sent=0,
            skipped=True,
            reason=gettext("E-mail delivery is disabled by the administrator."),
        )
    if active_config.transport == EmailTransport.ENVIRONMENT:
        return _deliver_django(active_config, email)
    if active_config.transport == EmailTransport.SMTP:
        return _deliver_django(active_config, email, connection=_smtp_backend(active_config))
    if active_config.transport == EmailTransport.REST_API:
        return _deliver_rest_api(active_config, email)
    raise EmailDeliveryError(gettext("Unsupported e-mail transport configuration."))


def send_test_email(
    *,
    recipient_email: str,
    actor,
    config: EmailServiceConfiguration | None = None,
) -> DeliveryResult:
    """Send a test transactional e-mail, update diagnostic state, and append an audit event."""
    from core.email_templates import render_test_email

    active_config = config if config is not None else EmailServiceConfiguration.load()
    if active_config.transport == EmailTransport.DISABLED:
        raise EmailDeliveryError(
            gettext("E-mail delivery is disabled. Enable SMTP, REST API or server environment to test.")
        )

    message = render_test_email(active_config, recipient_email=recipient_email, actor=actor)
    now = timezone.now()
    error_text = ""
    result = DeliveryResult()
    try:
        result = deliver_email(message, config=active_config)
    except Exception as exc:
        error_text = _sanitize_email_error(active_config, str(exc))[:2000]
        _record_test_outcome(
            active_config=active_config,
            tested_at=now,
            ok=False,
            error=error_text,
            recipient_email=recipient_email,
            actor=actor,
        )
        raise

    _record_test_outcome(
        active_config=active_config,
        tested_at=now,
        ok=True,
        error="",
        recipient_email=recipient_email,
        actor=actor,
        provider_message_id=result.provider_message_id,
    )
    return result


def _record_test_outcome(
    *,
    active_config: EmailServiceConfiguration,
    tested_at,
    ok: bool,
    error: str,
    recipient_email: str,
    actor,
    provider_message_id: str = "",
) -> None:
    with transaction.atomic():
        current = EmailServiceConfiguration.load(for_update=True)
        if current.updated_at == active_config.updated_at and (
            current.last_tested_at is None or current.last_tested_at <= tested_at
        ):
            if current._state.adding:
                current.save()
            EmailServiceConfiguration.objects.filter(pk=current.pk).update(
                last_tested_at=tested_at,
                last_test_ok=ok,
                last_test_error=error,
            )
        AuditEvent.append(
            action="EMAIL_SERVICE_TESTED",
            object_type="core.emailserviceconfiguration",
            object_id="1",
            actor=actor,
            metadata={
                "transport": active_config.transport,
                "api_provider": active_config.api_provider
                if active_config.transport == EmailTransport.REST_API
                else "",
                "recipient": _clean_header_value(recipient_email),
                "ok": ok,
                "provider_message_id": provider_message_id,
                **({"error": error[:500]} if error else {}),
            },
        )
