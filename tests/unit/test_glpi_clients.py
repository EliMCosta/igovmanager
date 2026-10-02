from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from integrations.glpi import (
    LegacyGLPIClient,
    V11GLPIClient,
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
