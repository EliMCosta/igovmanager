from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
from governance.services import acquisitions as items
from governance.services import planning, planning_tactical
from governance.services.planning_workspace import cycle_url
from tests.support.acquisitions import import_rows
from tests.support.acquisitions import private_media as _private_media
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
private_media = _private_media

pytestmark = pytest.mark.django_db
DAY = date(2026, 9, 16)


def _reference(kind, code):
    return m.ReferenceValue.objects.get(kind=kind, code=code)


def test_economic_classes_require_an_expense_nature_prefix():
    assert _reference("EXPENDITURE_CLASS", "CAPEX").match_prefix == "4"
    with pytest.raises(ValidationError):
        m.ReferenceValue.objects.create(kind="EXPENDITURE_CLASS", code="NO_PREFIX", label="Sem prefixo")
    with pytest.raises(ValidationError):
        m.ReferenceValue.objects.create(kind="RISK_CATEGORY", code="PREFIXED", label="X", match_prefix="3")
    financial = m.ReferenceValue.objects.create(
        kind="EXPENDITURE_CLASS", code="FINANCIAL", label="Inversão financeira", match_prefix="45"
    )
    assert financial.match_prefix == "4.5"


def test_tactical_panels_classify_portfolio_spend_and_budget(planning_case, client):
    manager, _, cycle, _, _, revision, action = planning_case
    budget = revision.planningbudgetitems.get()
    blank = planning.plan_payload(revision)
    assert "initiative_type" not in blank["actions"][0] and "expense_nature" not in blank["budget"][0]

    action.initiative_type = _reference("INITIATIVE_TYPE", "INFRASTRUCTURE_CLOUD")
    action.save()
    budget.expense_nature = "44905200"
    budget.save()
    assert budget.expense_nature == "4.4.90.52.00"
    wrong_list = m.PlanningAction(initiative_type=_reference("TRAINING_TRACK", "CLOUD"))
    with pytest.raises(ValidationError):
        wrong_list.clean()

    catalog = items.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "tactical", "name": "Tactical", "nature": "GOODS"}
    )
    version = import_rows(
        manager,
        catalog,
        [["001", "Server", "GOODS", "true", "01", "Hardware", "0101", "Servers"]],
        levels=2,
    )
    items.publish(manager, version)
    items.reconcile(version.pk)
    server = version.acquisitioncatalogitem_set.get()
    item = items.save_item(
        manager,
        AcquisitionItem(),
        {
            "action": action,
            "original_item": server,
            "reference_date": DAY,
            "amount_state": "DEFINED",
            "maximum_amount": Decimal("80000"),
            "currency": "BRL",
            "expense_nature": "4.4.90.52",
        },
    )
    AcquisitionItem.objects.filter(pk=item.pk).update(expense_nature="Material permanente")
    item.refresh_from_db()
    items.save_item(manager, item, {"description": "Legacy text survives unrelated edits"})

    portfolio = planning_tactical.portfolio_by_initiative(revision)
    assert [(str(row["type"]), row["actions"]) for row in portfolio] == [(str(action.initiative_type), 1)]
    panels = planning_tactical.resources_panels(revision, level=2)
    capex = str(_reference("EXPENDITURE_CLASS", "CAPEX"))
    assert panels["budget_classes"]["labels"] == [capex]
    assert panels["budget_classes"]["years"][0]["total"] == Decimal("100000")
    [row] = panels["spend"]["rows"]
    assert row["classification"] == "0101 — Servers" and row["amount"] == Decimal("80000")
    assert list(panels["spend"]["levels"]) == [1, 2]
    [comparison] = panels["spend"]["actions"]
    assert comparison["difference"] == Decimal("20000")

    payload = planning.plan_payload(revision)
    assert payload["actions"][0]["initiative_type"] == "INFRASTRUCTURE_CLOUD"
    assert payload["budget"][0]["expense_nature"] == "4.4.90.52.00"
    decorated = planning_tactical.decorate_snapshot(payload)
    assert decorated["budget"][0]["economic_class"] == capex
    # Class membership is frozen in the snapshot and kept out of the content hash.
    before = planning._plan_content_hash(revision)
    m.ReferenceValue.objects.create(
        kind="EXPENDITURE_CLASS", code="EQUIPMENT", label="Equipamentos", match_prefix="4.4"
    )
    assert planning._plan_content_hash(revision) == before
    assert planning_tactical.decorate_snapshot(payload)["budget"][0]["economic_class"] == capex
    assert decorated["actions"][0]["initiative_type_label"] == str(action.initiative_type)

    client.force_login(manager)
    resources = client.get(
        cycle_url(cycle, "plan", revision=revision, section="resources") + "&spend_level=2"
    )
    assert resources.status_code == 200 and resources.context["tactical_resources"]["spend"]["level"] == 2
    actions = client.get(cycle_url(cycle, "plan", revision=revision, section="actions"))
    assert actions.status_code == 200 and actions.context["initiative_portfolio"]


def test_renewal_schedule_flags_uncovered_contracts_outside_the_content_hash(planning_case, client):
    manager, _, cycle, _, need, revision, action = planning_case
    supplier = m.Supplier.objects.create(legal_name="Fornecedor", tax_id="11222333000181", tax_country="BR")
    ending = m.Contract.objects.create(
        number="77", year=2026, object="Suporte de licenças", supplier=supplier, unit=need.unit
    )
    before = planning._plan_content_hash(revision)
    m.ContractInstrument.objects.create(
        contract=ending,
        instrument_type="ORIGINAL",
        start_date=revision.start_date - timedelta(days=200),
        end_date=revision.start_date + timedelta(days=90),
        signed_at=revision.start_date - timedelta(days=200),
    )
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    assert row["uncovered"] and not row["covered"]
    assert planning._plan_content_hash(revision) == before
    assert planning.plan_payload(revision)["renewals"][0]["contract"] == "77"
    assert "renewals" not in planning.plan_payload(revision, public=True)
    assert "renewals" not in planning.plan_payload(revision, restricted=False)  # no contract scope

    client.force_login(manager)
    page = client.get(cycle_url(cycle, "plan", revision=revision, section="resources"))
    assert page.context["tactical_resources"]["renewals"] == []  # contracts stay within the reader's scope
    role = AccessRole.objects.create(code="TACTICAL_CONTRACTS", name="Contracts")
    role.capabilities.set(Capability.objects.filter(code__startswith="contracts."))
    RoleAssignment.objects.create(user=manager, role=role)
    page = client.get(cycle_url(cycle, "plan", revision=revision, section="resources"))
    assert [r["contract"] for r in page.context["tactical_resources"]["renewals"]] == [ending]
    detail = client.get(reverse("management:contract-detail", args=[ending.pk]))
    assert detail.context["can_propose_need"]
    client.post(reverse("management:planning-value-refer", args=["contract", ending.pk]))
    demand = m.PlanningDemand.objects.get(source_contract=ending)
    assert demand.category == "CONTRACTING" and demand.description == "Suporte de licenças"
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    assert row["covered"]
    m.PlanningDemand.objects.filter(pk=demand.pk).update(state="SATISFIED")  # an earlier renewal
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    assert row["uncovered"]
    client.post(reverse("management:planning-value-refer", args=["contract", ending.pk]))
    assert m.PlanningDemand.objects.filter(source_contract=ending).count() == 2


def test_staff_plan_tracks_training_capacity_and_people_reached(planning_case, client):
    manager, approver, cycle, foundation, need, revision, action = planning_case
    staff = revision.planningpersonnelactions.get()
    [capability] = m.PlanningCapabilityAssessment.objects.bulk_create(
        [
            m.PlanningCapabilityAssessment(
                foundation=foundation,
                phase="DIAGNOSIS",
                title="Automação de infraestrutura",
                category="INFRASTRUCTURE",
                condition="CRITICAL",
                assessment="Implantação manual.",
            )
        ]
    )
    staff.kind = "HIRING"
    staff.training_track = _reference("TRAINING_TRACK", "DEVOPS")
    with pytest.raises(ValidationError):
        staff.clean()
    staff.kind = "TRAINING"
    staff.unit = need.unit
    staff.capability = capability
    staff.estimated_people = 4
    staff.save()

    [personnel] = planning.plan_payload(revision)["personnel"]
    assert personnel["training_track"] == "DEVOPS" and personnel["capability"] == capability.title
    decorated = planning_tactical.decorate_snapshot({"personnel": [personnel]})
    assert decorated["personnel"][0]["kind_label"] == str(m.PlanningPersonnelActionKind.TRAINING.label)
    [split] = planning_tactical.capacity_split(revision)
    assert split["operating_share"] == Decimal("20.0") and split["projects"] == action.estimated_person_days

    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-TACTICAL-STAFF"))
    period = revision.monitoring_periods.order_by("period_start").first()
    assert "personnel" not in planning.monitoring_payload(period)  # earlier report hashes stay valid

    client.force_login(manager)
    response = client.post(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "personnel"]),
        {
            "personnel_action": str(staff.pk),
            "status": "ACTIVE",
            "progress_percent": 50,
            "people_reached": 3,
            "narrative": "Primeira turma concluída.",
        },
    )
    assert response.status_code == 302
    assert planning.monitoring_payload(period)["personnel"][0]["people_reached"] == 3
    detail = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert any(
        group["kind"] == "personnel" and group["rows"] for group in detail.context["monitoring_groups"]
    )

    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    [row] = planning_tactical.training_by_track(revision)["rows"]
    assert (row["actions"], row["people"], row["reached"]) == (1, 4, 3)
    update = m.PlanningPersonnelUpdate.objects.get()
    with pytest.raises(ValidationError):
        update.save()


def test_budget_execution_feeds_panels_and_suggested_indicator_values(planning_case, client):
    manager, approver, cycle, _, _, revision, action = planning_case
    budget = revision.planningbudgetitems.get()
    budget.expense_nature = "3.3.90.40"
    budget.save()
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-TACTICAL-EXECUTION"))
    period = revision.monitoring_periods.order_by("period_start").first()
    m.PlanningBudgetItem.objects.filter(pk=budget.pk).update(fiscal_year=period.period_end.year)
    m.PlanningBudgetExecution.objects.create(
        period=period,
        budget_item=budget,
        committed_amount=Decimal("30000"),
        executed_amount=Decimal("25000"),
        updated_by=manager,
    )
    commitment = planning.applicable_indicator_commitments(revision).first()
    m.PerformanceIndicator.objects.filter(pk=commitment.indicator_id).update(
        system_source="BUDGET_EXECUTION_PERCENT"
    )

    client.force_login(manager)
    form = client.get(
        reverse("management:planning-monitoring-update-create", args=[period.pk, "indicator"])
        + f"?target={commitment.pk}"
    ).context["form"]
    assert form.initial["actual_value"] == Decimal("25.00") and form.initial["source_reference"]
    m.PlanningBudgetItem.objects.filter(pk=budget.pk).update(visibility="RESTRICTED")
    assert planning_tactical.suggested_measurement(commitment, period, user=manager, restricted=False) is None
    m.PlanningBudgetItem.objects.filter(pk=budget.pk).update(visibility=budget.visibility)
    detail = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    [row] = detail.context["budget_execution"]
    assert row["economic_class"] == str(_reference("EXPENDITURE_CLASS", "OPEX"))
    assert (row["committed"], row["executed_share"]) == (Decimal("30000"), Decimal("25.0"))

    assert planning_tactical.resources_panels(revision)["execution"] is None  # only approved periods count
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    [row] = planning_tactical.resources_panels(revision)["execution"]
    assert row["executed"] == Decimal("25000")


def test_service_availability_weights_complete_observations_of_plan_services(planning_case, user_factory):
    from datetime import datetime

    from django.utils import timezone

    from governance.service_management_models import ServiceAgreement, ServiceObservation

    manager, approver, _, _, need, revision, action = planning_case
    service = m.Service.objects.create(
        service_type="BUSINESS",
        name="Portal",
        slug="portal",
        unit=need.unit,
        owner=manager,
        description="Portal",
    )
    action.services.add(service)
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-TACTICAL-SLA"))
    period = revision.monitoring_periods.order_by("period_start").first()
    percent = m.ReferenceValue.objects.get_or_create(
        kind="INDICATOR_UNIT", code="PERCENT", defaults={"label": "Percent"}
    )[0]
    indicator = m.PerformanceIndicator.objects.create(
        code="SLA-PORTAL",
        name="Disponibilidade",
        description="Disponibilidade medida",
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
        system_source="SERVICE_AVAILABILITY",
    )
    agreement = ServiceAgreement.objects.create(
        title="Portal",
        unit=need.unit,
        owner=manager,
        service=service,
        audience="Cidadãos",
        valid_from=timezone.localdate() - timedelta(days=1),
        valid_until=period.period_end,
        calendar="24x7",
        availability_target="99.50",
        response_minutes=30,
        resolution_minutes=120,
        indicator=indicator,
    )
    ServiceAgreement.objects.filter(pk=agreement.pk).update(approved_at=timezone.now(), approved_by=approver)
    start = timezone.make_aware(datetime.combine(period.period_start, datetime.min.time()))

    def observe(event, days, availability, quality="COMPLETE", offset=0):
        ServiceObservation.objects.create(
            title="Portal",
            unit=need.unit,
            owner=manager,
            agreement=agreement,
            source="monitor",
            external_id=event,
            period_start=start + timedelta(days=offset),
            period_end=start + timedelta(days=offset + days),
            method="Sonda",
            evidence="Exportação",
            quality=quality,
            availability=Decimal(availability),
            response_minutes=10,
            resolution_minutes=60,
        )

    observe("a", 3, "100")
    observe("b", 1, "96", offset=3)
    observe("partial", 1, "0", quality="INCOMPLETE", offset=4)  # incomplete data never counts

    commitment = planning.applicable_indicator_commitments(revision).first()
    commitment.indicator = indicator
    suggestion = planning_tactical.suggested_measurement(commitment, period, user=manager)
    assert suggestion["actual_value"] == Decimal("99.00")  # (3×100 + 1×96) / 4 days
    reader = user_factory(role=None)
    assert planning_tactical.suggested_measurement(commitment, period, user=reader) is None
    role = AccessRole.objects.create(code="TACTICAL_OBSERVATIONS", name="Observations")
    role.capabilities.add(Capability.objects.get(code="governance.indicators.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=need.unit)
    # Observation access alone does not grant access to its agreement.
    assert planning_tactical.suggested_measurement(commitment, period, user=reader) is None
    role.capabilities.add(Capability.objects.get(code="portfolio.services.read"))
    assert planning_tactical.suggested_measurement(commitment, period, user=reader)[
        "actual_value"
    ] == Decimal("99.00")
    [row] = planning_tactical.service_levels(revision, manager)
    assert row["latest"].external_id == "b" and row["below_target"]
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    assert planning_tactical.service_levels(revision, manager, restricted=False) == []
    assert planning_tactical.suggested_measurement(commitment, period, user=manager, restricted=False) is None


def test_capability_assessment_api_links_stay_within_the_reader_scope(
    planning_case, unit, other_unit, user_factory
):
    from types import SimpleNamespace

    from core.models import Role
    from governance.serializers import PlanningCapabilityAssessmentSerializer
    from tests.support.risk_governance import create_risk

    manager, _, _, foundation, _, _, _ = planning_case
    reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    data = {
        "foundation": str(foundation.pk),
        "title": "Automação",
        "category": "INFRASTRUCTURE",
        "condition": "CRITICAL",
        "assessment": "Manual.",
    }
    context = {"request": SimpleNamespace(user=reader)}
    outside = PlanningCapabilityAssessmentSerializer(
        data=data | {"governance_risks": [str(create_risk(other_unit, manager).pk)]}, context=context
    )
    assert not outside.is_valid() and "governance_risks" in outside.errors
    inside = PlanningCapabilityAssessmentSerializer(
        data=data | {"governance_risks": [str(create_risk(unit, manager).pk)]}, context=context
    )
    assert inside.is_valid(), inside.errors


def test_personnel_action_api_accepts_only_staff_needs(planning_case):
    from types import SimpleNamespace

    from governance.serializers import PlanningPersonnelActionSerializer

    manager, _, _, _, need, revision, _ = planning_case
    staff = m.PlanningPersonnelAction.objects.get(plan_revision=revision, code="PES-001")
    context = {"request": SimpleNamespace(user=manager)}

    def serializer():
        return PlanningPersonnelActionSerializer(
            staff, data={"needs": [str(need.pk)]}, partial=True, context=context
        )

    rejected = serializer()
    assert not rejected.is_valid() and "needs" in rejected.errors
    m.PlanningNeed.objects.filter(pk=need.pk).update(category="PERSONNEL")
    accepted = serializer()
    assert accepted.is_valid(), accepted.errors
    accepted.save()
    assert list(staff.needs.all()) == [need]
