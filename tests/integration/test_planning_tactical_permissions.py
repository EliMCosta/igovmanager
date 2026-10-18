from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile
from django.urls import reverse

from core.models import AccessRole, Capability, Role, RoleAssignment
from core.permissions import scope_queryset
from governance import models as m
from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
from governance.services import acquisitions as items
from governance.services import planning, planning_tactical, planning_value
from governance.services.planning_workspace import cycle_url
from tests.support.acquisitions import import_rows
from tests.support.acquisitions import private_media as _private_media
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_value import demand
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
private_media = _private_media
pytestmark = pytest.mark.django_db


def test_contract_snapshot_and_download_respect_contract_scope(planning_case, client):
    manager, approver, cycle, _, need, revision, _ = planning_case
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    contract = m.Contract.objects.create(
        number="SECRET77", year=2026, object="Private renewal", supplier=supplier, unit=need.unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        start_date=revision.start_date - timedelta(days=200),
        end_date=revision.start_date + timedelta(days=90),
        signed_at=revision.start_date - timedelta(days=200),
    )
    assert not scope_queryset(m.Contract.objects.all(), manager).filter(pk=contract.pk).exists()
    planning.submit_plan_revision(revision, manager, approver)
    manager.is_superuser = False
    manager.save(update_fields=["is_superuser"])
    assert not scope_queryset(m.Contract.objects.all(), manager).filter(pk=contract.pk).exists()
    client.force_login(manager)
    response = client.get(f"/api/v1/management/planning/revisions/{revision.pk}/")
    assert response.status_code == 200
    rows = response.json()["snapshot"].get("renewals", [])
    assert rows == []
    revision.refresh_from_db()
    stored_hash = revision.snapshot_sha256
    assert revision.snapshot["restricted"]["renewals"][0]["contract_id"] == str(contract.pk)
    artifacts = []
    for kind in ("GENERATED_INTERNAL", "SIGNED_INTERNAL"):
        artifact = m.PlanningArtifact.objects.create(plan_revision=revision, kind=kind, state="READY")
        artifact.file.save("review.pdf", ContentFile(b"%PDF-test"))
        url = reverse("management:planning-artifact-download", args=[artifact.pk])
        assert client.get(url).status_code == 403
        artifacts.append(url)
    role = AccessRole.objects.create(code="REVIEW_CONTRACTS", name="Contracts")
    role.capabilities.set(Capability.objects.filter(code__startswith="contracts."))
    assignment = RoleAssignment.objects.create(user=manager, role=role)
    response = client.get(f"/api/v1/management/planning/revisions/{revision.pk}/")
    assert response.json()["snapshot"]["renewals"][0]["contract_id"] == str(contract.pk)
    for url in artifacts:
        response = client.get(url)
        assert response.status_code == 200
        response.close()
    assignment.delete()
    assert client.get(artifacts[0]).status_code == 403
    revision.refresh_from_db()
    assert revision.snapshot_sha256 == stored_hash
    assert len(revision.snapshot["restricted"]["renewals"]) == 1
    # Old snapshots without stable identities must not be matched by contract number.
    assert planning_tactical.visible_renewal_snapshot([{"contract": "SECRET77"}], manager) == []


def test_mixed_currency_spend(planning_case, client):
    manager, _, cycle, _, _, revision, action = planning_case
    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "currency-review", "name": "Review", "nature": "GOODS"}
    )
    version = import_rows(
        manager, catalog, [["001", "Server", "GOODS", "true", "01", "Hardware", "0101", "Servers"]], levels=2
    )
    items.publish(manager, version)
    items.reconcile(version.pk)
    for currency in ("USD", "BRL"):
        items.save_item(
            manager,
            AcquisitionItem(),
            {
                "action": action,
                "original_item": version.acquisitioncatalogitem_set.get(),
                "reference_date": date(2026, 9, 16),
                "amount_state": "DEFINED",
                "maximum_amount": Decimal("100"),
                "currency": currency,
            },
        )
    panel = planning_tactical.spend_by_classification(revision)
    assert {(row["currency"], row["amount"]) for row in panel["rows"]} == {
        ("USD", Decimal("100")),
        ("BRL", Decimal("100")),
    }
    [comparison] = panel["actions"]
    assert comparison["estimate"] is None and comparison["difference"] is None
    assert {row["currency"] for row in comparison["estimates"]} == {"USD", "BRL"}
    client.force_login(manager)
    response = client.get(cycle_url(cycle, "plan", revision=revision, section="resources"))
    assert response.status_code == 200
    assert "USD 100" in response.content.decode() and "BRL 100" in response.content.decode()
    AcquisitionItem.objects.filter(action=action, currency="BRL").delete()
    [comparison] = planning_tactical.spend_by_classification(revision)["actions"]
    assert comparison["difference"] is None  # A single foreign currency is not comparable either.
    AcquisitionItem.objects.filter(action=action).update(currency="BRL")
    [comparison] = planning_tactical.spend_by_classification(revision)["actions"]
    assert comparison["estimate"] == Decimal("100")
    assert comparison["difference"] == comparison["budget"] - Decimal("100")


def test_the_budget_difference_ignores_an_item_without_estimate(planning_case, client):
    manager, _, cycle, _, _, revision, action = planning_case
    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "unpriced", "name": "Unpriced", "nature": "GOODS"}
    )
    version = import_rows(
        manager,
        catalog,
        [["001", "Desk", "GOODS", "true", "01", "G"], ["002", "Chair", "GOODS", "true", "01", "G"]],
    )
    items.publish(manager, version)
    desk, chair = version.acquisitioncatalogitem_set.order_by("code")
    common = {"action": action, "reference_date": date(2026, 9, 16)}
    items.save_item(
        manager,
        AcquisitionItem(),
        {
            **common,
            "original_item": desk,
            "amount_state": "DEFINED",
            "maximum_amount": Decimal("1000.5"),
            "currency": "BRL",
        },
    )
    items.save_item(manager, AcquisitionItem(), {**common, "original_item": chair})
    [comparison] = planning_tactical.spend_by_classification(revision)["actions"]
    assert comparison["estimates"] == [{"currency": "BRL", "amount": Decimal("1000.5")}]
    assert comparison["without_estimate"] == 1 and comparison["estimate"] == Decimal("1000.5")
    assert comparison["difference"] == comparison["budget"] - Decimal("1000.5")
    client.force_login(manager)
    page = client.get(cycle_url(cycle, "plan", revision=revision, section="resources")).content.decode()
    assert "R$1,000.50" in page


def test_restricted_procurement_suggestion(planning_case, client, user_factory, other_unit):
    manager, approver, cycle, _, _, revision, _ = planning_case
    reader = user_factory(role=Role.GOVERNANCE_MANAGER)
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("REVIEW-PROCUREMENT"))
    period = revision.monitoring_periods.order_by("period_start").first()
    private_demand = demand(manager, other_unit, visibility="RESTRICTED")
    procurement = m.PlanningProcurement.objects.create(
        demand=private_demand,
        title="Private",
        fiscal_year=period.period_end.year,
        pca_reference="PRIVATE",
        dfd_url="https://example.org/dfd",
        external_url="https://example.org/private",
    )
    m.PlanningProcurement.objects.filter(pk=procurement.pk).update(
        state="CONTRACTED",
        preparation_started_on=period.period_start - timedelta(days=10),
        contracted_on=period.period_start,
    )
    assert not planning_value.visible(reader, m.PlanningProcurement).filter(pk=procurement.pk).exists()
    commitment = planning.applicable_indicator_commitments(revision).first()
    m.PerformanceIndicator.objects.filter(pk=commitment.indicator_id).update(
        system_source="PROCUREMENT_CYCLE_DAYS", owner=reader
    )
    client.force_login(reader)
    response = client.get(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "indicator"])
        + f"?target={commitment.pk}"
    )
    assert response.status_code == 200
    assert "actual_value" not in response.context["form"].initial, (
        "Restricted procurement contributes its exact duration to an unauthorized reader"
    )

    # Owning the demand changes nothing: the suggestion is the same for every reader of the cycle.
    m.PlanningDemand.objects.filter(pk=private_demand.pk).update(owner=reader)
    response = client.get(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "indicator"])
        + f"?target={commitment.pk}"
    )
    assert "actual_value" not in response.context["form"].initial
    # Access to the cycle's restricted content includes it.
    m.PlanningTeamMember.objects.bulk_create(
        [m.PlanningTeamMember(cycle=revision.plan.cycle, user=reader, role="COLLABORATOR")]
    )
    response = client.get(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "indicator"])
        + f"?target={commitment.pk}"
    )
    assert response.context["form"].initial["actual_value"] == Decimal("10.00")


def test_service_panel_respects_observation_scope(planning_case, client, user_factory, other_unit):
    from django.utils import timezone

    from governance.service_management_models import ServiceAgreement, ServiceObservation
    from governance.services.service_management import visible

    manager, approver, _, _, need, revision, action = planning_case
    service = m.Service.objects.create(
        name="Panel service", service_type="BUSINESS", description="Service", unit=need.unit
    )
    action.services.add(service)
    percent, _ = m.ReferenceValue.objects.get_or_create(
        kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"}
    )
    indicator = m.PerformanceIndicator.objects.create(
        code="PANEL-SLA",
        name="Availability",
        description="Measured availability",
        unit=need.unit,
        owner=manager,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=percent,
        direction="AT_LEAST",
        target_value=Decimal("99.50"),
        periodicity="MONTHLY",
        calculation_method="Monitor",
    )
    today = timezone.localdate()
    agreement = ServiceAgreement.objects.create(
        title="Panel SLA",
        unit=need.unit,
        owner=manager,
        service=service,
        audience="Citizens",
        valid_from=today - timedelta(days=1),
        valid_until=today + timedelta(days=365),
        calendar="24x7",
        availability_target="99.50",
        response_minutes=30,
        resolution_minutes=120,
        indicator=indicator,
    )
    ServiceAgreement.objects.filter(pk=agreement.pk).update(approved_at=timezone.now(), approved_by=approver)
    observation = ServiceObservation.objects.create(
        title="Private result",
        unit=need.unit,
        owner=manager,
        agreement=agreement,
        source="monitor",
        external_id="panel-1",
        period_start=timezone.now() - timedelta(days=1),
        period_end=timezone.now(),
        method="Probe",
        evidence="Private evidence",
        quality="COMPLETE",
        availability=Decimal("71.23"),
        response_minutes=10,
        resolution_minutes=60,
    )
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="PANEL_READER", name="Read plan and agreements")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["governance.planning.read", "portfolio.services.read"])
    )
    RoleAssignment.objects.create(user=reader, role=role)
    assert visible(reader, ServiceAgreement).filter(pk=agreement.pk).exists()
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("PANEL-SCOPE"))
    period = revision.monitoring_periods.order_by("period_start").first()
    client.force_login(reader)
    url = reverse("management:planning-monitoring-detail", args=[period.pk])

    def assert_hidden():
        assert not visible(reader, ServiceObservation).filter(pk=observation.pk).exists()
        response = client.get(url)
        assert response.status_code == 200
        [row] = response.context["service_levels"]
        assert row["agreement"] == agreement
        assert row["latest"] is None and not row["below_target"]
        assert "71.23" not in response.content.decode()

    assert_hidden()
    observation_role = AccessRole.objects.create(code="PANEL_OBSERVATIONS", name="Read observations")
    observation_role.capabilities.add(Capability.objects.get(code="governance.indicators.read"))
    assignment = RoleAssignment.objects.create(user=reader, role=observation_role, unit=other_unit)
    assert_hidden()
    assignment.unit = need.unit
    assignment.save()
    response = client.get(url)
    assert response.status_code == 200
    [row] = response.context["service_levels"]
    assert row["latest"] == observation and row["below_target"]
    assert "71.23" in response.content.decode()
    assignment.delete()
    assert_hidden()
