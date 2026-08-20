from __future__ import annotations

from unittest.mock import Mock

import pytest

from governance.models import Contract, RelationKind, Supplier, TopologyEdge, TopologyNode
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncState,
)
from integrations.sync import reconcile_mapping, sync_external_item


@pytest.fixture
def glpi_connection():
    return GLPIConnection.objects.create(
        name="GLPI teste",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )


@pytest.mark.django_db
def test_ci_item_types_with_same_external_id_do_not_collide(glpi_connection):
    client = Mock()
    computer = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "Computer",
        {"id": 1, "name": "Servidor"},
    )
    network = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "NetworkEquipment",
        {"id": 1, "name": "Switch"},
    )
    assert computer.local_id != network.local_id
    assert TopologyNode.objects.filter(external_source=f"GLPI:{glpi_connection.pk}").count() == 2


@pytest.mark.django_db
def test_glpi_supplier_contract_and_ci_association_are_applied(glpi_connection):
    client = Mock()
    supplier_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor Integrado", "registration_number": "11222333000181"},
    )
    ci_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "Computer",
        {"id": 3, "name": "Servidor de aplicação"},
    )
    contract_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CONTRACT,
        "Contract",
        {
            "id": 9,
            "num": "42/2026",
            "name": "Sustentação integrada",
            "begin_date": "2026-01-01",
            "duration": 12,
            "cost": "1500.00",
            "suppliers_id": 7,
            "entities_id": 2,
        },
    )
    association = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CONTRACT_CI,
        "Contract_Item",
        {"id": 55, "contracts_id": 9, "items_id": 3, "itemtype": "Computer"},
    )

    supplier = Supplier.objects.get(pk=supplier_mapping.local_id)
    contract = Contract.objects.get(pk=contract_mapping.local_id)
    edge = TopologyEdge.objects.get(pk=association.local_id)
    assert contract.supplier == supplier
    assert contract.current_value == 1500
    assert contract.current_end_date.isoformat() == "2027-01-01"
    assert edge.source_id == ci_mapping.local_id
    assert edge.target.contract_id == contract.pk
    assert edge.relation == RelationKind.SUPPORTED_BY


@pytest.mark.django_db
def test_shared_changes_on_both_sides_create_conflict_and_require_reconciliation(glpi_connection):
    client = Mock()
    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Nome inicial", "registration_number": "11222333000181"},
    )
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "Nome alterado localmente"
    supplier.save()

    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Nome alterado no GLPI", "registration_number": "11222333000181"},
    )
    assert mapping.state == SyncState.CONFLICT
    supplier.refresh_from_db()
    assert supplier.legal_name == "Nome alterado localmente"

    reconcile_mapping(mapping, "external", client)
    supplier.refresh_from_db()
    mapping.refresh_from_db()
    assert supplier.legal_name == "Nome alterado no GLPI"
    assert mapping.state == SyncState.SYNCED
    assert mapping.conflict == {}


@pytest.mark.django_db
def test_mapping_key_includes_external_item_type(glpi_connection):
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CI,
        external_type="Computer",
        external_id="1",
    )
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CI,
        external_type="NetworkEquipment",
        external_id="1",
    )
    assert ExternalMapping.objects.count() == 2
