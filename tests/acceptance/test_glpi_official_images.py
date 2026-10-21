from __future__ import annotations

import os
from uuid import uuid4

import pytest

from governance.models import Supplier, TopologyNode
from integrations.glpi import client_for, close_client
from integrations.models import (
    ExternalEntityType,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
)
from integrations.sync import SYNC_RESOURCES, sync_external_item


def _cnpj(root: str) -> str:
    digits = [int(value) for value in root]
    for weights in (
        (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
        (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
    ):
        remainder = sum(value * weight for value, weight in zip(digits, weights, strict=True)) % 11
        digits.append(0 if remainder < 2 else 11 - remainder)
    return "".join(str(value) for value in digits)


def _created_id(result: dict) -> str:
    assert result.get("id"), result
    return str(result["id"])


@pytest.mark.external
@pytest.mark.django_db
@pytest.mark.parametrize("version", [GLPIVersion.V10, GLPIVersion.V11])
def test_complete_sync_against_official_glpi_image(version):
    base_url = os.getenv(f"GLPI{version}_E2E_URL")
    if not base_url:
        pytest.fail(f"Set GLPI{version}_E2E_URL to run the official container test.")

    suffix = uuid4().hex[:10]
    connection = GLPIConnection.objects.create(
        name=f"GLPI {version} official {suffix}",
        base_url=base_url,
        version=version,
        api_version="v2.3",
        direction=SyncDirection.BIDIRECTIONAL,
        supplier_tax_country="BR",
        verify_tls=True,
        app_token=os.getenv(f"GLPI{version}_E2E_APP_TOKEN", "govtic-e2e-app-token"),
        user_token=os.getenv(f"GLPI{version}_E2E_USER_TOKEN", "govtic-e2e-user-token"),
        client_id=(
            os.getenv("GLPI11_E2E_CLIENT_ID", "govtic-e2e-client") if version == GLPIVersion.V11 else ""
        ),
        client_secret=(
            os.getenv("GLPI11_E2E_CLIENT_SECRET", "govtic-e2e-secret") if version == GLPIVersion.V11 else ""
        ),
        oauth_username=(os.getenv("GLPI11_E2E_USERNAME", "glpi") if version == GLPIVersion.V11 else ""),
        oauth_password=(os.getenv("GLPI11_E2E_PASSWORD", "glpi") if version == GLPIVersion.V11 else ""),
    )
    connection.full_clean()
    client = client_for(connection)
    try:
        client.test_connection()
        for _, item_type in SYNC_RESOURCES:
            assert isinstance(client.list(item_type, start=0, limit=1), list)
        assert isinstance(client.list("Ticket", start=0, limit=1), list)
        assert isinstance(client.list("Change", start=0, limit=1), list)
        supplier_id = _created_id(
            client.create(
                "Supplier",
                {
                    "name": f"iGovManager Supplier {version} {suffix}",
                    "comment": f"Trade name {suffix}",
                    "registration_number": _cnpj(
                        "123456780001" if version == GLPIVersion.V10 else "123456790001"
                    ),
                    "is_deleted": False,
                },
            )
        )
        computer_id = _created_id(
            client.create("Computer", {"name": f"iGovManager Computer {version} {suffix}"})
        )

        supplier_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.SUPPLIER,
            "Supplier",
            client.get("Supplier", supplier_id),
        )
        computer_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CI,
            "Computer",
            client.get("Computer", computer_id),
        )
        assert TopologyNode.objects.get(pk=computer_mapping.local_id).active

        supplier = Supplier.objects.get(pk=supplier_mapping.local_id)
        supplier.trade_name = f"Updated trade name {suffix}"
        supplier.save()
        supplier_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.SUPPLIER,
            "Supplier",
            client.get("Supplier", supplier_id),
        )
        assert supplier_mapping.state == SyncState.SYNCED
        assert client.get("Supplier", supplier_id)["comment"] == supplier.trade_name

        client.update("Computer", computer_id, {"is_deleted": True})
        deleted_computer = next(
            item for item in client.list("Computer", start=0, limit=200) if str(item["id"]) == computer_id
        )
        computer_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CI,
            "Computer",
            deleted_computer,
        )
        assert not TopologyNode.objects.get(pk=computer_mapping.local_id).active
    finally:
        close_client(client)


pytestmark = pytest.mark.external
