from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from integrations.glpi import (
    GLPIError,
    LegacyGLPIClient,
    V11GLPIClient,
    _bounded_request,
)
from integrations.models import GLPIConnection, GLPIVersion


def legacy_connection() -> GLPIConnection:
    return GLPIConnection(
        name="Legacy GLPI",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )


def modern_connection() -> GLPIConnection:
    return GLPIConnection(
        name="Modern GLPI",
        base_url="https://glpi.example/",
        version=GLPIVersion.V11,
        app_token="app",
        user_token="user",
        client_id="client",
        client_secret="secret",
        oauth_username="robot",
        oauth_password="password",
        access_token="access",
        token_expires_at=timezone.now() + timedelta(hours=1),
    )


def test_legacy_lists_include_active_and_deleted_items():
    client = LegacyGLPIClient(legacy_connection())

    with patch.object(
        client,
        "_all_raw",
        side_effect=[
            [{"id": 1, "is_deleted": 0}],
            [{"id": 2, "is_deleted": 1}],
        ],
    ) as all_raw:
        assert client.list("Computer", start=0, limit=10) == [
            {"id": 1, "is_deleted": 0},
            {"id": 2, "is_deleted": 1},
        ]

    assert [call.kwargs["is_deleted"] for call in all_raw.call_args_list] == [False, True]


def test_glpi_11_uses_namespaced_routes_and_legacy_bridge():
    connection = modern_connection()
    client = V11GLPIClient(connection)
    response = Mock(status_code=200, is_error=False, content=b"[]", text="")
    response.json.return_value = []

    with patch("integrations.glpi._bounded_request", return_value=response) as request:
        assert client.list("Computer", start=20, limit=10) == []

    assert request.call_args.args[:2] == (
        "GET",
        "https://glpi.example/api.php/v2.3/Assets/Computer",
    )
    assert request.call_args.kwargs["params"] == {"start": 20, "limit": 10}

    client.legacy.list = Mock(return_value=[{"id": 1}])
    assert client.list("Supplier") == [{"id": 1}]
    client.legacy.list.assert_called_once_with("Supplier", start=0, limit=200)


def test_glpi_11_connection_test_validates_both_apis():
    client = V11GLPIClient(modern_connection())
    client.list = Mock(return_value=[])
    client.legacy._raw_list = Mock(return_value=[])

    client.test_connection()

    assert [call.args[0] for call in client.list.call_args_list] == list(client.ROUTES)
    assert [call.args[0] for call in client.legacy._raw_list.call_args_list] == list(client.LEGACY_TYPES)


def test_glpi_11_requires_legacy_bridge_credentials():
    connection = modern_connection()
    connection.app_token = ""
    connection.user_token = ""

    with pytest.raises(ValidationError, match="App-Token/User-Token"):
        connection.clean()


def test_bounded_request_raises_glpi_error_for_missing_or_invalid_ca_bundle(settings, tmp_path):
    missing_ca = tmp_path / "missing-ca.pem"
    invalid_ca = tmp_path / "invalid-ca.pem"
    invalid_ca.write_text("not a pem certificate")

    for ca_path in (missing_ca, invalid_ca):
        settings.GLPI_CA_BUNDLE = str(ca_path)
        with (
            patch("integrations.glpi.validate_outbound_url", return_value="93.184.216.34"),
            pytest.raises(GLPIError, match="TLS CA bundle"),
        ):
            _bounded_request(
                "GET",
                "https://glpi.example/apirest.php/Computer",
                timeout=LegacyGLPIClient.timeout,
                verify=True,
            )


def test_v11_client_tracks_pages_fetched_across_routes_and_legacy(settings):
    connection = modern_connection()
    client = V11GLPIClient(connection)
    response = Mock(status_code=200, is_error=False, content=b"[]", text="")
    response.json.return_value = []

    with patch("integrations.glpi._bounded_request", return_value=response):
        client.list("Computer", start=0, limit=200)
        assert client._sync_pages_fetched == 1
        assert client.pages_fetched == 1

    with patch.object(client.legacy, "_raw_list", return_value=[]):
        client.list("Supplier", start=0, limit=200)
        # Supplier delegates to LegacyGLPIClient (1 active + 1 deleted page).
        assert client.legacy._sync_pages_fetched == 2
        assert client.pages_fetched == 3


def test_legacy_all_raw_pagination_fingerprint_distinguishes_zero_from_missing_id():
    client = LegacyGLPIClient(legacy_connection())
    page1 = [{"id": 0, "name": "Zero"}] + [{"id": i, "name": f"T{i}"} for i in range(1, 200)]
    page2 = [{"id": None, "name": "Missing"}] + [{"id": i, "name": f"T{i}"} for i in range(1, 200)]

    def fake_raw_list(item_type, *, start=0, limit=200, is_deleted=None, newest_first=False):
        if start == 0:
            return list(page1)
        if start == 200:
            return list(page2)
        return []

    with patch.object(client, "_raw_list", side_effect=fake_raw_list):
        items = client._all_raw("Ticket", is_deleted=False)

    assert len(items) == 400
    assert items[0]["id"] == 0
    assert items[200]["id"] is None

    with (
        patch.object(client, "_raw_list", return_value=list(page1)),
        pytest.raises(GLPIError, match="did not advance"),
    ):
        client._all_raw("Ticket", is_deleted=False)
