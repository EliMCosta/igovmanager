from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import BackgroundJob
from integrations.glpi import LegacyGLPIClient, V11GLPIClient
from integrations.jobs import process_webhook
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    WebhookEvent,
    WebhookState,
)


@pytest.fixture
def connection():
    return GLPIConnection.objects.create(
        name="GLPI homologação",
        base_url="https://glpi.example/",
        version=GLPIVersion.V11,
        client_id="client",
        client_secret="secret",
        oauth_username="robot",
        oauth_password="password",
        app_token="app",
        user_token="user",
        webhook_secret="webhook-secret",
    )


@pytest.mark.django_db
def test_webhook_requires_signature_and_is_idempotent(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    timestamp = str(int(datetime.now(tz=UTC).timestamp()))
    unsigned = {"HTTP_X_GLPI_TIMESTAMP": timestamp, "HTTP_X_GLPI_DELIVERY": "event-1"}
    assert client.post(url, body, content_type="application/json", **unsigned).status_code == 401
    signature = hmac.new(
        connection.webhook_secret.encode(),
        body + timestamp.encode(),
        hashlib.sha256,
    ).hexdigest()
    headers = {**unsigned, "HTTP_X_GLPI_SIGNATURE": f"sha256={signature}"}
    assert client.post(url, body, content_type="application/json", **headers).status_code == 202
    duplicate = client.post(url, body, content_type="application/json", **headers)
    assert duplicate.json()["duplicate"] is True
    assert WebhookEvent.objects.count() == 1
    assert BackgroundJob.objects.filter(job_type="glpi.process_webhook").count() == 1


@pytest.mark.django_db
def test_webhook_rejects_non_ascii_signature_without_creating_event(client, connection):
    response = client.post(
        reverse("integrations:glpi-webhook", args=[connection.pk]),
        b'{"itemtype":"Ticket","id":10}',
        content_type="application/json",
        HTTP_X_GLPI_TIMESTAMP=str(int(datetime.now(tz=UTC).timestamp())),
        HTTP_X_GLPI_SIGNATURE="sha256=é",
    )
    assert response.status_code == 401
    assert not WebhookEvent.objects.exists()
    assert not BackgroundJob.objects.filter(job_type="glpi.process_webhook").exists()


@pytest.mark.django_db
def test_queued_webhook_respects_connection_disabled_after_receipt(connection):
    event = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="disabled-before-processing",
        payload={"itemtype": "Ticket", "id": 10},
    )
    connection.enabled = False
    connection.save()
    with patch("integrations.jobs.client_for") as factory:
        with pytest.raises(ValidationError, match="disabled"):
            process_webhook({"event_id": event.pk})
    factory.assert_not_called()
    event.refresh_from_db()
    assert event.state == WebhookState.FAILED
    assert "disabled" in event.error
    assert not ExternalMapping.objects.exists()


@pytest.mark.django_db
def test_native_glpi_11_signature_and_configured_item_type_are_accepted(client, connection):
    from integrations.models import GLPIWebhookSubscription

    subscription = GLPIWebhookSubscription.objects.create(connection=connection, item_type="Computer")
    url = reverse("integrations:glpi-subscription-webhook", args=[connection.pk, subscription.pk])
    body = json.dumps({"event": "item_update", "item": {"id": 10}}).encode()
    timestamp = str(int(datetime.now(tz=UTC).timestamp()))
    signature = hmac.new(
        subscription.secret.encode(),
        body + timestamp.encode(),
        hashlib.sha256,
    ).hexdigest()

    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_SIGNATURE=signature,
        HTTP_X_GLPI_TIMESTAMP=timestamp,
    )

    assert response.status_code == 202
    assert WebhookEvent.objects.get().payload["itemtype"] == "Computer"


@pytest.mark.django_db
def test_webhook_processing_refetches_canonical_remote_item(connection):
    event = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="event-refetch",
        payload={
            "itemtype": "Ticket",
            "item": {"id": 10, "name": "Conteúdo parcial do webhook"},
        },
    )
    remote = Mock()
    remote.get.return_value = {"id": 10, "name": "Conteúdo canônico"}

    with patch("integrations.jobs.client_for", return_value=remote):
        result = process_webhook({"event_id": event.pk})

    remote.get.assert_called_once_with("Ticket", "10")
    mapping = ExternalMapping.objects.get(pk=result["mapping_id"])
    assert mapping.baseline_external["name"] == "Conteúdo canônico"
    event.refresh_from_db()
    assert event.state == WebhookState.PROCESSED


@pytest.mark.django_db
def test_webhook_has_no_public_challenge_endpoint(client, connection):
    """O desafio GET devolvia HMAC(secret, dados_do_chamador) sem autenticação:
    qualquer um obtinha assinaturas válidas para o POST (oráculo de assinatura)."""
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    response = client.get(url, {"crc_token": "qualquer-coisa"})
    assert response.status_code == 405


@pytest.mark.django_db
def test_webhook_requires_timestamp(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    signature = hmac.new(connection.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_SIGNATURE=f"sha256={signature}",
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_webhook_rejects_expired_timestamp(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    timestamp = int((datetime.now(tz=UTC) - timedelta(minutes=6)).timestamp())
    signature = hmac.new(
        connection.webhook_secret.encode(),
        body + str(timestamp).encode(),
        hashlib.sha256,
    ).hexdigest()
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_SIGNATURE=f"sha256={signature}",
        HTTP_X_GLPI_TIMESTAMP=str(timestamp),
    )
    assert response.status_code == 401


@pytest.mark.django_db
def test_webhook_rejects_non_object_payload_and_long_delivery_id(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    timestamp = str(int(datetime.now(tz=UTC).timestamp()))

    def signed(body):
        signature = hmac.new(
            connection.webhook_secret.encode(),
            body + timestamp.encode(),
            hashlib.sha256,
        ).hexdigest()
        return {"HTTP_X_GLPI_SIGNATURE": f"sha256={signature}", "HTTP_X_GLPI_TIMESTAMP": timestamp}

    assert client.post(url, b"[]", content_type="application/json", **signed(b"[]")).status_code == 400

    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_DELIVERY="x" * 256,
        **signed(body),
    )
    assert response.status_code == 400
    assert not WebhookEvent.objects.exists()


@pytest.mark.django_db
def test_glpi_sync_interval_must_be_positive(connection):
    connection.sync_interval_minutes = 0
    with pytest.raises(ValidationError):
        connection.full_clean()


@pytest.mark.django_db
@patch("integrations.glpi._bounded_request")
def test_glpi_11_uses_oauth_password_grant_and_pinned_api(mock_request, connection):
    token_response = Mock(is_error=False)
    token_response.json.return_value = {"access_token": "abc", "expires_in": 3600}
    mock_request.return_value = token_response
    assert V11GLPIClient(connection)._access_token() == "abc"
    assert mock_request.call_args.args == ("POST", "https://glpi.example/api.php/token")
    assert mock_request.call_args.kwargs["data"]["grant_type"] == "password"
    assert V11GLPIClient(connection).api_root == "https://glpi.example/api.php/v2.3/"


@pytest.mark.django_db
@patch("integrations.glpi._bounded_request")
def test_glpi_10_uses_app_and_user_tokens(mock_request):
    connection = GLPIConnection.objects.create(
        name="GLPI 10",
        base_url="https://legacy.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )
    response = Mock(is_error=False)
    response.json.return_value = {"session_token": "session"}
    mock_request.return_value = response
    assert LegacyGLPIClient(connection)._session_token() == "session"
    assert mock_request.call_args.args == (
        "GET",
        "https://legacy.example/apirest.php/initSession",
    )
    assert mock_request.call_args.kwargs["headers"]["App-Token"] == "app"
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "user_token user"


@pytest.mark.django_db
@pytest.mark.parametrize("body", [b"\xff", b'{"name":"\xff"}'])
def test_webhook_rejects_invalid_encoding(client, connection, body):
    timestamp = str(int(datetime.now(tz=UTC).timestamp()))
    signature = hmac.new(
        connection.webhook_secret.encode(), body + timestamp.encode(), hashlib.sha256
    ).hexdigest()
    response = client.post(
        reverse("integrations:glpi-webhook", args=[connection.pk]),
        body,
        content_type="application/json",
        HTTP_X_GLPI_TIMESTAMP=timestamp,
        HTTP_X_GLPI_SIGNATURE=signature,
    )
    assert response.status_code == 400
    assert response.json() == {"error": "JSON inválido."}
    assert not WebhookEvent.objects.exists()
    assert not BackgroundJob.objects.filter(job_type="glpi.process_webhook").exists()
