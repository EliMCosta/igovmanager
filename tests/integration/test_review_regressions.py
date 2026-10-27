"""Regressions for the September 27 application review."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import ConfigurationItem, RelationKind, Service, TopologyEdge
from governance.release_models import Release
from governance.services.releases import create_version

pytestmark = pytest.mark.django_db


@pytest.fixture
def actor(user_factory):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="REVIEW_ALL", name="Review global business actor")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)
    return user


def release(actor, unit, code):
    return Release.objects.create(
        unit=unit,
        owner=actor,
        code=code,
        title=code,
        justification="Review",
        acceptance_criteria="Review",
        communication="Review",
        deployment_plan="Review",
        rollback_plan="Review",
    )


def service(unit, label):
    return Service.objects.create(
        name=label,
        description=label,
        service_type="BUSINESS",
        unit=unit,
    )


def test_release_catalog_route_respects_selected_unit(client, actor, unit, other_unit):
    local = release(actor, unit, "LOCAL_RELEASE")
    release(actor, other_unit, "OUTSIDE_RELEASE")
    client.force_login(actor)
    params = {"scope_unit": str(unit.pk), "scope_mode": "own"}
    main = client.get(reverse("management:release-list"), params)
    tab = client.get(reverse("management:release-workspace", args=["releases"]), params)
    assert main.status_code == tab.status_code == 200
    assert {obj.pk for obj in main.context["page"]} == {local.pk}
    assert {obj.pk for obj in tab.context["page"]} == {local.pk}
    assert main.wsgi_request.analysis_policy == "collection"
    assert tab.wsgi_request.analysis_policy == "collection"


def test_topology_export_matches_selected_unit(client, actor, unit, other_unit):
    for current, label in [(unit, "LOCAL"), (other_unit, "OUTSIDE")]:
        consumer = service(current, f"SERVICE_{label}")
        dependency = ConfigurationItem.objects.create(name=f"CI_{label}", description="Review", unit=current)
        TopologyEdge.objects.create(
            source=consumer.topology_node,
            target=dependency.topology_node,
            relation=RelationKind.DEPENDS_ON,
        )
    client.force_login(actor)
    params = {"scope_unit": str(unit.pk), "scope_mode": "own"}
    page = client.get(reverse("management:topology-matrix"), params)
    assert page.status_code == 200
    assert "SERVICE_OUTSIDE" not in page.content.decode()
    export = client.get(reverse("management:topology-matrix-export"), params)
    assert export.status_code == 200
    contents = b"".join(export.streaming_content).decode("utf-8-sig")
    assert "SERVICE_LOCAL" in contents and "SERVICE_OUTSIDE" not in contents


def test_release_collection_authorizes_linked_items_independently_of_analysis_filter(
    client, actor, unit, other_unit
):
    linked = create_version(actor=actor, target=service(other_unit, "SHARED_SERVICE"), label="1.0.0")
    local = release(actor, unit, "LOCAL_WITH_SHARED_ITEM")
    client.force_login(actor)
    created = client.post(
        "/api/v1/management/releases/items/",
        {"release": str(local.pk), "version": str(linked.pk)},
        content_type="application/json",
    )
    assert created.status_code == 201, created.content.decode()
    plain = client.get("/api/v1/management/releases/")
    scoped = client.get("/api/v1/management/releases/", {"scope_unit": str(unit.pk), "scope_mode": "own"})
    detail = client.get(f"/api/v1/management/releases/{local.pk}/", {"scope_unit": str(unit.pk)})
    assert plain.status_code == scoped.status_code == detail.status_code == 200
    assert str(local.pk) in {row["id"] for row in plain.json()["results"]}
    assert str(local.pk) in {row["id"] for row in scoped.json()["results"]}
    items = client.get("/api/v1/management/releases/items/", {"scope_unit": str(unit.pk)})
    assert items.status_code == 200
    assert items.json()["results"][0]["version"] == str(linked.pk)
    grant = actor.role_assignments.get()
    grant.unit = unit
    grant.save()
    assert client.get("/api/v1/management/releases/", {"scope_unit": str(unit.pk)}).json()["count"] == 0


def test_malformed_topology_root_returns_not_found(client, actor, unit):
    service(unit, "LOCAL_SERVICE")
    client.force_login(actor)
    client.raise_request_exception = False
    response = client.get(reverse("management:topology"), {"scope_unit": "all", "root": "not-a-uuid"})
    assert response.status_code == 404


@pytest.mark.parametrize("format", ["CSV", "XLSX", "PDF"])
def test_generated_contract_export_denied_after_unit_access_revoked(
    client, user_factory, unit, other_unit, format
):
    from core.models import Role
    from core.unit_scope import parse_scope
    from governance.models import Contract, Supplier
    from governance.services.exports import generate_export, request_export

    requester = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    revoked = RoleAssignment.objects.create(user=requester, role=Role.CONTRACT_MANAGER, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Review supplier")
    for current, label in [(unit, "LOCAL_CONTRACT"), (other_unit, "REVOKED_SECRET_CONTRACT")]:
        Contract.objects.create(number=label, year=2026, object=label, unit=current, supplier=supplier)
    scope, _ = parse_scope(requester, {"scope_unit": "all"})
    export, _ = request_export(actor=requester, format=format, scope=scope)
    generate_export(export)
    client.force_login(requester)
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 200
    revoked.delete()
    client.force_login(requester)
    listing = client.get("/api/v1/portfolio/contracts/")
    assert listing.status_code == 200
    assert "REVOKED_SECRET_CONTRACT" not in listing.content.decode()
    response = client.get(reverse("management:export-download", args=[export.pk]))
    assert response.status_code == 403
    assert "REVOKED_SECRET_CONTRACT" not in response.content.decode()


@pytest.fixture
def approved_agreement(actor, user_factory, unit):
    from governance.models import PerformanceIndicator, ReferenceValue
    from governance.service_management_models import ServiceAgreement
    from governance.services.service_management import approve_record

    target = service(unit, "Monitored service")
    indicator = PerformanceIndicator.objects.create(
        code="REVIEW_AVAILABILITY",
        name="Availability",
        description="Review",
        unit=unit,
        owner=actor,
        service=target,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get_or_create(
            kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"}
        )[0],
        direction="AT_LEAST",
        target_value=Decimal("99.50"),
        warning_value=Decimal("99.00"),
        periodicity="MONTHLY",
        calculation_method="Monitoring",
    )
    record = ServiceAgreement.objects.create(
        title="Review agreement",
        unit=unit,
        owner=actor,
        service=target,
        indicator=indicator,
        audience="Public",
        valid_from=timezone.localdate() - timedelta(days=30),
        valid_until=timezone.localdate() + timedelta(days=30),
        calendar="24x7",
        availability_target=Decimal("99.50"),
        response_minutes=30,
        resolution_minutes=120,
    )
    reviewer = user_factory(role=actor.role_assignments.get().role)
    return approve_record(actor=reviewer, record=record)


def observe(actor, agreement, start, end, event, *, availability="100"):
    from governance.services.service_management import ingest_observation

    return ingest_observation(
        actor=actor,
        values={
            "title": "Review observation",
            "unit": agreement.unit,
            "owner": actor,
            "agreement": agreement,
            "source": "review-monitor",
            "external_id": event,
            "period_start": start,
            "period_end": end,
            "method": "Probe",
            "evidence": "Synthetic evidence",
            "quality": "COMPLETE",
            "availability": Decimal(availability),
            "response_minutes": 1,
            "resolution_minutes": 1,
        },
    )


def test_coverage_rounding_preserves_incomplete_quality(actor, approved_agreement):
    from governance.services.service_outcomes import agreement_coverage

    start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    observe(actor, approved_agreement, start, end - timedelta(seconds=1), "rounding")
    row = agreement_coverage(actor, start, end)[0]
    assert row["coverage_percent"] == 100
    assert row["quality"] == "INCOMPLETE"


def test_disjoint_observations_share_weighted_draft_without_losing_sources(actor, approved_agreement):
    from governance.models import IndicatorMeasurement
    from governance.service_management_models import ServiceObservation

    start = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    first = observe(
        actor, approved_agreement, start, start + timedelta(hours=1), "hour-12", availability="98"
    )
    second = observe(
        actor,
        approved_agreement,
        start + timedelta(hours=1),
        start + timedelta(hours=3),
        "hours-13-15",
        availability="100",
    )
    third = observe(
        actor,
        approved_agreement,
        start + timedelta(hours=3),
        start + timedelta(hours=4),
        "hour-15",
        availability="99",
    )
    assert ServiceObservation.objects.count() == 3
    assert IndicatorMeasurement.objects.count() == 1
    assert first.measurement_id == second.measurement_id == third.measurement_id
    first.measurement.refresh_from_db()
    assert first.measurement.actual_value == Decimal("99.25")
    assert first.measurement.state == "DRAFT"
    assert all(event in first.measurement.notes for event in ["hour-12", "hours-13-15", "hour-15"])
    assert first.measurement.service_observations.count() == 3
    assert (
        observe(actor, approved_agreement, start, start + timedelta(hours=1), "hour-12", availability="98").pk
        == first.pk
    )
    assert ServiceObservation.objects.count() == 3


@pytest.mark.locale("en")
@pytest.mark.parametrize("conflict", ["overlap", "manual", "review", "approved"])
def test_conflicting_observations_are_preserved_without_overwriting_measurements(
    client, actor, approved_agreement, conflict
):
    from governance.models import IndicatorMeasurement
    from governance.service_management_models import ServiceObservation

    start = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    first = observe(actor, approved_agreement, start, start + timedelta(hours=1), "first", availability="98")
    measurement = first.measurement
    if conflict in {"review", "approved"}:
        from tests.support.planning_helpers import plan_execution

        plan_execution(indicator=measurement.indicator)
    if conflict == "manual":
        measurement.actual_value = Decimal("99")
    elif conflict == "review":
        measurement.state = "REVIEW"
    elif conflict == "approved":
        measurement.state = "APPROVED"
        measurement.approved_by = approved_agreement.approved_by
    measurement.save()
    before = IndicatorMeasurement.objects.values().get(pk=measurement.pk)
    second_start = start if conflict == "overlap" else start + timedelta(hours=1)
    second = observe(actor, approved_agreement, second_start, start + timedelta(hours=2), "second")
    assert ServiceObservation.objects.count() == 2
    assert second.measurement_pending
    assert IndicatorMeasurement.objects.values().get(pk=measurement.pk) == before
    client.force_login(actor)
    api = client.get(f"/api/v1/management/service-management/observations/{second.pk}/")
    assert api.status_code == 200
    assert api.json()["measurement_pending"] is True
    detail = client.get(reverse("management:service-management-detail", args=["observations", second.pk]))
    assert detail.status_code == 200
    assert b"reconciliation" in detail.content


@pytest.mark.parametrize("kind", ["versions", "documents", "targets", "executors"])
def test_all_release_workspace_tabs_respect_scope(client, actor, unit, other_unit, kind, settings):
    from governance.release_models import DeploymentTarget, TechnicalDocument
    from integrations.release_models import ReleaseExecutor

    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example"}

    def record(current):
        if kind == "versions":
            return create_version(actor=actor, target=service(current, current.code), label="1.0.0")
        if kind == "documents":
            return TechnicalDocument.objects.create(
                code=current.code, title=current.code, owner=actor, unit=current
            )
        if kind == "targets":
            return DeploymentTarget.objects.create(unit=current, environment="TEST")
        return ReleaseExecutor.objects.create(
            unit=current, name=current.code, endpoint="https://executor.example/deploy", secret="x" * 32
        )

    local = record(unit)
    record(other_unit)
    client.force_login(actor)
    response = client.get(
        reverse("management:release-workspace", args=[kind]),
        {"scope_unit": str(unit.pk), "scope_mode": "own"},
    )
    assert response.status_code == 200
    assert {item.pk for item in response.context["page"]} == {local.pk}


def test_release_versions_list_organizational_versions_with_the_units(client, actor, unit):
    from governance.models import GuidingDocument
    from tests.support.grc_governance import _catalog, _draft_revision

    catalog, control = _catalog(actor)
    document = GuidingDocument.objects.create(code="GLOBAL", kind="POLICY", owner=actor)
    revision = _draft_revision(document, catalog, control, actor)
    shared = create_version(actor=actor, target=document, label=revision.semver, guiding_revision=revision)
    local = create_version(actor=actor, target=service(unit, "Local service"), label="1.0.0")
    client.force_login(actor)
    url = reverse("management:release-workspace", args=["versions"])
    response = client.get(url, {"scope_unit": str(unit.pk), "scope_mode": "own"})
    assert response.status_code == 200
    assert {item.pk for item in response.context["page"]} == {local.pk, shared.pk}
    coverage = response.context["analysis"]["coverage"]
    assert [option["count"] for option in coverage] == [2, 1, 1]
    institutional = client.get(
        url, {"scope_unit": str(unit.pk), "scope_mode": "own", "scope_content": "institutional"}
    )
    assert institutional.status_code == 200
    assert {item.pk for item in institutional.context["page"]} == {shared.pk}


@pytest.mark.parametrize("change", ["read", "export", "current_unit", "original_unit"])
def test_export_download_rechecks_both_capabilities_and_stored_and_current_units(
    client, user_factory, unit, other_unit, change
):
    from governance.models import Contract, ExportRequest, Supplier
    from governance.services.exports import generate_export

    user = user_factory(role=None)
    role = AccessRole.objects.create(code="EXPORT_ACCESS", name="Export access")
    role.capabilities.set(
        Capability.objects.filter(code__in=["contracts.records.read", "contracts.records.export"])
    )
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    other = RoleAssignment.objects.create(user=user, role=role, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Supplier")
    contract = Contract.objects.create(
        number="SECRET", year=2026, object="Sensitive contract", unit=unit, supplier=supplier
    )
    export = generate_export(ExportRequest.objects.create(requested_by=user, format="CSV"))
    if change in {"read", "export"}:
        local_role = AccessRole.objects.create(code="PARTIAL", name="Partial access")
        if change == "read":
            # Legacy inconsistent grants still must not authorize an export without read access.
            AccessRole.capabilities.through.objects.create(
                accessrole=local_role, capability_id="contracts.records.export"
            )
        else:
            local_role.capabilities.set(role.capabilities.exclude(code="contracts.records.export"))
        user.role_assignments.filter(unit=unit).update(role=local_role)
    else:
        # Moving a record must not let a retained grant bypass either unit boundary.
        Contract.objects.filter(pk=contract.pk).update(unit=other_unit)
        if change == "current_unit":
            other.delete()
        else:
            user.role_assignments.filter(unit=unit).delete()
    client.force_login(user)
    response = client.get(reverse("management:export-download", args=[export.pk]))
    assert response.status_code == 403
    export.refresh_from_db()
    assert export.downloaded_at is None


@pytest.mark.parametrize("global_access", [False, True])
def test_legacy_export_requires_global_access(client, user_factory, unit, global_access):
    from core.models import Role
    from governance.models import ExportRequest
    from governance.services.exports import generate_export

    user = user_factory(role=Role.CONTRACT_MANAGER, unit=None if global_access else unit)
    export = generate_export(ExportRequest.objects.create(requested_by=user, format="CSV"))
    export.parameters.pop("exported_scope")
    export.save()
    client.force_login(user)
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == (
        200 if global_access else 403
    )


def test_global_audit_export_authority_remains_explicit(client, user_factory, unit):
    from core.models import Role
    from governance.models import ExportRequest
    from governance.services.exports import generate_export

    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    export = generate_export(ExportRequest.objects.create(requested_by=owner, format="CSV"))
    auditor = user_factory(role=None)
    role = AccessRole.objects.create(code="GLOBAL_EXPORT_AUDIT", name="Global export audit")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "contracts.records.read",
                "contracts.records.export",
                "operation.audit.read",
                "operation.audit.export",
            ]
        )
    )
    RoleAssignment.objects.create(user=auditor, role=role)
    client.force_login(auditor)
    assert client.get(reverse("management:export-download", args=[export.pk])).status_code == 200


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_observations_converge_on_one_measurement(actor, approved_agreement):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    from governance.models import IndicatorMeasurement
    from governance.service_management_models import ServiceObservation

    start = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    barrier = Barrier(2)

    def ingest(index):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return observe(
                actor,
                approved_agreement,
                start + timedelta(hours=index),
                start + timedelta(hours=index + 1),
                f"concurrent-{index}",
                availability="98" if index == 0 else "100",
            ).measurement_id
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(ingest, range(2)))
    assert ids[0] == ids[1]
    assert ServiceObservation.objects.count() == 2
    assert IndicatorMeasurement.objects.get().actual_value == Decimal("99")


def test_topology_matrix_combines_dependency_kinds_and_keeps_export_parity(client, actor, unit):
    from governance.models import Contract, Supplier

    consumer = service(unit, "MULTI_SERVICE")
    component = ConfigurationItem.objects.create(name="MULTI_CI", description="Dependency", unit=unit)
    contract = Contract.objects.create(
        number="MULTI",
        year=2026,
        object="Dependency",
        supplier=Supplier.objects.create(legal_name="Matrix supplier"),
        unit=unit,
    )
    for target, relation in (
        (component.topology_node, RelationKind.DEPENDS_ON),
        (contract.topology_node, RelationKind.SUPPORTED_BY),
    ):
        TopologyEdge.objects.create(source=consumer.topology_node, target=target, relation=relation)
    client.force_login(actor)
    params = {"kind": ["CI", "CONTRACT"]}
    page = client.get(reverse("management:topology-matrix"), params)
    assert {node.pk for node in page.context["matrix"]["dependencies"]} == {
        component.topology_node.pk,
        contract.topology_node.pk,
    }
    export = client.get(reverse("management:topology-matrix-export"), params)
    contents = b"".join(export.streaming_content).decode("utf-8-sig")
    assert "MULTI_CI" in contents and "MULTI/2026" in contents
