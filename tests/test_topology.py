from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError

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
