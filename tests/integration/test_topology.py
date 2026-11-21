from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import Role
from governance.models import (
    ConfigurationItem,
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
        name="Citizen services",
        service_type=ServiceType.BUSINESS,
        description="Final service",
        unit=unit,
    )
    technical = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
    )
    component = ConfigurationItem.objects.create(
        name="LDAP server",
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
        name="Technical A", service_type=ServiceType.TECHNICAL, description="A", unit=unit
    )
    second = Service.objects.create(
        name="Technical B", service_type=ServiceType.TECHNICAL, description="B", unit=unit
    )
    TopologyEdge.objects.create(
        source=first.topology_node,
        target=second.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    with pytest.raises(ValidationError, match="cycle"):
        TopologyEdge.objects.create(
            source=second.topology_node,
            target=first.topology_node,
            relation=RelationKind.DEPENDS_ON,
        )


@pytest.mark.django_db
def test_topology_inventory_separates_active_nodes_and_visible_relations(
    client, user_factory, unit, other_unit
):
    viewer = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    source = Service.objects.create(
        name="Source service",
        service_type=ServiceType.TECHNICAL,
        description="Source",
        unit=unit,
    )
    target = ConfigurationItem.objects.create(
        name="Target service",
        description="Target",
        unit=unit,
    )
    hidden = Service.objects.create(
        name="Out-of-scope service",
        service_type=ServiceType.TECHNICAL,
        description="Hidden",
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
        {"type": "unknown"},
    )
    assert invalid.context["inventory_type"] == "nodes"
    assert invalid.context["filter_total"] == 1


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_change_impact_leaves_out_a_closed_contract_but_keeps_its_supplier(unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from governance.models import Application, ChangeAssessment, Contract, ReferenceValueKind, Supplier
    from governance.services.contracts import close_contract
    from governance.services.oversight import assess_change
    from tests.support.governance_oversight import join_change_board, reference

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    join_change_board(unit, owner, decider)
    supplier = Supplier.objects.create(legal_name="Support Supplier", escalation_contact="call 123")
    closed = Contract.objects.create(number="T-1", year=2026, object="Support", supplier=supplier, unit=unit)
    live = Contract.objects.create(number="T-2", year=2026, object="Support", supplier=supplier, unit=unit)
    business = Service.objects.create(
        name="Citizen portal", service_type=ServiceType.BUSINESS, description="d", unit=unit
    )
    app = Application.objects.create(name="Portal app", description="d", unit=unit)
    TopologyEdge.objects.create(
        source=business.topology_node, target=app.topology_node, relation=RelationKind.DEPENDS_ON
    )
    for contract in (closed, live):
        TopologyEdge.objects.create(
            source=business.topology_node, target=contract.topology_node, relation=RelationKind.SUPPORTED_BY
        )
        TopologyEdge.objects.create(
            source=contract.topology_node, target=supplier.topology_node, relation=RelationKind.PROVIDED_BY
        )
    close_contract(actor=manager, contract=closed, reason="done", objectives="o", lessons_learned="l")
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        title="Patch the portal",
        description="d",
        unit=unit,
        change_type=reference(ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
        owner=owner,
        requester=owner,
        planned_start=start,
        planned_end=start + timedelta(hours=2),
        likelihood=2,
    )
    change.target_nodes.add(app.topology_node)
    change = assess_change(change, owner, decider)
    assert [row["id"] for row in change.impact_snapshot["contracts"]] == [str(live.pk)]
    assert [row["label"] for row in change.impact_snapshot["suppliers"]] == ["Support Supplier"]


@pytest.mark.django_db
def test_a_blocked_supplier_keeps_its_topology_node_active():
    from datetime import timedelta

    from django.utils import timezone

    from governance.models import Supplier

    blocked = Supplier.objects.create(
        legal_name="Blocked supplier",
        status="BLOCKED",
        sanction="BARRED",
        sanction_reason="Reason",
        sanction_reference="PROC-1",
        blocked_until=timezone.localdate() + timedelta(days=30),
    )
    inactive = Supplier.objects.create(legal_name="Inactive supplier", status="INACTIVE")
    assert blocked.topology_node.active is True
    assert inactive.topology_node.active is False


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_deleting_connected_nodes_leaves_no_reachability_and_canonical_nodes_follow_their_record(
    client, unit, user_factory
):
    from governance.models import Contract, Supplier, TopologyNode

    supplier = Supplier.objects.create(legal_name="Topology supplier")
    contract = Contract.objects.create(
        number="T-9", year=2026, object="Support", supplier=supplier, unit=unit
    )
    business = Service.objects.create(
        name="Portal", service_type=ServiceType.BUSINESS, description="d", unit=unit
    )
    technical = Service.objects.create(
        name="Mail", service_type=ServiceType.TECHNICAL, description="d", unit=unit
    )
    external = TopologyNode.objects.create(
        kind="CI", label="Imported switch", unit=unit, external_source="cmdb", external_id="sw-1"
    )
    for source, target, relation in (
        (business.topology_node, contract.topology_node, RelationKind.SUPPORTED_BY),
        (contract.topology_node, supplier.topology_node, RelationKind.PROVIDED_BY),
        (technical.topology_node, supplier.topology_node, RelationKind.PROVIDED_BY),
        (technical.topology_node, external, RelationKind.DEPENDS_ON),
    ):
        TopologyEdge.objects.create(source=source, target=target, relation=relation)
    node = contract.topology_node
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=unit))
    url = "/api/v1/management/topology/inventory/{}/"
    patched = client.patch(
        url.format(node.pk), {"label": "Renamed by hand", "active": False}, content_type="application/json"
    )
    assert patched.status_code == 400, patched.content
    assert client.delete(url.format(node.pk)).status_code == 400
    node.refresh_from_db()
    assert (node.label, node.active) == ("Contract T-9/2026", True)

    assert client.delete(url.format(external.pk)).status_code == 204
    contract.delete()
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    assert client.delete(f"/api/v1/portfolio/suppliers/{supplier.pk}/").status_code == 204
    nodes = TopologyNode.objects.all()
    assert not TopologyReachability.objects.exclude(ancestor__in=nodes).exists()
    assert not TopologyReachability.objects.exclude(descendant__in=nodes).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.locale("en")
def test_deleting_a_connected_node_commits_without_dangling_reachability(client, unit, user_factory):
    from governance.models import TopologyNode

    technical = Service.objects.create(
        name="Mail", service_type=ServiceType.TECHNICAL, description="d", unit=unit
    )
    external = TopologyNode.objects.create(
        kind="CI", label="Imported switch", unit=unit, external_source="cmdb", external_id="sw-1"
    )
    TopologyEdge.objects.create(
        source=technical.topology_node, target=external, relation=RelationKind.DEPENDS_ON
    )
    client.force_login(user_factory(role=Role.SERVICE_ARCHITECT, unit=unit))

    response = client.delete(f"/api/v1/management/topology/inventory/{external.pk}/")

    assert response.status_code == 204
    nodes = TopologyNode.objects.all()
    assert not TopologyEdge.objects.filter(target_id=external.pk).exists()
    assert not TopologyReachability.objects.exclude(ancestor__in=nodes).exists()
    assert not TopologyReachability.objects.exclude(descendant__in=nodes).exists()


@pytest.mark.django_db
def test_topology_node_clean_enforces_unit_for_process_and_contract(unit, other_unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from governance.models import Contract, ITProcess, ReferenceValue, Supplier

    actor = user_factory(role=None)
    category = ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="PROC_TOP", defaults={"label": "Management"}
    )[0]
    process = ITProcess.objects.create(
        code="TP-1",
        name="Process",
        description="d",
        purpose="p",
        inputs="i",
        outputs="o",
        category=category,
        unit=unit,
        owner=actor,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    supplier = Supplier.objects.create(legal_name="Supplier")
    contract = Contract.objects.create(
        number="C-1", year=2026, object="Service", supplier=supplier, unit=unit
    )

    for linked_node in (process.topology_node, contract.topology_node):
        linked_node.unit = other_unit
        with pytest.raises(ValidationError) as exc:
            linked_node.full_clean()
        assert "unit" in exc.value.message_dict


@pytest.mark.django_db
def test_unit_scoped_user_cannot_clear_external_ci_unit_and_stranger_gets_403_on_graph(
    client, unit, user_factory
):
    from governance.models import TopologyNode

    external = TopologyNode.objects.create(
        kind="CI", label="External CI", unit=unit, external_source="cmdb", external_id="ci-clear-1"
    )
    scoped_user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(scoped_user)
    response = client.post(reverse("management:topology-node-scope", args=[external.pk]), {"unit": ""})
    assert response.status_code == 200
    assert "unit" in response.context["form"].errors
    external.refresh_from_db()
    assert external.unit_id == unit.pk

    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:topology-graph", args=[external.pk])).status_code == 403
