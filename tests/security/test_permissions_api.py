from __future__ import annotations

import pytest
from django.urls import reverse

from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from governance.models import (
    Contract,
    ContractInstrument,
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentVisibility,
    InstrumentType,
    RelationKind,
    Service,
    ServiceType,
    Supplier,
    TopologyEdge,
)
from governance.services.attention import _DashboardAccess, _scoped_guiding_documents


@pytest.mark.django_db
def test_api_protected_deletion_returns_conflict_and_preserves_records(client, unit, user_factory):
    supplier = Supplier.objects.create(
        legal_name="Protected supplier", tax_id="11222333000181", tax_country="BR"
    )
    contract = Contract.objects.create(
        number="PROTECTED",
        year=2026,
        object="Reserved object",
        supplier=supplier,
        unit=unit,
    )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    response = client.delete(f"/api/v1/portfolio/suppliers/{supplier.pk}/")
    assert response.status_code == 409
    assert response.json()["error"]["status"] == 409
    assert "Reserved object" not in response.content.decode()
    assert Supplier.objects.filter(pk=supplier.pk).exists()
    assert Contract.objects.filter(pk=contract.pk).exists()

    unused = Supplier.objects.create(legal_name="Supplier without links")
    assert client.delete(f"/api/v1/portfolio/suppliers/{unused.pk}/").status_code == 204
    assert not Supplier.objects.filter(pk=unused.pk).exists()


@pytest.mark.django_db
def test_api_requires_authentication(client):
    response = client.get("/api/v1/portfolio/services/")
    assert response.status_code in {401, 403}
    assert client.get("/api/v1/schema/").status_code in {401, 403}
    assert client.get("/api/v1/docs/").status_code in {401, 403}


@pytest.mark.django_db
def test_api_docs_load_only_same_origin_scripts(client, user_factory):
    # The CSP allows script-src 'self' only: CDN assets or an inline initializer leave a blank page.
    import re

    client.force_login(user_factory())
    html = client.get("/api/v1/docs/").content.decode()
    assert "cdn." not in html and not re.search(r"<script>", html)
    sources = re.findall(r'<script src="([^"]+)"', html)
    assert len(sources) == 3 and all(src.startswith("/") for src in sources)
    response = client.get(sources[-1].replace("&amp;", "&"))
    assert response.status_code == 200 and "SwaggerUIBundle" in response.content.decode()


@pytest.mark.django_db
def test_api_and_management_are_scoped_by_unit(client, unit, other_unit, user_factory):
    visible = Service.objects.create(
        name="TIC service", service_type=ServiceType.BUSINESS, description="Visible", unit=unit
    )
    hidden = Service.objects.create(
        name="ADM service", service_type=ServiceType.BUSINESS, description="Hidden", unit=other_unit
    )
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    api = client.get("/api/v1/portfolio/services/")
    ids = {item["id"] for item in api.json()["results"]}
    assert str(visible.pk) in ids
    assert str(hidden.pk) not in ids
    assert client.get(reverse("management:service-detail", args=[hidden.pk])).status_code == 404


@pytest.mark.django_db
def test_read_only_role_cannot_create_service(client, unit, user_factory):
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    response = client.post(
        "/api/v1/portfolio/services/",
        {
            "name": "Indevido",
            "service_type": ServiceType.BUSINESS,
            "description": "Must not create",
            "unit": str(unit.pk),
        },
    )
    assert response.status_code == 403


@pytest.mark.django_db
def test_architect_can_create_only_in_assigned_unit(client, unit, other_unit, user_factory):
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(architect)
    allowed = client.post(
        "/api/v1/portfolio/services/",
        {
            "name": "Allowed",
            "service_type": ServiceType.BUSINESS,
            "description": "Correct",
            "unit": str(unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
        content_type="application/json",
    )
    assert allowed.status_code == 201
    forbidden = client.post(
        "/api/v1/portfolio/services/",
        {
            "name": "Out of scope",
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
def test_supplier_registry_is_common_but_contracts_and_topology_stay_in_scope(
    client, unit, other_unit, user_factory
):
    visible_supplier = Supplier.objects.create(
        legal_name="TIC supplier", tax_id="11222333000181", tax_country="BR"
    )
    hidden_supplier = Supplier.objects.create(
        legal_name="ADM supplier", tax_id="19131243000197", tax_country="BR"
    )
    Contract.objects.create(number="1", year=2026, object="TIC", supplier=visible_supplier, unit=unit)
    Contract.objects.create(number="2", year=2026, object="ADM", supplier=hidden_supplier, unit=other_unit)
    visible_service = Service.objects.create(
        name="Visible service",
        service_type=ServiceType.BUSINESS,
        description="Visible",
        unit=unit,
    )
    hidden_service = Service.objects.create(
        name="Hidden dependency",
        service_type=ServiceType.TECHNICAL,
        description="Hidden",
        unit=other_unit,
    )
    TopologyEdge.objects.create(
        source=visible_service.topology_node,
        target=hidden_service.topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="Restricted details of the hidden dependency.",
    )
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)

    suppliers = client.get("/api/v1/portfolio/suppliers/").json()["results"]
    assert {item["legal_name"] for item in suppliers} == {"TIC supplier", "ADM supplier"}
    graph = client.get(
        f"/api/v1/management/topology/inventory/{visible_service.topology_node.pk}/graph/"
    ).json()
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
    assert "Restricted details" not in topology_body
    supplier_page = client.get(f"/manage/portfolio/suppliers/{hidden_supplier.pk}/")
    assert supplier_page.status_code == 200
    assert not supplier_page.context["contracts"].exists()


@pytest.mark.django_db
def test_read_scope_does_not_expand_write_scope(client, unit, other_unit, user_factory):
    service = Service.objects.create(
        name="Read only",
        service_type=ServiceType.BUSINESS,
        description="Belongs to another unit",
        unit=other_unit,
    )
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=architect, role=Role.VIEWER, unit=other_unit)
    client.force_login(architect)

    move_response = client.patch(
        f"/api/v1/portfolio/services/{service.pk}/",
        {"unit": str(unit.pk)},
        content_type="application/json",
    )
    delete_response = client.delete(f"/api/v1/portfolio/services/{service.pk}/")
    create_response = client.post(
        reverse("management:service-create"),
        {
            "name": "Improper creation",
            "service_type": ServiceType.BUSINESS,
            "description": "Must not be created",
            "unit": str(other_unit.pk),
            "criticality": "MEDIUM",
            "lifecycle": "ACTIVE",
        },
    )

    service.refresh_from_db()
    assert move_response.status_code == 404
    assert delete_response.status_code == 405  # catalogue items retire instead of being deleted
    assert service.unit == other_unit
    assert create_response.status_code == 200
    assert not Service.objects.filter(name="Improper creation").exists()


@pytest.mark.django_db
def test_contract_record_and_inspection_capabilities_remain_separate(client, unit, user_factory):
    manager_role = AccessRole.objects.create(
        code="CONTRACT_RECORD_EDITOR",
        name="Contract editor",
    )
    manager_role.capabilities.add(
        Capability.objects.get(pk="contracts.records.read"),
        Capability.objects.get(pk="contracts.records.update"),
    )
    inspector_role = AccessRole.objects.create(
        code="CONTRACT_INSPECTION_EDITOR",
        name="Contract inspector",
    )
    inspector_role.capabilities.add(
        Capability.objects.get(pk="contracts.inspection.read"),
        Capability.objects.get(pk="contracts.inspection.update"),
    )
    manager = user_factory(role=None)
    inspector = user_factory(role=None)
    RoleAssignment.objects.create(user=manager, role=manager_role, unit=unit)
    RoleAssignment.objects.create(user=inspector, role=inspector_role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Segregated supplier")
    contract = Contract.objects.create(
        number="71",
        year=2026,
        object="Contract with segregated permissions",
        supplier=supplier,
        unit=unit,
    )
    instrument = ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
    )

    client.force_login(inspector)
    denied_contract_update = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/",
        {"notes": "Improper change by the inspector."},
        content_type="application/json",
    )

    client.force_login(manager)
    allowed_contract_update = client.patch(
        f"/api/v1/portfolio/contracts/{contract.pk}/",
        {"notes": "Change authorized by the manager."},
        content_type="application/json",
    )
    instrument_url = f"/api/v1/portfolio/contracts/instruments/{instrument.pk}/"
    denied_instrument_update = client.patch(
        instrument_url, {"notes": "Improper change."}, content_type="application/json"
    )

    client.force_login(inspector)
    allowed_instrument_update = client.patch(
        instrument_url, {"notes": "Recorded by the inspector."}, content_type="application/json"
    )

    assert denied_contract_update.status_code == 403
    assert allowed_contract_update.status_code == 200
    assert denied_instrument_update.status_code == 403
    assert allowed_instrument_update.status_code == 200


def _unit_draft_governance(owner, unit):
    instrument = GuidingDocument.objects.create(
        code="POL-DRAFT-UNIT",
        kind="POLICY",
        unit=unit,
        owner=owner,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    body = GovernanceBody.objects.create(
        code="CGTIC-DRAFT",
        name="Unit-restricted committee",
        unit=unit,
        mandate="Deliberates only within the unit scope.",
    )
    return instrument, body


def _assert_cannot_read_unit_drafts(client, user, instrument, body):
    client.force_login(user)
    # Without governance read the pages answer 403 instead of an empty list.
    assert client.get(reverse("management:guiding-document-list")).status_code == 403
    assert client.get("/api/v1/governance/guiding-documents/").status_code == 403
    assert client.get(reverse("management:organization")).status_code == 403
    assert client.get("/api/v1/governance/organization/bodies/").status_code == 403
    dashboard_codes = set(
        _scoped_guiding_documents(user, None, _DashboardAccess(user)).values_list("code", flat=True)
    )
    assert "POL-DRAFT-UNIT" not in dashboard_codes


@pytest.mark.django_db
def test_contract_inspector_cannot_read_unit_draft_normatives(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    instrument, body = _unit_draft_governance(owner, unit)

    client.force_login(viewer)
    listed = client.get(reverse("management:guiding-document-list"))
    assert "POL-DRAFT-UNIT" in listed.content.decode()
    api_ids = {item["id"] for item in client.get("/api/v1/governance/guiding-documents/").json()["results"]}
    assert str(instrument.pk) in api_ids

    _assert_cannot_read_unit_drafts(client, inspector, instrument, body)


@pytest.mark.django_db
def test_empty_custom_role_cannot_read_unit_draft_normatives(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    empty_role = AccessRole.objects.create(
        code="EMPTY_CUSTOM",
        name="Role without capabilities",
        description="Assignment without governance read permissions.",
    )
    holder = user_factory(role=None)
    RoleAssignment.objects.create(user=holder, role=empty_role, unit=None)
    instrument, body = _unit_draft_governance(owner, unit)

    _assert_cannot_read_unit_drafts(client, holder, instrument, body)


@pytest.mark.django_db
def test_roles_and_capabilities_have_explicit_scoped_checks(unit, other_unit, user_factory):
    from core.permissions import has_any_capability, has_capability, has_role

    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    assert has_role(architect, Role.SERVICE_ARCHITECT, unit_id=str(unit.pk))
    assert not has_role(architect, CapabilityCode.SERVICES_MANAGE, unit_id=str(unit.pk))
    assert has_capability(architect, CapabilityCode.SERVICES_MANAGE, unit_id=str(unit.pk))
    assert has_any_capability(
        architect,
        "contracts.records.read",
        "portfolio.services.read",
        unit_id=str(unit.pk),
    )
    assert not has_any_capability(architect, Role.SERVICE_ARCHITECT, unit_id=str(unit.pk))
    assert not has_any_capability(architect, "portfolio.services.read", unit_id=str(other_unit.pk))
    assert not has_any_capability(architect, "portfolio.services.read", unit_id="")


@pytest.mark.django_db
def test_unknown_api_path_answers_with_the_json_error_envelope(client, user_factory):
    client.force_login(user_factory())
    response = client.get("/api/v1/no-such-collection/")
    assert response.status_code == 404
    assert response["Content-Type"] == "application/json"
    assert response.json()["error"]["status"] == 404
    assert client.get("/manage/no-such-page/").headers["Content-Type"].startswith("text/html")


@pytest.mark.django_db
@pytest.mark.locale("pt-br")
def test_a_missing_record_answers_in_the_readers_language(client, user_factory):
    import uuid

    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    response = client.get(f"/api/v1/portfolio/suppliers/{uuid.uuid4()}/")
    assert response.status_code == 404
    assert response.json()["error"]["detail"] == {"detail": "Não encontrado."}
