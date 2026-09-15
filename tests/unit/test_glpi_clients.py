from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from integrations.glpi import (
    GOVTIC_CONTRACT_COST_NAME,
    GLPIError,
    LegacyGLPIClient,
    V11GLPIClient,
)
from integrations.models import GLPIConnection, GLPIVersion

pytestmark = pytest.mark.locale("pt-br")


def legacy_connection() -> GLPIConnection:
    return GLPIConnection(
        name="GLPI legado",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )


def modern_connection() -> GLPIConnection:
    return GLPIConnection(
        name="GLPI moderno",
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


def test_legacy_contracts_are_enriched_from_real_relation_resources():
    client = LegacyGLPIClient(legacy_connection())
    responses = {
        "Contract": [{"id": 9, "num": "42/2026", "name": "Contrato"}],
        "Contract_Supplier": [{"id": 4, "contracts_id": 9, "suppliers_id": 7}],
        "ContractCost": [
            {"id": 5, "contracts_id": 9, "name": "Parcela 1", "cost": "1000.0000"},
            {"id": 6, "contracts_id": 9, "name": "Parcela 2", "cost": "500.0000"},
        ],
    }

    with patch.object(
        client,
        "_raw_list",
        side_effect=lambda item_type, **kwargs: ([] if kwargs.get("is_deleted") else responses[item_type]),
    ):
        contract = client.list("Contract")[0]

    assert contract["suppliers_id"] == 7
    assert contract["cost"] == "1500.0000"


def test_legacy_contract_with_multiple_suppliers_fails_explicitly():
    client = LegacyGLPIClient(legacy_connection())
    responses = {
        "Contract": [{"id": 9, "num": "42/2026"}],
        "Contract_Supplier": [
            {"id": 4, "contracts_id": 9, "suppliers_id": 7},
            {"id": 5, "contracts_id": 9, "suppliers_id": 8},
        ],
        "ContractCost": [],
    }

    with (
        patch.object(
            client,
            "_raw_list",
            side_effect=lambda item_type, **kwargs: (
                [] if kwargs.get("is_deleted") else responses[item_type]
            ),
        ),
        pytest.raises(GLPIError, match="possui 2 fornecedores"),
    ):
        client.list("Contract")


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


def test_legacy_contract_create_writes_supplier_and_cost_as_relations():
    client = LegacyGLPIClient(legacy_connection())
    supplier_rows: list[dict] = []
    cost_rows: list[dict] = []

    def request(method, path, **kwargs):
        if (method, path) == ("POST", "Contract"):
            assert "cost" not in kwargs["json"]["input"]
            assert "suppliers_id" not in kwargs["json"]["input"]
            return {"id": 9}
        if (method, path) == ("POST", "Contract_Supplier"):
            supplier_rows.append({"id": 4, **kwargs["json"]["input"]})
            return {"id": 4}
        if (method, path) == ("POST", "ContractCost"):
            cost_rows.append({"id": 5, **kwargs["json"]["input"]})
            return {"id": 5}
        if (method, path) == ("GET", "Contract_Supplier"):
            return supplier_rows
        if (method, path) == ("GET", "ContractCost"):
            return cost_rows
        if (method, path) == ("GET", "Contract/9"):
            return {"id": 9, "name": "Contrato", "num": "42/2026"}
        raise AssertionError(f"Chamada inesperada: {method} {path}")

    with patch.object(client, "request", side_effect=request) as mocked_request:
        contract = client.create(
            "Contract",
            {
                "name": "Contrato",
                "num": "42/2026",
                "cost": "1500.00",
                "suppliers_id": "7",
            },
        )

    assert contract["cost"] == "1500.00"
    assert contract["suppliers_id"] == "7"
    assert supplier_rows == [{"id": 4, "contracts_id": "9", "suppliers_id": "7"}]
    assert cost_rows == [
        {
            "id": 5,
            "contracts_id": "9",
            "name": GOVTIC_CONTRACT_COST_NAME,
            "cost": "1500.00",
        }
    ]
    called_paths = [(call.args[0], call.args[1]) for call in mocked_request.call_args_list]
    assert ("POST", "Contract_Supplier") in called_paths
    assert ("POST", "ContractCost") in called_paths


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
    assert client.list("Contract") == [{"id": 1}]
    client.legacy.list.assert_called_once_with("Contract", start=0, limit=200)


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
