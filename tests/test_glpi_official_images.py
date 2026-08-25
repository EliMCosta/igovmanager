from __future__ import annotations

import os
from decimal import Decimal
from uuid import uuid4

import pytest

from governance.models import Contract, InstrumentType, Supplier, TopologyEdge, TopologyNode
from integrations.glpi import GLPIError, client_for, close_client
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


@pytest.mark.django_db
@pytest.mark.parametrize("version", [GLPIVersion.V10, GLPIVersion.V11])
def test_complete_sync_against_official_glpi_image(version):
    base_url = os.getenv(f"GLPI{version}_E2E_URL")
    if not base_url:
        pytest.skip(f"Defina GLPI{version}_E2E_URL para executar o teste de contêiner oficial.")

    suffix = uuid4().hex[:10]
    connection = GLPIConnection.objects.create(
        name=f"GLPI {version} oficial {suffix}",
        base_url=base_url,
        version=version,
        api_version="v2.3",
        direction=SyncDirection.BIDIRECTIONAL,
        verify_tls=False,
        app_token=os.getenv(f"GLPI{version}_E2E_APP_TOKEN", "govtic-e2e-app-token"),
        user_token=os.getenv(f"GLPI{version}_E2E_USER_TOKEN", "govtic-e2e-user-token"),
        client_id=(
            os.getenv("GLPI11_E2E_CLIENT_ID", "govtic-e2e-client")
            if version == GLPIVersion.V11
            else ""
        ),
        client_secret=(
            os.getenv("GLPI11_E2E_CLIENT_SECRET", "govtic-e2e-secret")
            if version == GLPIVersion.V11
            else ""
        ),
        oauth_username=(
            os.getenv("GLPI11_E2E_USERNAME", "glpi")
            if version == GLPIVersion.V11
            else ""
        ),
        oauth_password=(
            os.getenv("GLPI11_E2E_PASSWORD", "glpi")
            if version == GLPIVersion.V11
            else ""
        ),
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
                    "name": f"GovTIC Supplier {version} {suffix}",
                    "comment": f"Fantasia {suffix}",
                    "registration_number": _cnpj(
                        "123456780001" if version == GLPIVersion.V10 else "123456790001"
                    ),
                    "is_deleted": False,
                },
            )
        )
        computer_id = _created_id(
            client.create("Computer", {"name": f"GovTIC Computer {version} {suffix}"})
        )
        contract_id = _created_id(
            client.create(
                "Contract",
                {
                    "name": f"GovTIC Contract {version} {suffix}",
                    "num": f"{suffix}/2026",
                    "begin_date": "2026-01-01",
                    "duration": 12,
                    "cost": "1500.00",
                    "suppliers_id": supplier_id,
                    "is_deleted": False,
                },
            )
        )
        link_id = _created_id(
            client.create(
                "Contract_Item",
                {
                    "contracts_id": contract_id,
                    "items_id": computer_id,
                    "itemtype": "Computer",
                },
            )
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
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        link_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT_CI,
            "Contract_Item",
            client.get("Contract_Item", link_id),
        )

        supplier = Supplier.objects.get(pk=supplier_mapping.local_id)
        contract = Contract.objects.get(pk=contract_mapping.local_id)
        edge = TopologyEdge.objects.get(pk=link_mapping.local_id)
        assert contract.supplier == supplier
        assert contract.current_value == Decimal("1500.00")
        assert contract.current_end_date.isoformat() == "2027-01-01"
        assert edge.source_id == computer_mapping.local_id
        assert edge.target.contract_id == contract.pk

        supplier.trade_name = f"Fantasia atualizada {suffix}"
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

        replacement_supplier_id = _created_id(
            client.create(
                "Supplier",
                {
                    "name": f"GovTIC Replacement Supplier {version} {suffix}",
                    "is_deleted": False,
                },
            )
        )
        replacement_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.SUPPLIER,
            "Supplier",
            client.get("Supplier", replacement_supplier_id),
        )
        contract.supplier = Supplier.objects.get(pk=replacement_mapping.local_id)
        contract.save(update_fields=["supplier", "updated_at"])
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        assert contract_mapping.state == SyncState.SYNCED
        assert str(client.get("Contract", contract_id)["suppliers_id"]) == replacement_supplier_id

        instrument = contract.instruments.get(instrument_type=InstrumentType.ORIGINAL, sequence=0)
        instrument.value = Decimal("3250.50")
        instrument.save()
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        assert contract_mapping.state == SyncState.SYNCED
        assert Decimal(client.get("Contract", contract_id)["cost"]) == Decimal("3250.50")

        instrument.value = None
        instrument.save()
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        assert contract_mapping.state == SyncState.SYNCED
        assert client.get("Contract", contract_id)["cost"] is None

        client.create(
            "ContractCost",
            {"contracts_id": contract_id, "name": "Parcela A", "cost": "1000.00"},
        )
        client.create(
            "ContractCost",
            {"contracts_id": contract_id, "name": "Parcela B", "cost": "500.00"},
        )
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        contract.refresh_from_db()
        assert contract.current_value == Decimal("1500.00")
        instrument = contract.instruments.get(instrument_type=InstrumentType.ORIGINAL, sequence=0)
        instrument.value = Decimal("2000.00")
        instrument.save()
        contract_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT,
            "Contract",
            client.get("Contract", contract_id),
        )
        assert contract_mapping.state == SyncState.SYNCED
        assert Decimal(client.get("Contract", contract_id)["cost"]) == Decimal("2000.00")

        remote_link = client.get("Contract_Item", link_id)
        edge.delete()
        link_mapping = sync_external_item(
            connection,
            client,
            ExternalEntityType.CONTRACT_CI,
            "Contract_Item",
            remote_link,
        )
        assert link_mapping.local_id is None
        assert link_mapping.baseline_external["active"] is False
        with pytest.raises(GLPIError):
            client.get("Contract_Item", link_id)

        client.update("Computer", computer_id, {"is_deleted": True})
        deleted_computer = next(
            item
            for item in client.list("Computer", start=0, limit=200)
            if str(item["id"]) == computer_id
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
