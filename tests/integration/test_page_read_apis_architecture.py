"""Read APIs of the architecture graph and matrices and the topology matrix: MCP reads what the page shows."""

import json

import pytest
from django.urls import reverse

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance import models as m
from governance.models import ConfigurationItem, RelationKind, Service, TopologyEdge
from governance.services import architecture as arch
from tests.support.access_tokens import mcp_key, rpc
from tests.support.architecture import architect as _fixture_architect
from tests.support.architecture import element

architect = _fixture_architect

pytestmark = pytest.mark.django_db


def get(client, user, path, **query):
    _key, raw = mcp_key(user)
    arguments = {"path": path, "query": query} if query else {"path": path}
    result = rpc(client, raw, "tools/call", {"name": "get", "arguments": arguments}).json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    return status, json.loads(body)


def grant(user, code, unit=None):
    role = AccessRole.objects.create(code=f"PAGE-API-{user.pk}", name="Page API")
    role.capabilities.set([Capability.objects.get(code=code)])
    RoleAssignment.objects.create(user=user, role=role, unit=unit)


@pytest.fixture
def repository(architect, unit, other_unit, user_factory):
    """A public service realized by a process, a child of a restricted parent and an out-of-unit element."""
    assignment = RoleAssignment.objects.create(
        user=architect, role_id=Role.SERVICE_ARCHITECT, unit=other_unit
    )
    parent = arch.verify(
        architect, element(architect, other_unit, "PRIVATE-PARENT", visibility="RESTRICTED"), "Parent"
    )
    process = arch.verify(architect, element(architect, unit, "P1", parent=parent), "Process owner")
    assignment.delete()
    charter = "https://example.org/services/certificate"
    public = arch.verify(
        architect,
        element(architect, unit, "S1", kind="PUBLIC_SERVICE", authoritative_source=charter),
        "Service charter",
    )
    relation = arch.save_record(
        architect,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": architect,
            "title": "Certificate issuance",
            "kind": "REALIZED_BY",
            "rationale": "Charter steps",
            "source": public,
            "target": process,
        },
    )
    arch.verify(architect, relation, "Confirmed")
    outsider = user_factory(role=None)
    RoleAssignment.objects.create(user=outsider, role_id=Role.SERVICE_ARCHITECT, unit=other_unit)
    arch.verify(outsider, element(outsider, other_unit, "OUTSIDE"), "Elsewhere")
    return {"parent": parent, "public": public, "process": process, "relation": relation}


def test_architecture_graph_answers_the_page_json(client, architect, repository, user_factory):
    client.force_login(architect)
    page = client.get(reverse("management:architecture-graph")).json()
    status, data = get(client, architect, "governance/architecture/graph")
    assert status == "HTTP 200" and data == page
    assert {node["data"]["label"] for node in data["nodes"]} == {"S1", "P1"}
    assert {node["data"]["layer"] for node in data["nodes"]} == {"BUSINESS"}
    assert [edge["data"]["id"] for edge in data["edges"]] == [str(repository["relation"].pk)]

    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:architecture-graph")).status_code == 403
    assert get(client, stranger, "governance/architecture/graph")[0] == "HTTP 403"


def test_architecture_matrices_answer_the_page_tables(client, architect, repository, user_factory):
    client.force_login(architect)
    page = client.get(reverse("management:architecture-matrices")).context
    status, data = get(client, architect, "governance/architecture/matrices")
    assert status == "HTTP 200"
    assert data["pending"] == page["repository"]["pending"]
    assert [row["id"] for row in data["elements"]] == [str(row.pk) for row in page["elements"]]
    assert [row["id"] for row in data["relations"]] == [str(row.pk) for row in page["relations"]]
    assert data["public_services"] == [
        {
            "capability": {
                "id": str(repository["public"].pk),
                "title": "S1",
                "kind": "PUBLIC_SERVICE",
                "authoritative_source": "https://example.org/services/certificate",
            },
            "process": {"id": str(repository["process"].pk), "title": "P1", "kind": "PROCESS"},
            "resources": [],
        }
    ]
    assert data["coverage"] == data["duplicates"] == data["data_flows"] == []
    assert data["integrations"] == data["governance_traceability"] == data["roadmap"] == []
    assert data["health"]["total_active"] == 2
    assert [row["title"] for row in data["unmapped_processes"]] == ["P1"]
    # Out-of-scope records stay out: the restricted parent is only "restricted", the other unit absent.
    process = next(row for row in data["elements"] if row["title"] == "P1")
    assert process["parent"] is None and process["parent_restricted"]
    assert "PRIVATE-PARENT" not in json.dumps(data) and "OUTSIDE" not in json.dumps(data)

    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:architecture-matrices")).status_code == 403
    assert get(client, stranger, "governance/architecture/matrices")[0] == "HTTP 403"


def dependency(unit, label):
    consumer = Service.objects.create(
        name=f"SERVICE_{label}", description=label, service_type="BUSINESS", unit=unit
    )
    item = ConfigurationItem.objects.create(name=f"CI_{label}", description=label, unit=unit)
    TopologyEdge.objects.create(
        source=consumer.topology_node, target=item.topology_node, relation=RelationKind.DEPENDS_ON
    )


def test_topology_matrix_answers_the_page_rows_in_the_readers_scope(client, unit, other_unit, user_factory):
    dependency(unit, "LOCAL")
    dependency(other_unit, "OUTSIDE")
    reader = user_factory(role=None)
    grant(reader, "portfolio.topology.read", unit)
    client.force_login(reader)
    page = client.get(reverse("management:topology-matrix"), {"kind": "CI"}).context["matrix"]
    status, data = get(client, reader, "management/topology/matrix", kind="CI")
    assert status == "HTTP 200"
    assert [row["label"] for row in data["dependencies"]] == [node.label for node in page["dependencies"]]
    assert [(row["label"], row["cells"]) for row in data["services"]] == [
        (row["node"].label, row["cells"]) for row in page["services"]
    ]
    assert [row["label"] for row in data["services"]] == ["SERVICE_LOCAL"]
    assert data["dependencies"][0]["kind_label"] == "Configuration item"
    assert data["services"][0]["cells"] == [True] and not data["truncated"]
    assert get(client, reader, "management/topology/matrix", dependency="nothing")[1]["dependencies"] == []

    # A global reader narrows to a unit with the page's analysis scope.
    manager = user_factory(role=None)
    grant(manager, "portfolio.topology.read")
    _status, everything = get(client, manager, "management/topology/matrix")
    assert {row["label"] for row in everything["services"]} == {"SERVICE_LOCAL", "SERVICE_OUTSIDE"}
    _status, scoped = get(
        client, manager, "management/topology/matrix", scope_unit=str(other_unit.pk), scope_mode="own"
    )
    assert [row["label"] for row in scoped["services"]] == ["SERVICE_OUTSIDE"]

    # Without topology read anywhere the page, the inventory and the API refuse, as the topology page does.
    stranger = user_factory(role=None)
    client.force_login(stranger)
    assert client.get(reverse("management:topology-matrix")).status_code == 403
    assert client.get(reverse("management:topology-inventory-list")).status_code == 403
    assert get(client, stranger, "management/topology/matrix")[0] == "HTTP 403"
