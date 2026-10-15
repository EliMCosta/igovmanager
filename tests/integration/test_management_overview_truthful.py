"""The Management overview counts what the lists it links to show (PLAN-10/11/12, IND-08, FIN-03/05)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, Role, RoleAssignment
from governance import models as m
from governance.services import finance
from governance.services import planning_value as value
from governance.services.planning import create_monitoring_periods, schedule_planning_alerts
from tests.support.client import institutional_url
from tests.support.contract_integrity import financial_entry
from tests.support.governance_oversight import reference
from tests.support.pdca import _executive_metrics
from tests.support.planning_helpers import plan_execution
from tests.support.planning_value import demand
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db

OVERVIEW = "management:management-overview"


def _kpi(response, label):
    return next(item for item in response.context["kpis"] if item["label"] == label)


def _count(response):
    return response.context["page" if "page" in response.context else "page_obj"].paginator.count


def _approved(planning_case):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="APPROVED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state="APPROVED", next_review=timezone.localdate() + timedelta(days=400)
    )
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    revision.refresh_from_db()
    return manager, cycle, revision


def test_overdue_follow_up_puts_the_cycle_in_attention_priorities_and_alerts(planning_case, client):
    _overdue_follow_up(planning_case, client)


@pytest.mark.postgres
def test_overdue_follow_up_queries_on_postgres(planning_case, client):
    _overdue_follow_up(planning_case, client)


def _overdue_follow_up(planning_case, client):
    manager, cycle, revision = _approved(planning_case)
    today = timezone.localdate()
    periods = create_monitoring_periods(revision)
    m.PlanningMonitoringPeriod.objects.filter(plan_revision=revision).update(
        due_date=today + timedelta(days=60)
    )
    client.force_login(manager)
    metric = _executive_metrics(client.get(institutional_url(reverse(OVERVIEW))))["Cycles needing attention"]
    assert metric["value"] == 0

    late = periods[0]
    m.PlanningMonitoringPeriod.objects.filter(pk=late.pk).update(
        due_date=today - timedelta(days=1), state="OPEN"
    )
    response = client.get(institutional_url(reverse(OVERVIEW)))
    metric = _executive_metrics(response)["Cycles needing attention"]
    assert metric["value"] == 1 == _count(client.get(institutional_url(metric["url"])))
    late_url = reverse("management:planning-monitoring-detail", args=[late.pk])
    assert [item for item in response.context["priorities"] if item["url"] == late_url]

    schedule_planning_alerts()
    schedule_planning_alerts()
    assert (
        Notification.objects.filter(dedup_key__startswith=f"planning-period-overdue:{late.pk}:").count() == 1
    )


def test_triage_kpi_matches_its_list_and_adoption_settles_triage(planning_case, client):
    manager, _, _, foundation, original, _, _ = planning_case
    demand(manager, original.unit, title="Waiting demand")
    adopted = demand(manager, original.unit, title="Adopted demand")
    planned = demand(manager, original.unit, title="Planned demand")
    m.PlanningDemand.objects.filter(pk=planned.pk).update(state="PLANNED")
    m.PlanningNeedCampaign.objects.filter(foundation=foundation).update(state="OPEN")
    value.adopt_demand(manager, adopted, foundation.need_campaign, "ADOPTED-NEED")
    adopted.refresh_from_db()
    assert adopted.triage == "PLANNING"

    client.force_login(manager)
    metric = _executive_metrics(client.get(reverse(OVERVIEW)))["Demands awaiting triage"]
    listing = client.get(metric["url"])
    titles = {row.title for row in listing.context["page_obj"]}
    assert metric["value"] == _count(listing)
    assert "Waiting demand" in titles
    assert not titles & {"Adopted demand", "Planned demand"}


def _indicator(unit, owner, code, *, active=True):
    return m.PerformanceIndicator.objects.create(
        code=code,
        name=f"Indicator {code}",
        description="Measured monthly.",
        unit=unit,
        owner=owner,
        service=m.Service.objects.create(
            name=f"Service {code}", description="Operation", service_type="TECHNICAL", unit=unit
        ),
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(m.ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=m.IndicatorDirection.AT_LEAST,
        target_value=Decimal("99"),
        periodicity=m.IndicatorPeriodicity.MONTHLY,
        calculation_method="Available hours divided by planned hours.",
        active=active,
    )


def test_indicators_without_measurement_match_their_list(planning_case, client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _indicator(unit, manager, "IND-NEW")
    _indicator(unit, manager, "IND-OLD", active=False)
    client.force_login(manager)
    response = client.get(reverse(OVERVIEW))
    segments = response.context["charts"]["indicators"]["segments"]
    [no_data] = [item for item in segments if item["key"] == "NO_DATA"]
    kpi = _kpi(response, "Indicators needing attention")
    assert kpi["detail"] == f"{no_data['count']} without approved measurement"
    # Its tone flags the indicators without a measurement, so a zero keeps its figure.
    assert (kpi["value"], kpi["tone"], kpi["nothing_pending"]) == (0, "attention", False)
    for url in (kpi["detail_url"], no_data["url"]):
        listed = client.get(url).context["page"]
        assert listed.paginator.count == no_data["count"]
    codes = {item.code: item.unit_id for item in listed}
    # Organizational indicators (no unit, from planning_case) are listed and counted; inactive ones are not.
    assert "IND-NEW" in codes and "IND-OLD" not in codes and None in codes.values()


def _continuity_plan(unit, owner, code, *, status="APPROVED", outcomes=()):
    plan = m.ContinuityPlan.objects.create(
        code=code,
        title=f"Continuity {code}",
        unit=unit,
        service=m.Service.objects.create(
            name=f"Service {code}", description="Operation", service_type="TECHNICAL", unit=unit
        ),
        owner=owner,
        strategy=reference(m.ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Outage",
        recovery_procedure="Restore",
        communication_plan="Communicate",
        next_review=timezone.localdate() + timedelta(days=300),
    )
    m.ContinuityPlan.objects.filter(pk=plan.pk).update(status=status)
    plan_execution(continuity=plan)
    for days_ago, outcome in outcomes:
        occurred = timezone.localdate() - timedelta(days=days_ago)
        m.ContinuityExercise.objects.create(
            plan=plan,
            scheduled_for=occurred,
            occurred_on=occurred,
            exercise_type=reference(m.ReferenceValueKind.EXERCISE_TYPE, "TABLETOP"),
            led_by=owner,
            outcome=outcome,
        )
    return plan


def _continuity_cases(unit, owner):
    _continuity_plan(unit, owner, "CP-SHORT", outcomes=[(20, "SUCCESS"), (10, "PARTIAL")])
    _continuity_plan(unit, owner, "CP-RETURNED", status="RETURNED")
    _continuity_plan(unit, owner, "CP-RECOVERED", outcomes=[(20, "FAILED"), (10, "SUCCESS")])
    _continuity_plan(unit, owner, "CP-FINE", outcomes=[(10, "SUCCESS")])


def _continuity_kpi(client):
    kpi = _kpi(client.get(reverse(OVERVIEW)), "Continuity plans needing attention")
    listing = client.get(kpi["value_url"])
    return kpi, {plan.code for plan in listing.context["page"]}


def test_continuity_attention_counts_returned_plans_and_short_exercises_as_listed(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _continuity_cases(unit, manager)
    client.force_login(manager)
    kpi, listed = _continuity_kpi(client)
    assert listed == {"CP-SHORT", "CP-RETURNED"}
    assert kpi["value"] == len(listed)


def test_a_returned_plan_alone_needs_attention_without_counting_as_active(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _continuity_plan(unit, manager, "CP-RETURNED", status="RETURNED")
    client.force_login(manager)
    kpi, listed = _continuity_kpi(client)
    assert listed == {"CP-RETURNED"} and kpi["value"] == 1
    assert kpi["detail"] == "0 active plans"
    assert _count(client.get(kpi["detail_url"])) == 0
    [row] = [
        item
        for item in client.get(reverse(OVERVIEW)).context["priorities"]
        if item["title"].startswith("CP-")
    ]
    assert row["state"] == "Returned"


def test_reader_sees_indicator_and_continuity_kpis_matching_their_lists(
    planning_case, client, unit, user_factory
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    _indicator(unit, manager, "IND-NEW")
    _continuity_cases(unit, manager)
    client.force_login(reader)
    response = client.get(reverse(OVERVIEW))
    kpi = _kpi(response, "Indicators needing attention")
    [no_data] = [
        item for item in response.context["charts"]["indicators"]["segments"] if item["key"] == "NO_DATA"
    ]
    assert no_data["count"] >= 1
    assert kpi["detail"] == f"{no_data['count']} without approved measurement"
    for url in (kpi["detail_url"], no_data["url"]):
        assert _count(client.get(url)) == no_data["count"]
    kpi, listed = _continuity_kpi(client)
    assert listed == {"CP-SHORT", "CP-RETURNED"} and kpi["value"] == 2


@pytest.mark.postgres
def test_continuity_attention_aggregate_on_postgres(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    _continuity_cases(unit, manager)
    client.force_login(manager)
    kpi, listed = _continuity_kpi(client)
    assert kpi["value"] == len(listed) == 2


def test_finance_alerts_join_the_management_priorities(client, unit, user_factory, monkeypatch):
    monkeypatch.setattr(finance, "current_month", lambda: date(timezone.localdate().year, 6, 1))
    year = timezone.localdate().year
    supplier = m.Supplier.objects.create(legal_name="Supplier FIN")
    contract = m.Contract.objects.create(
        number="FIN-1", year=year, object="Service", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(year, 6, 1),
        end_date=date(year, 6, 30),
        value=Decimal("300"),
    )
    financial_entry(contract, "COMMITMENT", "1000", "NE-1", occurred_on=date(year, 1, 10))
    financial_entry(contract, "SETTLEMENT", "200", "NL-1", occurred_on=date(year, 1, 20))
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.get(reverse(OVERVIEW))
    kpi = _kpi(response, "Budget and finance alerts")
    assert kpi["value"] == len(client.get(kpi["value_url"]).context["alerts"]) == 1
    [alert] = [item for item in response.context["priorities"] if item["domain_key"] == "finance"]
    assert alert["url"] == reverse("management:contract-detail", args=[contract.pk])
    portfolio = client.get(reverse("management:portfolio-overview"))
    assert not [item for item in portfolio.context["priorities"] if item["domain_key"] == "finance"]


def test_finance_priority_opens_the_ledger_for_who_cannot_read_the_contract(client, unit, user_factory):
    year = timezone.localdate().year
    supplier = m.Supplier.objects.create(legal_name="Supplier FIN")
    contract = m.Contract.objects.create(
        number="FIN-2", year=year, object="Service", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(year, 1, 1),
        end_date=date(year, 12, 31),
        value=Decimal("1200"),
    )
    from core.models import AccessRole, Capability

    budget = user_factory(role=None)  # budget only: no contract reading
    role = AccessRole.objects.create(code="BUDGET_ONLY", name="Budget only")
    role.capabilities.add(*Capability.objects.filter(code__startswith="governance.budget."))
    RoleAssignment.objects.create(user=budget, role=role, unit=unit)
    client.force_login(budget)
    response = client.get(reverse(OVERVIEW))
    [alert] = [item for item in response.context["priorities"] if item["domain_key"] == "finance"]
    assert alert["url"] == reverse("management:finance-entry-list") + f"?q=FIN-2&year={year}"
    assert client.get(alert["url"]).status_code == 200


def test_execution_panel_shows_the_ledger_commitments_of_finance(planning_case, client, unit):
    manager, cycle, revision = _approved(planning_case)
    period = create_monitoring_periods(revision)[0]
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    year = timezone.localdate().year
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=year, unit=unit, code="IT-01", name="IT services", initial_amount=Decimal("1000")
    )
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    m.FinancialEntry.objects.create(
        supplier=supplier,
        appropriation=appropriation,
        description="Software subscription",
        entry_type="COMMITMENT",
        amount=Decimal("250"),
        reference="NE-9",
        occurred_on=timezone.localdate(),
        fiscal_year=year,
    )
    client.force_login(manager)
    response = client.get(reverse(OVERVIEW))
    panel = response.context["planning_execution"]
    assert "Executed as reported in follow-up" in response.content.decode()
    assert "Committed in the ledger:" in response.content.decode()
    assert panel["ledger_committed"] == Decimal("250")
    assert panel["ledger_committed"] == client.get(panel["finance_url"]).context["totals"]["committed"]


def test_improvement_redirect_keeps_the_period(planning_case, client, unit, user_factory):
    manager, cycle, revision = _approved(planning_case)
    action = planning_case[6]
    period = create_monitoring_periods(revision)[0]
    review = m.PlanningManagementReview.objects.create(
        period=period, action=action, analysis="Follow-up", updated_by=manager
    )
    client.force_login(manager)
    url = reverse("management:planning-improvement-create", args=[revision.pk, review.pk])
    response = client.post(
        url,
        {
            "description": "Fix it",
            "owner": user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit).pk,
            "due_date": timezone.localdate() + timedelta(days=9),
        },
    )
    assert response.status_code == 302
    assert f"?period={period.pk}" in response["Location"]
