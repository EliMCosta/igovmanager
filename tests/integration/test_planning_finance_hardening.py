"""Regression coverage for Planning, Budget & Finance, and Management Overview hardening."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, Role, RoleAssignment
from core.permissions import action_capability_candidates
from governance import models as m
from governance.services import architecture as arch
from governance.services import finance, finance_imports, pdca
from governance.services import planning_assurance as assurance
from governance.services import planning_value as value
from governance.services.oversight import cancel_decision, implement_decision
from governance.services.planning import create_monitoring_periods
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.compliance_campaigns import running_campaign
from tests.support.contract_integrity import financial_entry
from tests.support.financial_permissions import grant_financial_operator
from tests.support.pdca import _executive_metrics
from tests.support.planning import _blank_pdf, _cycle, _revision
from tests.support.planning_value import demand, investment, prepared, procurement
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
catalog_factory = _catalog_factory

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]

YEAR = timezone.localdate().year


def _cap(code: str, action: str) -> str:
    return action_capability_candidates(code, action)[0]


def _grant_caps(user, caps: list[str], *, unit=None, role_code: str | None = None):
    code = role_code or f"HARDEN_{uuid4().hex[:8]}"
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.set(Capability.objects.filter(code__in=caps))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


def _make_contract(unit, number="H-1", supplier=None):
    supplier = supplier or m.Supplier.objects.create(legal_name=f"Supplier {number}")
    contract = m.Contract.objects.create(
        number=number, year=YEAR, object=f"Service {number}", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(YEAR, 1, 1),
        end_date=date(YEAR, 12, 31),
        value=Decimal("10000"),
    )
    return contract


def _foundation(cycle, manager):
    start = timezone.localdate()
    return m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Standard planning methodology.",
        organizational_strategies="Institutional strategic alignment.",
        work_plan="Preparation schedule and milestones.",
        work_start=start,
        work_end=start + timedelta(days=90),
        created_by=manager,
    )


# ---------------------------------------------------------------------------
# 1. Budget & Finance hardening
# ---------------------------------------------------------------------------


def test_appropriation_cannot_change_unit_once_forecasts_or_movements_exist(unit, other_unit):
    supplier = m.Supplier.objects.create(legal_name="Direct Vendor")
    a_forecast = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-FC", name="Forecasted", initial_amount=Decimal("5000")
    )
    m.FinancialForecast.objects.create(
        appropriation=a_forecast,
        supplier=supplier,
        description="Subscription",
        period=date(YEAR, 4, 1),
        amount=Decimal("200"),
    )
    a_forecast.unit = other_unit
    with pytest.raises(ValidationError, match="cannot change its unit"):
        a_forecast.full_clean()

    a_move = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-MV", name="Moved", initial_amount=Decimal("5000")
    )
    m.BudgetMovement.objects.create(
        appropriation=a_move,
        kind="SUPPLEMENT",
        occurred_on=date(YEAR, 2, 1),
        amount=Decimal("500"),
        reference="DECREE-1",
        reason="Supplement",
    )
    a_move.unit = other_unit
    with pytest.raises(ValidationError, match="cannot change its unit"):
        a_move.full_clean()


def test_budget_movement_rejects_whitespace_only_reference_and_reason(unit):
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-WS", name="Whitespace", initial_amount=Decimal("1000")
    )
    blank_ref = m.BudgetMovement(
        appropriation=appropriation,
        kind="SUPPLEMENT",
        occurred_on=date(YEAR, 2, 1),
        amount=Decimal("100"),
        reference="   ",
        reason="Valid reason",
    )
    with pytest.raises(ValidationError) as ref_exc:
        blank_ref.full_clean()
    assert "reference" in ref_exc.value.message_dict

    blank_reason = m.BudgetMovement(
        appropriation=appropriation,
        kind="SUPPLEMENT",
        occurred_on=date(YEAR, 2, 1),
        amount=Decimal("100"),
        reference="DEC-1",
        reason="   ",
    )
    with pytest.raises(ValidationError) as reason_exc:
        blank_reason.full_clean()
    assert "reason" in reason_exc.value.message_dict


def test_appropriation_api_blocks_inactive_unit_on_create_and_allows_updating_existing(unit, user_factory):
    inactive = OrganizationUnit.objects.create(code="OLD-UNIT", name="Inactive Unit", active=False)
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=None)
    grant_financial_operator(actor, None)
    api = APIClient()
    api.force_authenticate(actor)

    created = api.post(
        "/api/v1/management/finance/appropriations/",
        {
            "fiscal_year": YEAR,
            "unit": str(inactive.pk),
            "code": "DOT-INACT",
            "name": "Inactive attempt",
            "initial_amount": "1000.00",
        },
        format="json",
    )
    assert created.status_code == 400
    assert "unit" in created.json()["error"]["detail"]

    existing = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=inactive, code="DOT-LEG", name="Legacy", initial_amount=Decimal("1000")
    )
    updated = api.patch(
        f"/api/v1/management/finance/appropriations/{existing.pk}/",
        {"name": "Legacy updated"},
        format="json",
    )
    assert updated.status_code == 200
    existing.refresh_from_db()
    assert existing.name == "Legacy updated"
    assert existing.unit_id == inactive.pk


def test_direct_entry_api_scopes_reversal_and_preserves_fields_on_put(unit, user_factory):
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    supplier = m.Supplier.objects.create(legal_name="Direct API Vendor")
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-DIR", name="Direct", initial_amount=Decimal("5000")
    )
    prior_appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR - 1, unit=unit, code="DOT-PRIOR", name="Prior", initial_amount=Decimal("5000")
    )
    contract = _make_contract(unit, "C-REV", supplier=supplier)
    contract_entry = financial_entry(
        contract,
        "COMMITMENT",
        Decimal("300"),
        "NE-CONTRACT",
        occurred_on=date(YEAR, 2, 1),
    )
    api = APIClient()
    api.force_authenticate(actor)

    # Cannot reverse a contract entry via the direct entry API.
    bad_reversal = api.post(
        "/api/v1/management/finance/entries/",
        {
            "appropriation": str(appropriation.pk),
            "supplier": str(supplier.pk),
            "entry_type": "REVERSAL",
            "amount": "100.00",
            "occurred_on": f"{YEAR}-03-01",
            "reference": "EST-1",
            "description": "Cross-lane reversal",
            "reversal_of": str(contract_entry.pk),
        },
        format="json",
    )
    assert bad_reversal.status_code == 400
    assert "reversal_of" in bad_reversal.json()["error"]["detail"]

    # PUT omitting fiscal_year preserves the existing fiscal_year rather than recomputing it.
    prior_year_entry = m.FinancialEntry.objects.create(
        appropriation=prior_appropriation,
        supplier=supplier,
        entry_type="COMMITMENT",
        amount=Decimal("250"),
        occurred_on=date(YEAR, 3, 5),
        reference="NE-PRIOR",
        description="Carryover direct",
        fiscal_year=YEAR - 1,
    )
    put_resp = api.put(
        f"/api/v1/management/finance/entries/{prior_year_entry.pk}/",
        {
            "appropriation": str(prior_appropriation.pk),
            "supplier": str(supplier.pk),
            "entry_type": "COMMITMENT",
            "amount": "250.00",
            "occurred_on": f"{YEAR}-03-05",
            "reference": "NE-PRIOR",
            "description": "Updated description",
        },
        format="json",
    )
    assert put_resp.status_code == 200, put_resp.json()
    prior_year_entry.refresh_from_db()
    assert prior_year_entry.fiscal_year == YEAR - 1
    assert prior_year_entry.description == "Updated description"


def test_direct_entry_edit_enforces_pay_vs_execute_segregation_on_get(client, unit, user_factory):
    supplier = m.Supplier.objects.create(legal_name="Seg Vendor")
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-SEG", name="Segregated", initial_amount=Decimal("2000")
    )
    m.FinancialEntry.objects.create(
        appropriation=appropriation,
        supplier=supplier,
        entry_type="COMMITMENT",
        amount=Decimal("200"),
        occurred_on=date(YEAR, 2, 1),
        reference="NE-SEG",
        description="Direct commitment",
        fiscal_year=YEAR,
    )
    m.FinancialEntry.objects.create(
        appropriation=appropriation,
        supplier=supplier,
        entry_type="SETTLEMENT",
        amount=Decimal("200"),
        occurred_on=date(YEAR, 2, 5),
        reference="NL-SEG",
        description="Direct settlement",
        fiscal_year=YEAR,
    )
    payment = m.FinancialEntry.objects.create(
        appropriation=appropriation,
        supplier=supplier,
        entry_type="PAYMENT",
        amount=Decimal("100"),
        occurred_on=date(YEAR, 2, 15),
        reference="OB-SEG",
        description="Direct payment",
        fiscal_year=YEAR,
    )

    # Executor without FINANCIAL_PAY cannot open payment edit form on GET.
    executor = _grant_caps(
        user_factory(username="fin_exec", unit=unit),
        [
            _cap(CapabilityCode.BUDGET_MANAGE, "read"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "read"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "create"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "update"),
        ],
        unit=unit,
    )
    client.force_login(executor)
    assert client.get(reverse("management:finance-entry-edit", args=[payment.pk])).status_code == 403


def test_forecast_edit_blocks_cross_unit_contract_on_get_and_normalizes_period(
    client, unit, other_unit, user_factory
):
    other_contract = _make_contract(other_unit, "OTHER-FC")
    own_contract = _make_contract(unit, "OWN-FC")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)

    forbidden = client.get(
        reverse("management:finance-forecast-create"), {"contract": str(other_contract.pk)}
    )
    assert forbidden.status_code in {403, 404}

    ok = client.get(
        reverse("management:finance-forecast-create"),
        {"contract": str(own_contract.pk), "period": f"{YEAR}-05-19"},
    )
    assert ok.status_code == 200
    assert ok.context["form"].initial["period"] == date(YEAR, 5, 1)


def test_finance_import_scopes_supplier_lookup_to_user_visible_suppliers(unit, other_unit, user_factory):
    hidden_supplier = m.Supplier.objects.create(
        legal_name="Hidden Vendor",
        tax_country="US",
        tax_id="99-8887776",
    )
    _make_contract(other_unit, "HIDDEN-C", supplier=hidden_supplier)
    actor = _grant_caps(
        user_factory(role=None, username="unit_importer", unit=unit),
        [
            _cap(CapabilityCode.BUDGET_MANAGE, "read"),
            _cap(CapabilityCode.BUDGET_MANAGE, "create"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "read"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "create"),
        ],
        unit=unit,
    )
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="DOT-IMP", name="Import", initial_amount=Decimal("1000")
    )
    visible_pks = set(finance.suppliers_for(actor).values_list("pk", flat=True))
    assert hidden_supplier.pk not in visible_pks
    with pytest.raises(ValidationError, match="Supplier not found"):
        finance_imports._build(
            actor,
            {
                "entry_type": "COMMITMENT",
                "reference": "NE-IMP-1",
                "occurred_on": f"{YEAR}-06-01",
                "amount": "150",
                "appropriation": appropriation.code,
                "supplier_tax_id": hidden_supplier.tax_id,
                "description": "Attempt cross-unit supplier",
            },
            set(),
        )


# ---------------------------------------------------------------------------
# 2. Management Overview hardening
# ---------------------------------------------------------------------------


def test_management_overview_respects_selected_scope_and_own_vs_subtree_for_demands_and_finance(
    client, unit, other_unit, user_factory
):
    child = OrganizationUnit.objects.create(code="SUB-OV", name="Sub Unit", parent=unit, active=True)
    actor = _grant_caps(
        user_factory(username="ov_manager", unit=None),
        [
            _cap(CapabilityCode.PLANNING_MANAGE, "read"),
            _cap(CapabilityCode.PLANNING_MANAGE, "create"),
            _cap(CapabilityCode.PLANNING_MANAGE, "update"),
            _cap(CapabilityCode.BUDGET_MANAGE, "read"),
            _cap(CapabilityCode.BUDGET_MANAGE, "update"),
            _cap(CapabilityCode.FINANCIAL_EXECUTE, "read"),
        ],
        unit=None,
    )
    client.force_login(actor)

    demand(actor, unit, title="Parent demand")
    demand(actor, child, title="Child demand")
    demand(actor, other_unit, title="Other demand")

    overdue_date = timezone.localdate() - timedelta(days=90)
    supplier = m.Supplier.objects.create(legal_name="Direct Alert Vendor")
    parent_app = m.BudgetAppropriation.objects.create(
        fiscal_year=overdue_date.year,
        unit=unit,
        code="DOT-OV-P",
        name="Parent App",
        initial_amount=Decimal("5000"),
    )
    child_app = m.BudgetAppropriation.objects.create(
        fiscal_year=overdue_date.year,
        unit=child,
        code="DOT-OV-C",
        name="Child App",
        initial_amount=Decimal("5000"),
    )
    for prefix, app in (("P", parent_app), ("C", child_app)):
        m.FinancialEntry.objects.create(
            appropriation=app,
            supplier=supplier,
            entry_type="COMMITMENT",
            amount=Decimal("300"),
            occurred_on=overdue_date,
            reference=f"NE-OV-{prefix}",
            description=f"Overdue direct {prefix}",
            fiscal_year=overdue_date.year,
        )
        m.FinancialEntry.objects.create(
            appropriation=app,
            supplier=supplier,
            entry_type="SETTLEMENT",
            amount=Decimal("300"),
            occurred_on=overdue_date,
            reference=f"NL-OV-{prefix}",
            description=f"Overdue direct {prefix}",
            fiscal_year=overdue_date.year,
        )

    overview_url = reverse("management:management-overview")
    own_resp = client.get(overview_url, {"scope_unit": str(unit.pk), "scope_mode": "own"})
    subtree_resp = client.get(overview_url, {"scope_unit": str(unit.pk), "scope_mode": "subtree"})
    assert own_resp.status_code == 200
    assert subtree_resp.status_code == 200

    own_metrics = _executive_metrics(own_resp)
    subtree_metrics = _executive_metrics(subtree_resp)
    assert own_metrics["Demands awaiting triage"]["value"] == 1
    assert subtree_metrics["Demands awaiting triage"]["value"] == 2

    own_kpis = {item["label"]: item["value"] for item in own_resp.context["kpis"]}
    subtree_kpis = {item["label"]: item["value"] for item in subtree_resp.context["kpis"]}
    assert own_kpis["Budget and finance alerts"] == 1
    assert subtree_kpis["Budget and finance alerts"] == 2

    finance_priorities = [item for item in own_resp.context["priorities"] if item["domain_key"] == "finance"]
    assert len(finance_priorities) == 1
    assert unit.code in finance_priorities[0]["unit"]


# ---------------------------------------------------------------------------
# 3. IT Planning, Strategy, PDCA, Assurance & Value hardening
# ---------------------------------------------------------------------------


def test_verify_improvement_rejects_already_completed_record(planning_case):
    manager, approver, _, _, _, revision, action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    revision.refresh_from_db()
    period = create_monitoring_periods(revision)[0]
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Deviation found",
        has_deviation=True,
        disposition="CORRECT",
        updated_by=manager,
    )
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Tighten change window",
        owner=approver,
        due_date=timezone.localdate() + timedelta(days=15),
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    pdca.verify_improvement(actor=manager, improvement=improvement, verification="Verified once")
    with pytest.raises(ValidationError, match="unchangeable|already been completed"):
        pdca.verify_improvement(actor=manager, improvement=improvement, verification="Verified twice")


def test_accept_handover_rejects_second_acceptance(planning_case):
    manager, *_ = planning_case
    _, _, transition, *_ = investment(planning_case)
    arch.realize(manager, transition, "TI validated the implemented institutional process")
    action = planning_case[-1]
    handover = assurance.save_handover(
        manager,
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": manager,
            "support": "Service owner",
            "knowledge": "Runbook",
            "service_levels": "Standard SLA",
            "monitoring": "Dashboards",
            "recovery": "Tested backup",
            "acceptance": "Signed memo",
        },
    )
    assurance.accept_handover(manager, handover)
    with pytest.raises(ValidationError, match="already been accepted|immutable"):
        assurance.accept_handover(manager, handover)


def test_null_fk_patch_returns_400_instead_of_500_for_allocation_and_procurement(planning_case):
    manager, *_ = planning_case
    _, assessment = prepared(planning_case)
    proc = procurement(planning_case, assessment)
    alloc = proc.allocations.first()

    api = APIClient()
    api.force_authenticate(manager)
    alloc_resp = api.patch(
        f"/api/v1/management/planning/procurement-allocations/{alloc.pk}/",
        {"procurement": None},
        format="json",
    )
    assert alloc_resp.status_code == 400

    proc_resp = api.patch(
        f"/api/v1/management/planning/value/procurements/{proc.pk}/",
        {"demand": None},
        format="json",
    )
    assert proc_resp.status_code == 400


def test_allocation_view_blocks_unauthorized_user_and_locked_procurement_on_get(
    client, planning_case, user_factory
):
    manager, *_ = planning_case
    _, assessment = prepared(planning_case)
    proc = procurement(planning_case, assessment)
    url = reverse("management:planning-allocation-create", args=[proc.pk])

    reader = user_factory(role=Role.AUDITOR, unit=None)
    client.force_login(reader)
    assert client.get(url).status_code == 403

    m.PlanningProcurement.objects.filter(pk=proc.pk).update(state="SELECTION")
    client.force_login(manager)
    locked_resp = client.get(url)
    assert locked_resp.status_code == 302


def test_planning_value_edit_enforces_create_permission_and_editable_revision_on_get(
    client, planning_case, user_factory
):
    manager, _, _, _, _, revision, _ = planning_case
    reader = user_factory(role=Role.AUDITOR, unit=None)
    client.force_login(reader)
    assert client.get(reverse("management:planning-value-create", args=["needs"])).status_code == 403
    assert client.get(reverse("management:planning-value-create", args=["streams"])).status_code == 403

    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    client.force_login(manager)
    resp = client.get(
        reverse("management:planning-value-create", args=["solutions"]),
        {"revision": str(revision.pk)},
    )
    assert resp.status_code == 302


def test_refer_source_handles_organizational_finding_and_inactive_owner_fallback(
    planning_case, catalog_factory, unit, user_factory
):
    from compliance.models import ComplianceFinding, ComplianceProgram

    manager, *_ = planning_case
    _grant_caps(
        manager,
        [
            _cap(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
            _cap(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "read"),
            _cap(CapabilityCode.GOVERNANCE_MANAGE, "read"),
        ],
        unit=None,
    )
    _, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ComplianceProgram.objects.filter(pk=campaign.program_id).update(unit=None)
    campaign.program.refresh_from_db()
    org_finding = ComplianceFinding.objects.create(
        program=campaign.program,
        assessment=assessment,
        title="Org-wide gap",
        description="No unit assigned",
        owner=manager,
    )
    assert value.can_refer(manager, org_finding, "source_finding") is False
    with pytest.raises(ValidationError, match="organizational unit"):
        value.refer_source(manager, "finding", org_finding.pk)

    inactive_owner = user_factory(username="inactive_owner", role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = m.GovernanceBody.objects.create(code="CIT-REF", name="Referral Body", unit=unit)
    decision = m.GovernanceDecision.objects.create(
        reference="DEC-INACT-1",
        title="Decision with inactive owner",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Deliver improvement",
        rationale="Required",
        owner=inactive_owner,
    )
    type(inactive_owner).objects.filter(pk=inactive_owner.pk).update(is_active=False)
    created_demand = value.refer_source(manager, "decision", decision.pk)
    assert created_demand.owner_id == manager.pk


def test_solution_derive_blocks_cross_cycle_target_revision(client, planning_case, other_unit, user_factory):
    manager, approver, _, _, _, revision, _ = planning_case
    other_cycle = _cycle(
        mode="SINGLE_PLAN", manager=manager, approver=approver, unit=other_unit, suffix="DERIVE"
    )
    other_plan = other_cycle.plans.first()
    other_foundation = _foundation(other_cycle, manager)
    other_rev = _revision(other_plan, other_foundation, manager)
    solution = m.PlanningSolution.objects.filter(plan_revision=revision).first()

    # Limit user to unit_a so other_cycle (scoped to other_unit) is outside their visible cycles.
    unit_a = OrganizationUnit.objects.create(code="UNIT-DERIVE-A", name="Derive A", active=True)
    m.PlanningCycle.objects.filter(pk=revision.plan.cycle_id).update(scope="SELECTED_UNITS")
    revision.plan.cycle.covered_units.through.objects.get_or_create(
        planningcycle=revision.plan.cycle, organizationunit=unit_a
    )
    unit_manager = _grant_caps(
        user_factory(username="derive_mgr", unit=unit_a),
        [
            _cap(CapabilityCode.PLANNING_MANAGE, "read"),
            _cap(CapabilityCode.PLANNING_MANAGE, "create"),
            _cap(CapabilityCode.PLANNING_MANAGE, "update"),
        ],
        unit=unit_a,
    )
    client.force_login(unit_manager)

    resp = client.post(
        reverse("management:planning-solution-derive", args=[solution.pk]),
        {"revision": str(other_rev.pk)},
    )
    assert resp.status_code == 404


def test_planning_need_merge_blocks_cross_cycle_target_in_api_and_web(client, planning_case, other_unit):
    manager, approver, _, _, need, _, _ = planning_case
    other_cycle = _cycle(
        mode="SINGLE_PLAN", manager=manager, approver=approver, unit=other_unit, suffix="MERGE"
    )
    other_foundation = _foundation(other_cycle, manager)
    other_campaign = m.PlanningNeedCampaign.objects.create(
        foundation=other_foundation,
        title="Other campaign",
        instructions="Submit needs",
        starts_on=timezone.localdate(),
        ends_on=timezone.localdate() + timedelta(days=30),
        state=m.PlanningNeedCampaignState.OPEN,
        created_by=manager,
    )
    other_need = m.PlanningNeed.objects.create(
        campaign=other_campaign,
        code="OTH-1",
        unit=other_unit,
        requester=manager,
        category=m.PlanningNeedCategory.SERVICE,
        title="Other cycle need",
        description="Desc",
        justification="Just",
        expected_outcome="Out",
        state=m.PlanningNeedState.SUBMITTED,
    )
    m.PlanningNeed.objects.filter(pk=need.pk).update(state=m.PlanningNeedState.SUBMITTED)

    api = APIClient()
    api.force_authenticate(manager)
    api_resp = api.post(
        f"/api/v1/management/planning/needs/{need.pk}/triage/",
        {"outcome": "MERGED", "merged_into": str(other_need.pk), "reason": "cross"},
        format="json",
    )
    assert api_resp.status_code == 404

    client.force_login(manager)
    web_resp = client.post(
        reverse("management:planning-need-action", args=[need.pk, "merge"]),
        {"merged_into": str(other_need.pk), "reason": "cross"},
    )
    assert web_resp.status_code == 404


def test_planning_need_api_blocks_cross_unit_product_relation(planning_case, unit, other_unit, user_factory):
    manager, approver, _, _, _, _, _ = planning_case
    cycle = _cycle(
        mode="SINGLE_PLAN", manager=manager, approver=approver, units=(unit, other_unit), suffix="XUNIT"
    )
    foundation = _foundation(cycle, manager)
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(
        state=m.PlanningFoundationState.DIAGNOSIS_DRAFT
    )
    campaign = m.PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Scoped campaign",
        instructions="Submit needs",
        starts_on=timezone.localdate(),
        ends_on=timezone.localdate() + timedelta(days=30),
        state=m.PlanningNeedCampaignState.OPEN,
        created_by=manager,
    )

    contributor = _grant_caps(
        user_factory(username="need_contrib", unit=unit),
        [
            _cap(CapabilityCode.PLANNING_CONTRIBUTE, "read"),
            _cap(CapabilityCode.PLANNING_CONTRIBUTE, "create"),
            _cap(CapabilityCode.PLANNING_MANAGE, "read"),
        ],
        unit=unit,
    )
    # Contributor can read portfolio products globally, yet PLANNING_CONTRIBUTE is scoped only to `unit`.
    _grant_caps(contributor, [_cap(CapabilityCode.PRODUCTS_MANAGE, "read")], unit=None)
    other_product = m.Product.objects.create(name="Other Unit Product", unit=other_unit, owner=manager)

    api = APIClient()
    api.force_authenticate(contributor)
    resp = api.post(
        "/api/v1/management/planning/needs/",
        {
            "campaign": str(campaign.pk),
            "code": "ND-XUNIT",
            "unit": str(unit.pk),
            "category": m.PlanningNeedCategory.SERVICE,
            "title": "Cross-unit product",
            "description": "Desc",
            "justification": "Just",
            "expected_outcome": "Out",
            "products": [str(other_product.pk)],
        },
        format="json",
    )
    assert resp.status_code == 403, resp.json()


def test_foundation_missing_campaign_and_plan_authority_and_legacy_cross_cycle_api(planning_case, other_unit):
    manager, approver, cycle, _, _, revision, _ = planning_case
    api = APIClient()
    api.force_authenticate(manager)

    other_cycle = _cycle(
        mode="SINGLE_PLAN", manager=manager, approver=approver, unit=other_unit, suffix="NOCAMP"
    )
    other_foundation = _foundation(other_cycle, manager)
    assert (
        api.post(f"/api/v1/management/planning/base/{other_foundation.pk}/close-campaign/").status_code == 400
    )
    assert (
        api.post(f"/api/v1/management/planning/base/{other_foundation.pk}/consolidate-campaign/").status_code
        == 400
    )

    reset_resp = api.post(
        f"/api/v1/management/planning/plans/{revision.plan_id}/authority/",
        {"body": None},
        format="json",
    )
    assert reset_resp.status_code == 200
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body_id == cycle.final_body_id

    other_plan = other_cycle.plans.first()
    other_rev = _revision(other_plan, other_foundation, manager)
    today = timezone.localdate()
    cross_legacy = api.post(
        f"/api/v1/management/planning/plans/{revision.plan_id}/record-history/",
        {
            "start_date": str(today),
            "end_date": str(today + timedelta(days=365)),
            "next_review": str(today + timedelta(days=180)),
            "presentation": "Legacy presentation",
            "introduction": "Legacy introduction",
            "reference": "RES-1",
            "decided_on": str(today),
            "opinion": "Historical record",
            "decision_evidence_url": "https://example.gov/res-1",
            "recorder": str(approver.pk),
            "strategic_plan_revision": str(other_rev.pk),
            "signed_pdf": _blank_pdf("legacy.pdf"),
        },
        format="multipart",
    )
    assert cross_legacy.status_code == 404


def test_restricted_parent_hides_alignments_and_dispositions_from_non_restricted_readers(
    planning_case, user_factory
):
    manager, _, cycle, foundation, need, revision, _ = planning_case
    m.PlanningNeed.objects.filter(pk=need.pk).update(visibility=m.PlanningVisibility.RESTRICTED)
    disposition, _ = m.PlanningNeedDisposition.objects.get_or_create(
        plan_revision=revision,
        need=need,
        defaults={
            "state": m.PlanningNeedDispositionState.INCLUDED,
            "reason": "Restricted need disposition",
        },
    )
    alignment = m.PlanningNeedAlignment.objects.filter(need=need).first()
    assert alignment is not None
    m.PlanningNeedAlignment.objects.filter(pk=alignment.pk).update(visibility=m.PlanningVisibility.INTERNAL)

    reader = _grant_caps(
        user_factory(username="plan_reader_non_rst"),
        [_cap(CapabilityCode.PLANNING_MANAGE, "read")],
        unit=None,
    )
    api = APIClient()
    api.force_authenticate(reader)

    align_ids = {
        row["id"]
        for row in api.get("/api/v1/management/planning/need-objective-alignments/").json()["results"]
    }
    disp_ids = {row["id"] for row in api.get("/api/v1/management/planning/dispositions/").json()["results"]}
    assert str(alignment.pk) not in align_ids
    assert str(disposition.pk) not in disp_ids


def test_monitoring_period_update_enforces_update_capability_when_updating_existing(
    planning_case, user_factory
):
    manager, _, cycle, _, _, revision, action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    revision.refresh_from_db()
    period = create_monitoring_periods(revision)[0]

    create_only = _grant_caps(
        user_factory(username="mon_create_only"),
        [
            _cap(CapabilityCode.PLANNING_MONITOR, "read"),
            _cap(CapabilityCode.PLANNING_MONITOR, "create"),
            _cap(CapabilityCode.PLANNING_MANAGE, "read"),
        ],
        unit=None,
    )
    m.PlanningAction.objects.filter(pk=action.pk).update(owner=create_only)
    api = APIClient()
    api.force_authenticate(create_only)
    url = f"/api/v1/management/planning/monitoring/{period.pk}/update-action/"
    first = api.post(
        url,
        {
            "action": str(action.pk),
            "status": m.PlanningActionStatus.ACTIVE,
            "progress_percent": 25,
            "narrative": "Initial update",
        },
        format="json",
    )
    assert first.status_code == 200, first.json()

    second = api.post(
        url,
        {
            "action": str(action.pk),
            "status": m.PlanningActionStatus.ACTIVE,
            "progress_percent": 50,
            "narrative": "Attempted overwrite",
        },
        format="json",
    )
    assert second.status_code == 403


def test_governance_decision_blocks_closed_edits_and_deletes_in_api_and_web(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = m.GovernanceBody.objects.create(code="CIT-DEC", name="Committee", unit=unit)
    decision = m.GovernanceDecision.objects.create(
        reference="DEC-HARD-1",
        title="Adopt policy",
        decision="Adopt policy summary",
        rationale="Required",
        unit=unit,
        owner=manager,
        decision_body=body,
        decided_on=timezone.localdate(),
    )
    implement_decision(decision, manager, evidence_url="https://example.gov/evidence")

    api = APIClient()
    api.force_authenticate(manager)
    assert (
        api.patch(
            f"/api/v1/governance/decisions/{decision.pk}/",
            {"title": "Tampered"},
            format="json",
        ).status_code
        == 403
    )
    assert api.delete(f"/api/v1/governance/decisions/{decision.pk}/").status_code == 403

    client.force_login(manager)
    assert client.get(reverse("management:decision-edit", args=[decision.pk])).status_code == 403

    decision2 = m.GovernanceDecision.objects.create(
        reference="DEC-HARD-2",
        title="Cancel policy",
        decision="Cancel policy summary",
        rationale="Required",
        unit=unit,
        owner=manager,
        decision_body=body,
        decided_on=timezone.localdate(),
    )
    cancel_decision(decision2, manager, reason="Superseded")
    assert api.delete(f"/api/v1/governance/decisions/{decision2.pk}/").status_code == 403


def test_planning_need_edit_preserves_locked_server_fields_under_concurrent_return(
    client, planning_case, monkeypatch
):
    manager, approver, _, foundation, need, _, _ = planning_case
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(
        state=m.PlanningNeedCampaignState.OPEN
    )
    m.PlanningNeed.objects.filter(pk=need.pk).update(
        state=m.PlanningNeedState.DRAFT,
        requester=manager,
        submitted_at=None,
        decided_by=None,
        decided_at=None,
        decision_reason="",
    )
    need.refresh_from_db()

    # Simulate a concurrent submit + return happening after the view loaded `need` and before select_for_update.
    original_lock = m.PlanningNeed.objects.select_for_update
    submitted_ts = timezone.now() - timedelta(minutes=5)
    decided_ts = timezone.now() - timedelta(minutes=1)

    def _simulate_concurrent_return(*args, **kwargs):
        m.PlanningNeed.objects.filter(pk=need.pk).update(
            state=m.PlanningNeedState.RETURNED,
            submitted_at=submitted_ts,
            decided_by=approver,
            decided_at=decided_ts,
            decision_reason="Clarify scope before resubmission.",
        )
        return original_lock(*args, **kwargs)

    monkeypatch.setattr(m.PlanningNeed.objects, "select_for_update", _simulate_concurrent_return)
    client.force_login(manager)
    resp = client.post(
        reverse("management:planning-need-edit", args=[need.campaign_id, need.pk]),
        {
            "code": need.code,
            "unit": str(need.unit_id),
            "category": need.category,
            "title": "Updated need title",
            "description": need.description,
            "justification": need.justification,
            "expected_outcome": need.expected_outcome,
            "visibility": need.visibility,
        },
    )
    assert resp.status_code == 302
    need.refresh_from_db()
    assert need.title == "Updated need title"
    assert need.state == m.PlanningNeedState.RETURNED
    assert need.submitted_at == submitted_ts
    assert need.decided_by_id == approver.pk
    assert need.decided_at == decided_ts
    assert need.decision_reason == "Clarify scope before resubmission."
