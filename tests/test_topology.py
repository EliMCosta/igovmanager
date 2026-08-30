from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import Role
from governance.models import (
    RelationKind,
    Service,
    ServiceType,
    TopologyEdge,
    TopologyReachability,
)
from governance.services.topology import impacted_business_services


@pytest.mark.django_db
def test_transitive_closure_and_blast_radius(unit):
    business = Service.objects.create(
        name="Atendimento ao cidadão",
        service_type=ServiceType.BUSINESS,
        description="Serviço final",
        unit=unit,
    )
    technical = Service.objects.create(
        name="Autenticação",
        service_type=ServiceType.TECHNICAL,
        description="Serviço técnico",
        unit=unit,
    )
    component = Service.objects.create(
        name="Servidor LDAP",
        service_type=ServiceType.COMPONENT,
        description="CI",
        unit=unit,
    )
    TopologyEdge.objects.create(
        source=business.topology_node,
        target=technical.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=technical.topology_node,
        target=component.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    closure = TopologyReachability.objects.get(
        ancestor=business.topology_node,
        descendant=component.topology_node,
    )
    assert closure.depth == 2
    assert list(impacted_business_services(component.topology_node)) == [business.topology_node]


@pytest.mark.django_db
def test_cycles_and_invalid_kind_combinations_are_rejected(unit):
    first = Service.objects.create(
        name="Técnico A", service_type=ServiceType.TECHNICAL, description="A", unit=unit
    )
    second = Service.objects.create(
        name="Técnico B", service_type=ServiceType.TECHNICAL, description="B", unit=unit
    )
    TopologyEdge.objects.create(
        source=first.topology_node,
        target=second.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    with pytest.raises(ValidationError, match="ciclo"):
        TopologyEdge.objects.create(
            source=second.topology_node,
            target=first.topology_node,
            relation=RelationKind.DEPENDS_ON,
        )


@pytest.mark.django_db
def test_topology_inventory_separates_active_nodes_and_visible_relations(
    client, user_factory, unit, other_unit
):
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    source = Service.objects.create(
        name="Serviço de origem",
        service_type=ServiceType.TECHNICAL,
        description="Origem",
        unit=unit,
    )
    target = Service.objects.create(
        name="Serviço de destino",
        service_type=ServiceType.COMPONENT,
        description="Destino",
        unit=unit,
    )
    hidden = Service.objects.create(
        name="Serviço fora do escopo",
        service_type=ServiceType.TECHNICAL,
        description="Oculto",
        unit=other_unit,
    )
    TopologyEdge.objects.create(
        source=source.topology_node,
        target=target.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    target.topology_node.active = False
    target.topology_node.save(update_fields=["active", "updated_at"])
    assert hidden.topology_node.active is True

    client.force_login(viewer)
    nodes = client.get(reverse("management:topology-inventory-list"), {"type": "nodes"})
    assert nodes.status_code == 200
    assert nodes.context["filter_total"] == 1
    assert list(nodes.context["page"].object_list) == [source.topology_node]

    relations = client.get(
        reverse("management:topology-inventory-list"),
        {"type": "relations"},
    )
    assert relations.status_code == 200
    assert relations.context["filter_total"] == 1
    relation = relations.context["page"].object_list[0]
    assert relation.source_id == source.topology_node.pk
    assert relation.target_id == target.topology_node.pk

    invalid = client.get(
        reverse("management:topology-inventory-list"),
        {"type": "desconhecido"},
    )
    assert invalid.context["inventory_type"] == "nodes"
    assert invalid.context["filter_total"] == 1
