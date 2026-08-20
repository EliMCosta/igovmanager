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
from integrations.models import GLPIConnection, GLPIVersion, WebhookEvent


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
        webhook_secret="webhook-secret",
    )


@pytest.mark.django_db
def test_webhook_requires_signature_and_is_idempotent(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    assert client.post(url, body, content_type="application/json").status_code == 401
    signature = hmac.new(connection.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"HTTP_X_GLPI_SIGNATURE": f"sha256={signature}", "HTTP_X_GLPI_DELIVERY": "event-1"}
    assert client.post(url, body, content_type="application/json", **headers).status_code == 202
    duplicate = client.post(url, body, content_type="application/json", **headers)
    assert duplicate.json()["duplicate"] is True
    assert WebhookEvent.objects.count() == 1
    assert BackgroundJob.objects.filter(job_type="glpi.process_webhook").count() == 1


@pytest.mark.django_db
def test_webhook_rejects_expired_timestamp(client, connection):
    url = reverse("integrations:glpi-webhook", args=[connection.pk])
    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    signature = hmac.new(connection.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    timestamp = int((datetime.now(tz=UTC) - timedelta(minutes=6)).timestamp())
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
    body = b"[]"
    signature = hmac.new(connection.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"HTTP_X_GLPI_SIGNATURE": f"sha256={signature}"}

    assert client.post(url, body, content_type="application/json", **headers).status_code == 400

    body = json.dumps({"itemtype": "Ticket", "id": 10}).encode()
    signature = hmac.new(connection.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GLPI_SIGNATURE=f"sha256={signature}",
        HTTP_X_GLPI_DELIVERY="x" * 256,
    )
    assert response.status_code == 400
    assert not WebhookEvent.objects.exists()


@pytest.mark.django_db
def test_glpi_sync_interval_must_be_positive(connection):
    connection.sync_interval_minutes = 0
    with pytest.raises(ValidationError):
        connection.full_clean()


@pytest.mark.django_db
@patch("integrations.glpi.httpx.post")
def test_glpi_11_uses_oauth_password_grant_and_pinned_api(mock_post, connection):
    token_response = Mock(is_error=False)
    token_response.json.return_value = {"access_token": "abc", "expires_in": 3600}
    mock_post.return_value = token_response
    assert V11GLPIClient(connection)._access_token() == "abc"
    assert mock_post.call_args.args[0] == "https://glpi.example/api.php/token"
    assert mock_post.call_args.kwargs["data"]["grant_type"] == "password"
    assert V11GLPIClient(connection).api_root == "https://glpi.example/api.php/v2.3/"


@pytest.mark.django_db
@patch("integrations.glpi.httpx.get")
def test_glpi_10_uses_app_and_user_tokens(mock_get):
    connection = GLPIConnection.objects.create(
        name="GLPI 10",
        base_url="https://legacy.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )
    response = Mock(is_error=False)
    response.json.return_value = {"session_token": "session"}
    mock_get.return_value = response
    assert LegacyGLPIClient(connection)._session_token() == "session"
    assert mock_get.call_args.kwargs["headers"]["App-Token"] == "app"
    assert mock_get.call_args.kwargs["headers"]["Authorization"] == "user_token user"
