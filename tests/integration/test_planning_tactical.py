from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.localization import format_date
from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
from governance.services import acquisitions as items
from governance.services import planning, planning_tactical
from governance.services.planning_workspace import cycle_url
from tests.support.acquisitions import import_rows
from tests.support.acquisitions import private_media as _private_media
from tests.support.planning import _approve_plan, _decision, submit_ended_period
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
        m.ReferenceValue.objects.create(kind="EXPENDITURE_CLASS", code="NO_PREFIX", label="No prefix")
    with pytest.raises(ValidationError):
        m.ReferenceValue.objects.create(kind="RISK_CATEGORY", code="PREFIXED", label="X", match_prefix="3")
    financial = m.ReferenceValue.objects.create(
        kind="EXPENDITURE_CLASS", code="FINANCIAL", label="Financial investment", match_prefix="45"
    )
    assert financial.match_prefix == "4.5"


def test_tactical_panels_classify_portfolio_spend_and_budget(planning_case, client):
    manager, _, cycle, _, _, revision, action = planning_case
    budget = revision.planningbudgetitems.get()
    type(budget).objects.filter(pk=budget.pk).update(expense_nature="")
    blank = planning.plan_payload(revision)
    assert "initiative_type" not in blank["actions"][0] and "expense_nature" not in blank["budget"][0]
    # Keys added later stay out while empty, so hashes of unchanged revisions still match.
    assert not {"trigger", "contingency"} & set(blank["risks"][0])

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
    AcquisitionItem.objects.filter(pk=item.pk).update(expense_nature="Durable goods")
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
        kind="EXPENDITURE_CLASS", code="EQUIPMENT", label="Equipment", match_prefix="4.4"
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
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    ending = m.Contract.objects.create(
        number="77", year=2026, object="License support", supplier=supplier, unit=need.unit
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
    response = client.post(
        reverse("management:planning-value-refer", args=["contract", ending.pk]), follow=True
    )
    demand = m.PlanningDemand.objects.get(source_contract=ending)
    assert demand.category == "CONTRACTING" and demand.description == "License support"
    # The demand leads back to the contract it renews.
    demand_page = client.get(reverse("management:planning-value-detail", args=["needs", demand.pk]))
    assert reverse("management:contract-detail", args=[ending.pk]) in demand_page.content.decode()
    assert "Contract 77/2026" in demand_page.content.decode()
    # What the renewal weighs comes prefilled, and the creation is confirmed.
    ending.refresh_from_db()
    assert (
        ending.current_end_date
        and format_date(ending.current_end_date) in demand.justification
        and "77/2026" in demand.justification
    )
    assert [str(message) for message in response.context["messages"]]
    # The contract now leads to that demand instead of offering to register another one.
    detail = client.get(reverse("management:contract-detail", args=[ending.pk]))
    assert detail.context["renewal_demand"] == demand
    assert reverse("management:planning-value-detail", args=["needs", demand.pk]) in detail.content.decode()
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    assert row["covered"]
    m.PlanningDemand.objects.filter(pk=demand.pk).update(state="SATISFIED")  # an earlier renewal
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    assert row["uncovered"]
    client.post(reverse("management:planning-value-refer", args=["contract", ending.pk]))
    assert m.PlanningDemand.objects.filter(source_contract=ending).count() == 2


def test_contract_manager_without_planning_asks_the_planners_for_the_renewal(
    planning_case, client, user_factory
):
    from core.forms import person_label
    from core.models import Notification, Role

    manager, *_, need, _, _ = planning_case
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    ending = m.Contract.objects.create(
        number="78", year=2026, object="License support", supplier=supplier, unit=need.unit
    )
    # Renewal planning is asked for in the renewal window.
    m.ContractInstrument.objects.create(
        contract=ending, instrument_type="ORIGINAL", end_date=timezone.localdate() + timedelta(days=60)
    )
    role = AccessRole.objects.create(code="RENEWAL_CONTRACTS", name="Contracts")
    role.capabilities.set(Capability.objects.filter(code__startswith="contracts."))
    RoleAssignment.objects.create(user=manager, role=role)
    contracts_manager = user_factory(role=Role.CONTRACT_MANAGER, unit=need.unit)
    client.force_login(contracts_manager)
    detail_url = reverse("management:contract-detail", args=[ending.pk])
    request_url = reverse("management:contract-renewal-request", args=[ending.pk])
    # The demand asked for depends on the decision: none is offered, nor accepted, before it (R5-FIN-02).
    detail = client.get(detail_url)
    assert detail.context["renewal_planners"] == [] and request_url not in detail.content.decode()
    refused = client.post(request_url, follow=True)
    assert "Record the renewal decision before requesting planning." in refused.content.decode()
    m.Contract.objects.filter(pk=ending.pk).update(renewal_decision="RENEW")
    detail = client.get(detail_url)
    assert not detail.context["can_propose_need"]
    assert person_label(manager) in detail.context["renewal_planners"]
    assert request_url in detail.content.decode()
    client.post(request_url)
    client.post(request_url)  # asking again for the same term does not repeat the notice
    notice = Notification.objects.get(recipient=manager, dedup_key__startswith="planning-renewal-request:")
    assert notice.link == detail_url


def test_staff_plan_tracks_training_capacity_and_people_reached(planning_case, client):
    manager, approver, cycle, foundation, need, revision, action = planning_case
    staff = revision.planningpersonnelactions.get()
    [capability] = m.PlanningCapabilityAssessment.objects.bulk_create(
        [
            m.PlanningCapabilityAssessment(
                foundation=foundation,
                phase="DIAGNOSIS",
                title="Infrastructure automation",
                category="INFRASTRUCTURE",
                condition="CRITICAL",
                assessment="Manual deployment.",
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
            "narrative": "First class completed.",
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
        system_source="SERVICE_AVAILABILITY",
    )
    agreement = ServiceAgreement.objects.create(
        title="Portal",
        unit=need.unit,
        owner=manager,
        service=service,
        audience="Citizens",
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
            method="Probe",
            evidence="Export",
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
        "title": "Automation",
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


def test_budget_items_need_an_expense_nature_to_submit(planning_case):
    *_, revision, _action = planning_case
    budget = revision.planningbudgetitems.get()
    label = f"{budget.action.code} ({budget.fiscal_year})"
    assert not [issue for issue in planning.plan_content_issues(revision) if label in issue]
    m.PlanningBudgetItem.objects.filter(pk=budget.pk).update(expense_nature="")
    [issue] = [issue for issue in planning.plan_content_issues(revision) if label in issue]
    assert issue.section == "resources"


def test_final_monitoring_period_requires_lessons_learned(planning_case):
    manager, approver, _cycle, _, _, revision, _action = planning_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-TACTICAL-FINAL"))
    revision.refresh_from_db()
    first, *_, final = revision.monitoring_periods.order_by("period_start")
    assert final.is_final and not first.is_final
    lessons = gettext("Record the lessons learned before closing the final period of the plan.")
    with pytest.raises(ValidationError, match=lessons):
        submit_ended_period(final, manager, approver)
    # With lessons learned, submission moves on to the ordinary completeness checks.
    with pytest.raises(ValidationError) as error:
        submit_ended_period(final, manager, approver, lessons_learned="Involve the business areas early.")
    assert lessons not in str(error.value)
    # The refused submission keeps the typed lessons for the next attempt.
    final.refresh_from_db()
    assert final.lessons_learned == "Involve the business areas early."
    payload = planning.monitoring_payload(final)
    assert payload["final"] and payload["lessons_learned"] == "Involve the business areas early."
    assert "lessons_learned" not in planning.monitoring_payload(first)


@pytest.fixture
def submitted_final_period(planning_case):
    manager, approver, _, _, _, revision, action = planning_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("FINAL-REPORT"))
    period = revision.monitoring_periods.order_by("period_start").last()
    for objective in m.ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision):
        m.PlanningObjectiveUpdate.objects.create(
            period=period,
            objective_version=objective,
            status="ACTIVE",
            progress_percent=0,
            narrative="In progress",
            updated_by=manager,
        )
    m.PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status="ACTIVE",
        progress_percent=25,
        narrative="In progress",
        updated_by=manager,
    )
    for commitment in planning.due_indicator_commitments(period):
        planning.set_planning_indicator_measurement(
            period, manager, commitment=commitment, actual_value=99, narrative="Measurement"
        )
    return submit_ended_period(period, manager, approver, lessons_learned="Involve the business areas early.")


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("outcome", ["APPROVED", "RETURNED"])
def test_final_report_deliberation_preserves_submitted_snapshot(submitted_final_period, legacy, outcome):
    period = submitted_final_period
    if legacy:
        # Reproduce the persisted report format before lessons learned were introduced.
        for snapshot in period.snapshot.values():
            snapshot.pop("final")
            snapshot.pop("lessons_learned")
        m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
            snapshot=period.snapshot,
            content_hash=planning._hash(period.snapshot["restricted"]),
            lessons_learned="",
        )
        period.refresh_from_db()
    stored_snapshot, stored_hash = period.snapshot, period.content_hash
    for restricted, key in ((True, "restricted"), (False, "internal")):
        assert (
            planning._json_ready(planning.monitoring_payload(period, restricted=restricted))
            == stored_snapshot[key]
        )
    planning.decide_monitoring_period(
        period, period.decision_recorder, **(_decision("FINAL-DECISION") | {"outcome": outcome})
    )
    period.refresh_from_db()
    assert period.state == outcome
    assert period.snapshot == stored_snapshot and period.content_hash == stored_hash
    assert period.decisions.get().snapshot_hash == stored_hash
    if legacy and outcome == "RETURNED":
        with pytest.raises(
            ValidationError,
            match=gettext("Record the lessons learned before closing the final period of the plan."),
        ):
            submit_ended_period(period, period.submitted_by, period.decision_recorder)
        period = submit_ended_period(
            period, period.submitted_by, period.decision_recorder, lessons_learned="Lessons from the review."
        )
        assert period.snapshot["restricted"]["lessons_learned"] == "Lessons from the review."
        assert period.snapshot["restricted"]["final"] is True


@pytest.mark.parametrize("lessons", ["", "Text changed after submission."])
def test_final_report_rejects_changed_lessons(submitted_final_period, lessons):
    period = submitted_final_period
    # Bypass model immutability to exercise the decision's live integrity check.
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(lessons_learned=lessons)
    with pytest.raises(ValidationError, match=gettext("The report was changed after submission.")):
        planning.decide_monitoring_period(period, period.decision_recorder, **_decision("TAMPERED-FINAL"))
    period.refresh_from_db()
    assert period.state == "REVIEW" and not period.decisions.exists()


@pytest.fixture
def returned_final_period(submitted_final_period):
    period = submitted_final_period
    return planning.decide_monitoring_period(
        period, period.decision_recorder, **(_decision("RETURN-FINAL") | {"outcome": "RETURNED"})
    )


def _submit_final_report(period, client, entrypoint, lessons):
    from unittest.mock import patch

    actor, recorder = period.submitted_by, period.decision_recorder
    if entrypoint == "service":
        return submit_ended_period(period, actor, recorder, lessons_learned=lessons)
    client.force_login(actor)
    url = (
        reverse("management:planning-monitoring-submit", args=[period.pk])
        if entrypoint == "html"
        else f"/api/v1/management/planning/monitoring/{period.pk}/submit/"
    )
    # A period closes only once it has ended.
    with patch("django.utils.timezone.localdate", return_value=period.period_end):
        return client.post(url, {"recorder": recorder.pk, "lessons_learned": lessons})


@pytest.mark.parametrize("entrypoint", ["service", "html", "api"])
def test_refused_final_submission_keeps_lessons_and_rolls_back_measurements(
    returned_final_period, client, monkeypatch, entrypoint
):
    period = returned_final_period
    snapshot, content_hash = period.snapshot, period.content_hash
    measurements = list(period.indicator_measurements.values_list("measurement_id", flat=True))
    assert measurements
    original_states = list(
        m.IndicatorMeasurement.objects.filter(pk__in=measurements)
        .order_by("pk")
        .values_list("state", flat=True)
    )

    def reject_snapshot(*args, **kwargs):
        # Fail after the submission has already moved the measurements into review.
        assert set(
            m.IndicatorMeasurement.objects.filter(pk__in=measurements).values_list("state", flat=True)
        ) == {"REVIEW"}
        raise ValidationError("Snapshot validation failed")

    monkeypatch.setattr(planning, "monitoring_payload", reject_snapshot)
    lessons = "Keep the lessons despite the submission failure."
    if entrypoint == "service":
        with pytest.raises(ValidationError, match="Snapshot validation failed"):
            _submit_final_report(period, client, entrypoint, lessons)
    else:
        response = _submit_final_report(period, client, entrypoint, lessons)
        assert response.status_code == (302 if entrypoint == "html" else 400)
    period.refresh_from_db()
    assert period.lessons_learned == lessons and period.state == "RETURNED"
    assert (period.snapshot, period.content_hash) == (snapshot, content_hash)
    assert (
        list(
            m.IndicatorMeasurement.objects.filter(pk__in=measurements)
            .order_by("pk")
            .values_list("state", flat=True)
        )
        == original_states
    )


@pytest.mark.parametrize("recorder", ["", "invalid"])
def test_final_submission_keeps_lessons_with_invalid_recorder(returned_final_period, client, recorder):
    period = returned_final_period
    client.force_login(period.submitted_by)
    response = client.post(
        reverse("management:planning-monitoring-submit", args=[period.pk]),
        {"recorder": recorder, "lessons_learned": "Text kept with an invalid recorder."},
    )
    assert response.status_code == 302
    period.refresh_from_db()
    assert period.state == "RETURNED"
    assert period.lessons_learned == "Text kept with an invalid recorder."


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entrypoint", ["service", "html", "api"])
def test_final_submission_locks_lessons_until_snapshot(
    returned_final_period, client, monkeypatch, entrypoint
):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import OperationalError, close_old_connections, transaction

    period = returned_final_period
    submit = planning._submit_monitoring_period
    competing_edits = []

    def competing_edit():
        close_old_connections()
        try:
            with transaction.atomic():
                # NOWAIT probes the real row lock without timing-dependent sleeps.
                candidate = m.PlanningMonitoringPeriod.objects.select_for_update(nowait=True).get(
                    pk=period.pk
                )
                planning.save_monitoring_lessons(
                    candidate, period.submitted_by, "Text from the other request."
                )
            return "saved"
        except OperationalError as exc:
            assert exc.__cause__.sqlstate == "55P03"  # lock_not_available
            return "blocked"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def submit_after_competing_edit(*args, **kwargs):
            competing_edits.append(pool.submit(competing_edit).result(timeout=10))
            return submit(*args, **kwargs)

        monkeypatch.setattr(planning, "_submit_monitoring_period", submit_after_competing_edit)
        result = _submit_final_report(period, client, entrypoint, "Text from the submitting request.")
    if entrypoint != "service":
        assert result.status_code == (302 if entrypoint == "html" else 200)
    assert competing_edits == ["blocked"]
    period.refresh_from_db()
    assert period.state == "REVIEW"
    assert period.lessons_learned == "Text from the submitting request."
    assert period.snapshot["restricted"]["lessons_learned"] == period.lessons_learned


def test_renewal_schedule_needs_no_coverage_for_an_expired_contract_not_renewed(planning_case, monkeypatch):
    *_, need, revision, _ = planning_case
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    ended = m.Contract.objects.create(
        number="78", year=2026, object="Old links", supplier=supplier, unit=need.unit
    )
    m.ContractInstrument.objects.create(
        contract=ended,
        instrument_type="ORIGINAL",
        start_date=revision.start_date - timedelta(days=200),
        end_date=revision.start_date + timedelta(days=90),
        signed_at=revision.start_date - timedelta(days=200),
    )
    m.Contract.objects.filter(pk=ended.pk).update(renewal_decision=m.ContractRenewalDecision.WILL_NOT_RENEW)
    monkeypatch.setattr(
        planning_tactical.timezone, "localdate", lambda: revision.start_date + timedelta(days=91)
    )
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.all())
    # Expired, so it still needs closing, but no planned coverage.
    assert row["state"] == m.RenewalState.EXPIRED and not row["uncovered"]


def test_a_new_procurement_already_planned_asks_for_no_demand(planning_case):
    from governance.services.contracts import contract_next_action

    manager, *_, need, _, action = planning_case
    supplier = m.Supplier.objects.create(legal_name="Supplier", tax_id="11222333000181", tax_country="BR")
    ending = m.Contract.objects.create(
        number="79",
        year=2026,
        object="License support",
        supplier=supplier,
        unit=need.unit,
        renewal_decision="NEW_PROCUREMENT",
    )
    m.ContractAssignment.objects.create(
        contract=ending, role=m.ContractAssignmentRole.MANAGER, name="Manager", user=manager
    )
    m.ContractInstrument.objects.create(
        contract=ending,
        instrument_type="ORIGINAL",
        sequence=0,
        end_date=timezone.localdate() + timedelta(days=60),
        value=Decimal("100.00"),
    )
    ending.refresh_from_db()

    def asks_for_the_demand():
        return str(contract_next_action(ending, manager)["action"]) == "Register the new procurement demand"

    assert asks_for_the_demand()
    # A plan action that lists the contract covers it, as the plan's own renewal listing says.
    action.contracts.add(ending)
    assert planning_tactical.contract_is_planned(ending) and not asks_for_the_demand()
    action.contracts.remove(ending)
    assert asks_for_the_demand()
    # So does a need of the plan's foundation, unless it was rejected.
    m.PlanningNeed.contracts.through.objects.create(planningneed=need, contract=ending)  # submitted: no .add
    assert not asks_for_the_demand()
    m.PlanningNeed.objects.filter(pk=need.pk).update(state="REJECTED")
    assert asks_for_the_demand()


def test_a_budget_line_names_its_action_only_where_the_action_is_shown(planning_case):
    *_, revision, action = planning_case
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    m.PlanningBudgetItem.objects.filter(plan_revision=revision).update(visibility="PUBLIC")
    public = planning.plan_payload(revision, public=True)
    assert not public["actions"] and [line["action"] for line in public["budget"]] == [""]
    assert [line["action"] for line in planning.plan_payload(revision)["budget"]] == [action.code]


def _ending_contract(unit, number, *, end_in_days):
    supplier = m.Supplier.objects.get_or_create(legal_name="Renewal supplier")[0]
    today = timezone.localdate()
    contract = m.Contract.objects.create(
        number=number, year=today.year, object=f"Service {number}", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=today - timedelta(days=400),
        end_date=today + timedelta(days=end_in_days),
        value=Decimal("1000"),
    )
    contract.refresh_from_db()
    return contract


def test_the_renewal_schedule_of_a_unit_plan_lists_the_contracts_of_its_unit(unit, other_unit, user_factory):
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
        _tactical_plan,
    )

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=m.PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="RENEW-UNIT")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=m.ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    planning.submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("ATA-RENEW-UNIT"))
    strategic.refresh_from_db()
    own = _revision(_tactical_plan(cycle, unit), foundation, manager, strategic=strategic)
    other = _revision(_tactical_plan(cycle, other_unit), foundation, manager, strategic=strategic)
    own_action, _, _ = _tactical_content(own, objective, need, manager)
    other_action, _, _ = _tactical_content(other, objective, need, manager)
    own_action.contracts.add(_ending_contract(unit, "UNIT-A", end_in_days=60))
    other_action.contracts.add(_ending_contract(other_unit, "UNIT-B", end_in_days=60))
    # Each unit plans its own renewals: the other unit's contract is neither listed nor "Not covered" (S08-06).
    rows = planning_tactical.renewal_schedule(own, m.Contract.objects.all())
    assert [(row["contract"].number, row["covered"]) for row in rows] == [("UNIT-A", True)]


def test_the_frozen_renewal_schedule_says_what_the_tab_says(planning_case):
    from django.template.loader import render_to_string

    *_, revision, action = planning_case
    contract = _ending_contract(action.execution_unit, "EXPIRED-1", end_in_days=-10)
    m.Contract.objects.filter(pk=contract.pk).update(renewal_decision="WILL_NOT_RENEW")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        start_date=timezone.localdate() - timedelta(days=60)
    )
    revision.refresh_from_db()
    [row] = planning_tactical.renewal_schedule(revision, m.Contract.objects.filter(pk=contract.pk))
    assert (
        row["state"] == "EXPIRED" and not row["covered"] and not row["uncovered"]
    )  # the tab: "Not required"
    frozen = planning_tactical.renewal_snapshot([row])
    html = render_to_string(
        "exports/planning_plan_pdf.html", {"snapshot": {"renewals": frozen}, "revision": revision}
    )
    # The approved document agrees with the tab, and names the contract by number and year (S08-07).
    assert "Not required" in html and "Not covered" not in html
    assert f"EXPIRED-1/{contract.year}" in html


def test_legacy_manual_execution_counts_the_same_after_a_revision(planning_case, client):
    from governance.services.planning_workspace import execution_panel
    from tests.support.planning_workspace import revise as _revise

    manager, _approver, cycle, _foundation, _need, revision, _action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    period = planning.create_monitoring_periods(revision)[0]
    item = revision.planningbudgetitems.get()
    m.PlanningBudgetExecution.objects.create(
        period=period,
        budget_item=item,
        committed_amount=Decimal("400"),
        executed_amount=Decimal("400"),
        updated_by=manager,
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    successor = _revise(revision, manager)
    first = successor.monitoring_periods.order_by("period_start").first()
    m.PlanningMonitoringPeriod.objects.filter(pk=first.pk).update(state="APPROVED")
    # The dashboard, the Resources tab and the year-to-date indicator read one source (S08-10).
    in_year = date(item.fiscal_year, 6, 30)
    assert execution_panel(manager, [cycle], today=in_year)["budget_executed"] == Decimal("400")
    rows = planning_tactical.budget_execution(successor)
    assert sum(row["executed"] for row in rows if row["fiscal_year"] == item.fiscal_year) == Decimal("400")
    client.force_login(manager)
    html = client.get(reverse("management:planning-monitoring-detail", args=[first.pk])).content.decode()
    ledger = html.index("Computed automatically from the contract ledger.")
    assert "No approved results." not in html[ledger : html.index("</article>", ledger)]
    assert "Reported amounts refer to each period and are added up." not in html


def test_suggested_measurement_aggregates_across_full_measurement_window(planning_case):
    from datetime import datetime

    from governance.service_management_models import ServiceAgreement, ServiceObservation

    manager, approver, cycle, _foundation, need, revision, action = planning_case
    service = m.Service.objects.create(
        service_type="BUSINESS",
        name="Window Service",
        slug="window-service",
        description="Service",
        owner=manager,
        unit=need.unit,
    )
    action.services.add(service)
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(monitoring_cadence="QUARTERLY")
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-SUGG-WIN"))
    revision.refresh_from_db()
    periods = planning.create_monitoring_periods(revision)
    q1, q4 = periods[0], periods[3]
    commitment = planning.applicable_indicator_commitments(revision).first()
    percent = m.ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="PERCENT")
    days_unit = m.ReferenceValue.objects.get_or_create(
        kind="INDICATOR_UNIT", code="DAYS", defaults={"label": "Days"}
    )[0]

    # Case 1: ANNUAL PROCUREMENT_CYCLE_DAYS in a QUARTERLY plan spans Q1..Q4.
    objective = commitment.indicator.objective
    proc_indicator = m.PerformanceIndicator.objects.create(
        code="IND-PROC-WIN",
        name="Annual procurement cycle days",
        description="Average cycle days across the annual window",
        owner=manager,
        objective=objective,
        unit_of_measure=days_unit,
        management_level="TACTICAL",
        nature="OUTPUT",
        direction="AT_MOST",
        target_value=Decimal("30.00"),
        periodicity="ANNUAL",
        calculation_method="System",
        system_source="PROCUREMENT_CYCLE_DAYS",
    )
    m.PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(
        indicator=proc_indicator,
        definition_snapshot={
            **commitment.definition_snapshot,
            "periodicity": {"code": "ANNUAL", "label": "Annual"},
        },
    )
    commitment.refresh_from_db()
    demand = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=manager,
        requester=manager,
        title="Procurement window demand",
        category="SERVICE",
        description="Need",
        justification="Why",
        expected_outcome="Result",
    )
    p1 = m.PlanningProcurement.objects.create(
        demand=demand,
        title="Q1 procurement",
        fiscal_year=q1.period_start.year,
        pca_reference="PCA-Q1",
        external_url="https://example.org/p1",
        dfd_url="https://example.org/dfd1",
    )
    q1_contracted = q1.period_start + timedelta(days=10)
    m.PlanningProcurement.objects.filter(pk=p1.pk).update(
        created_at=timezone.make_aware(
            datetime.combine(q1_contracted - timedelta(days=10), datetime.min.time())
        ),
        state="CONTRACTED",
        preparation_started_on=q1_contracted - timedelta(days=10),
        contracted_on=q1_contracted,
    )
    q1_only = planning_tactical.suggested_measurement(commitment, q4, user=manager)
    assert q1_only is not None and q1_only["actual_value"] == Decimal("10.00")

    p2 = m.PlanningProcurement.objects.create(
        demand=demand,
        title="Q4 procurement",
        fiscal_year=q4.period_start.year,
        pca_reference="PCA-Q4",
        external_url="https://example.org/p2",
        dfd_url="https://example.org/dfd2",
    )
    q4_contracted = q4.period_start + timedelta(days=10)
    m.PlanningProcurement.objects.filter(pk=p2.pk).update(
        created_at=timezone.make_aware(
            datetime.combine(q4_contracted - timedelta(days=30), datetime.min.time())
        ),
        state="CONTRACTED",
        preparation_started_on=q4_contracted - timedelta(days=30),
        contracted_on=q4_contracted,
    )
    both_quarters = planning_tactical.suggested_measurement(commitment, q4, user=manager)
    assert both_quarters["actual_value"] == Decimal("20.00")

    # Case 2: SEMIANNUAL SERVICE_AVAILABILITY in a MONTHLY plan spans M1..M6.
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(monitoring_cadence="MONTHLY")
    revision.refresh_from_db()
    m.PlanningMonitoringPeriod.objects.filter(plan_revision=revision).delete()
    monthly_periods = planning.create_monitoring_periods(revision)
    m2, m6 = monthly_periods[1], monthly_periods[5]
    sla_indicator = m.PerformanceIndicator.objects.create(
        code="IND-SLA-WIN",
        name="Semiannual availability",
        description="Weighted availability across 6 months",
        unit=need.unit,
        owner=manager,
        service=service,
        unit_of_measure=percent,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        direction="AT_LEAST",
        target_value=Decimal("95.00"),
        periodicity="SEMIANNUAL",
        calculation_method="System",
        system_source="SERVICE_AVAILABILITY",
    )
    m.PlanningIndicatorCommitment.objects.filter(pk=commitment.pk).update(
        indicator=sla_indicator,
        definition_snapshot={
            **commitment.definition_snapshot,
            "periodicity": {"code": "SEMIANNUAL", "label": "Semiannual"},
        },
    )
    commitment.refresh_from_db()
    agreement = ServiceAgreement.objects.create(
        title="Window SLA",
        unit=need.unit,
        owner=manager,
        service=service,
        audience="Citizens",
        valid_from=m2.period_start - timedelta(days=1),
        valid_until=m6.period_end,
        calendar="24x7",
        availability_target="95.00",
        response_minutes=30,
        resolution_minutes=120,
        indicator=sla_indicator,
    )
    ServiceAgreement.objects.filter(pk=agreement.pk).update(approved_at=timezone.now(), approved_by=approver)
    m2_start = timezone.make_aware(datetime.combine(m2.period_start, datetime.min.time()))
    m6_start = timezone.make_aware(datetime.combine(m6.period_start, datetime.min.time()))
    ServiceObservation.objects.create(
        title="M2 obs",
        unit=need.unit,
        owner=manager,
        agreement=agreement,
        source="monitor",
        external_id="win-m2",
        period_start=m2_start,
        period_end=m2_start + timedelta(days=3),
        method="Probe",
        evidence="Export",
        quality="COMPLETE",
        availability=Decimal("98.00"),
        response_minutes=10,
        resolution_minutes=60,
    )
    ServiceObservation.objects.create(
        title="M6 obs",
        unit=need.unit,
        owner=manager,
        agreement=agreement,
        source="monitor",
        external_id="win-m6",
        period_start=m6_start,
        period_end=m6_start + timedelta(days=1),
        method="Probe",
        evidence="Export",
        quality="COMPLETE",
        availability=Decimal("94.00"),
        response_minutes=10,
        resolution_minutes=60,
    )
    sla_suggestion = planning_tactical.suggested_measurement(commitment, m6, user=manager)
    assert sla_suggestion is not None and sla_suggestion["actual_value"] == Decimal("97.00")
