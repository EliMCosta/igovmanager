from __future__ import annotations

import pytest
from django.urls import reverse

from core.models import Role, RoleAssignment
from governance.models import Contract, RelationKind, Service, ServiceType, Supplier, TopologyEdge


@pytest.mark.django_db
def test_api_requires_authentication(client):
    response = client.get("/api/v1/servicos/")
    assert response.status_code in {401, 403}
    assert client.get("/api/v1/schema/").status_code in {401, 403}
    assert client.get("/api/v1/docs/").status_code in {401, 403}


@pytest.mark.django_db
def test_api_and_management_are_scoped_by_unit(client, unit, other_unit, user_factory):
    visible = Service.objects.create(
        name="Serviço TIC", service_type=ServiceType.BUSINESS, description="Visível", unit=unit
    )
    hidden = Service.objects.create(
        name="Serviço ADM", service_type=ServiceType.BUSINESS, description="Oculto", unit=other_unit
    )
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    api = client.get("/api/v1/servicos/")
    ids = {item["id"] for item in api.json()["results"]}
    assert str(visible.pk) in ids
    assert str(hidden.pk) not in ids
    assert client.get(reverse("management:service-detail", args=[hidden.pk])).status_code == 404


@pytest.mark.django_db
def test_read_only_role_cannot_create_service(client, unit, user_factory):
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    response = client.post(
        "/api/v1/servicos/",
        {
            "name": "Indevido",
            "service_type": ServiceType.BUSINESS,
            "description": "Não deve criar",
            "unit": str(unit.pk),
        },
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_architect_can_create_only_in_assigned_unit(client, unit, other_unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)
    allowed = client.post(
        "/api/v1/servicos/",
        {
            "name": "Permitido",
            "service_type": ServiceType.BUSINESS,
            "description": "Correto",
            "unit": str(unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    assert allowed.status_code == 201
    forbidden = client.post(
        "/api/v1/servicos/",
        {
            "name": "Fora do escopo",
            "service_type": ServiceType.BUSINESS,
            "description": "Errado",
            "unit": str(other_unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    assert forbidden.status_code == 403


@pytest.mark.django_db
def test_supplier_and_topology_reads_do_not_cross_unit_boundaries(client, unit, other_unit, user_factory):
    visible_supplier = Supplier.objects.create(legal_name="Fornecedor TIC", cnpj="11222333000181")
    hidden_supplier = Supplier.objects.create(legal_name="Fornecedor ADM", cnpj="19131243000197")
    Contract.objects.create(number="1", year=2026, object="TIC", supplier=visible_supplier, unit=unit)
    Contract.objects.create(number="2", year=2026, object="ADM", supplier=hidden_supplier, unit=other_unit)
    visible_service = Service.objects.create(
        name="Serviço visível",
        service_type=ServiceType.BUSINESS,
        description="Visível",
        unit=unit,
    )
    hidden_service = Service.objects.create(
        name="Dependência oculta",
        service_type=ServiceType.TECHNICAL,
        description="Oculta",
        unit=other_unit,
    )
    TopologyEdge.objects.create(
        source=visible_service.topology_node,
        target=hidden_service.topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="Detalhes restritos da dependência oculta.",
    )
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)

    suppliers = client.get("/api/v1/fornecedores/").json()["results"]
    assert {item["legal_name"] for item in suppliers} == {"Fornecedor TIC"}
    graph = client.get(f"/api/v1/topologia/nos/{visible_service.topology_node.pk}/graph/").json()
    graph_ids = {item["data"]["id"] for item in graph["nodes"]}
    assert str(visible_service.topology_node.pk) in graph_ids
    assert str(hidden_service.topology_node.pk) not in graph_ids
    topology = client.get(
        reverse("management:topology"),
        {"root": visible_service.topology_node.pk},
    )
    assert topology.status_code == 200
    topology_body = topology.content.decode()
    assert hidden_service.name not in topology_body
    assert "Detalhes restritos" not in topology_body
    assert client.get(f"/gestao/fornecedores/{hidden_supplier.pk}/").status_code == 404


@pytest.mark.django_db
def test_read_scope_does_not_expand_write_scope(client, unit, other_unit, user_factory):
    service = Service.objects.create(
        name="Somente leitura",
        service_type=ServiceType.BUSINESS,
        description="Pertence a outra unidade",
        unit=other_unit,
    )
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=architect, role=Role.VIEWER, unit=other_unit)
    client.force_login(architect)

    move_response = client.patch(
        f"/api/v1/servicos/{service.pk}/",
        {"unit": str(unit.pk)},
        content_type="application/json",
    )
    delete_response = client.delete(f"/api/v1/servicos/{service.pk}/")
    create_response = client.post(
        reverse("management:service-create"),
        {
            "name": "Criação indevida",
            "service_type": ServiceType.BUSINESS,
            "description": "Não deve ser criada",
            "unit": str(other_unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
    )

    service.refresh_from_db()
    assert move_response.status_code == 404
    assert delete_response.status_code == 404
    assert service.unit == other_unit
    assert create_response.status_code == 200
    assert not Service.objects.filter(name="Criação indevida").exists()
