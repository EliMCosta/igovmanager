from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.models import OperationalEvent, ProcessExecution
from governance.services import process_execution as monitoring
from tests.support.planning_value import english_messages as english_messages
from tests.support.planning_value import investment, procurement
from tests.support.planning_workspace import planning_case as _planning_case
from tests.support.portfolio import grant

pytestmark = pytest.mark.django_db
planning_case = _planning_case


def _counted(process_key, **filters):
    rows = OperationalEvent.objects.filter(process_key=process_key, **filters)
    return Counter(rows.values_list("task_key", "unit_id"))


def test_demand_runs_until_withdrawn_and_reopens_as_a_new_case_hidden_when_restricted(unit, user_factory):
    from governance.services import planning_value as value
    from tests.support.planning_value import demand

    owner, colleague = user_factory(role=None), user_factory(role=None)
    for actor in (owner, colleague):
        grant(actor, unit, "governance.planning")
    item = demand(owner, unit)
    secret = demand(owner, unit, title="Restricted demand", visibility="RESTRICTED")
    value.transition_demand(owner, item, "WITHDRAWN", "No longer applicable")
    value.transition_demand(owner, item, "OPEN", "New circumstances")
    # An approved plan marks its demands planned with the same audited save.
    m.PlanningDemand.objects.filter(pk=item.pk).update(state="PLANNED")
    value.transition_demand(owner, item, "OPEN", "Scope changed before delivery")

    first, second = ProcessExecution.objects.filter(subject_id=str(item.pk)).order_by("cycle")
    assert (first.process_key, first.state, first.path, first.unit_id) == (
        "demand-solutions",
        "CANCELLED",
        "status",
        unit.pk,
    )
    assert (second.state, second.predecessor_id, second.rework_count) == ("RUNNING", first.pk, 1)
    assert list(second.occurrences.values_list("activity", "responsible_id")) == [
        ("triage", owner.pk),
        ("execute", owner.pk),
        ("triage", owner.pk),
    ]
    readable = {
        str(row)
        for row in monitoring.executions(colleague, "demand-solutions").values_list("subject_id", flat=True)
    }
    assert readable == {str(item.pk)}
    assert monitoring.executions(owner, "demand-solutions").filter(subject_id=str(secret.pk)).exists()


def test_planning_assurance_counts_assessments_allocations_and_gates(planning_case):
    from governance.services import planning_assurance as assurance
    from governance.services import planning_value as value

    manager, *_, need, revision, _ = planning_case
    before = _counted("planning-assurance")
    _, assessment, *_ = investment(planning_case)
    selected = procurement(planning_case, assessment)
    value.save_record(manager, selected, {"state": "SELECTION"})
    wrong = procurement(planning_case, assessment, amount=1)
    assurance.delete_allocation(manager, wrong.allocations.get())

    counted = _counted("planning-assurance") - before
    unit_id = need.unit_id
    assert counted == {
        ("planning-assurance-assess-1", unit_id): 2,  # prepared, then revised for the investment
        ("planning-assurance-complete-1", unit_id): 2,
        ("planning-assurance-validate-1", revision.plan.unit_id): 1,
        ("planning-assurance-allocate-1", unit_id): 2,
        ("planning-assurance-allocate-2", unit_id): 1,
        ("planning-assurance-authorize-1", unit_id): 1,
    }


def test_portfolio_and_program_operations_are_counted_per_task_within_scope(unit, other_unit, user_factory):
    from work.ppm_services import associate, dissociate, publish_report, save_group, transition_group

    manager, outsider = user_factory(role=None), user_factory(role=None)
    resources = ("portfolio.programs", "portfolio.management_portfolios")
    grant(manager, unit, *resources)
    grant(outsider, other_unit, *resources)
    today = timezone.localdate()
    values = {
        "title": "Digital services",
        "description": "Description",
        "objective": "Objective",
        "planned_start": today,
        "planned_end": today + timedelta(days=90),
    }
    program = save_group(actor=manager, kind="program", values={**values, "code": "MON-G1"})
    portfolio = save_group(actor=manager, kind="portfolio", values={**values, "code": "MON-F1"})
    save_group(actor=outsider, kind="program", values={**values, "code": "MON-G2"})
    membership = associate(actor=manager, parent=portfolio, child=program)
    publish_report(actor=manager, subject=program, comment="On schedule", health="ON_TRACK")
    for status in ("ACTIVE", "PAUSED", "ACTIVE", "COMPLETED"):
        program = transition_group(actor=manager, group=program, target_status=status, justification="Reason")
    transition_group(actor=manager, group=program, target_status="ACTIVE", justification="New scope")
    transition_group(actor=manager, group=program, target_status="CANCELLED", justification="Stopped")
    dissociate(actor=manager, membership=membership)

    assert _counted("portfolio-programs") == {
        ("portfolio-programs-scope-1", unit.pk): 2,
        ("portfolio-programs-scope-1", other_unit.pk): 1,
        ("portfolio-programs-associate-1", portfolio.unit_id): 1,
        ("portfolio-programs-associate-2", portfolio.unit_id): 1,
        ("portfolio-programs-report-1", unit.pk): 1,
        ("portfolio-programs-status-1", unit.pk): 3,
        ("portfolio-programs-status-2", unit.pk): 1,
        ("portfolio-programs-status-4", unit.pk): 1,
        ("portfolio-programs-status-3", unit.pk): 1,
    }
    assert monitoring.operations(manager, "portfolio-programs").count() == 11  # not the other unit's program


@pytest.fixture
def finance(unit, other_unit):
    supplier = m.Supplier.objects.create(legal_name="Ledger supplier")
    contract = m.Contract.objects.create(
        number="MON-1", year=2026, object="Service", supplier=supplier, unit=unit
    )
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=timezone.localdate().year,
        unit=other_unit,
        code="ADM-01",
        name="Administration",
        initial_amount=Decimal("1000"),
    )
    return supplier, contract, appropriation


def test_ledger_entries_are_counted_by_type_under_the_payee_unit(finance, unit, other_unit, user_factory):
    from governance.services.exports import request_export

    supplier, contract, appropriation = finance
    today = timezone.localdate()
    dated = {"occurred_on": today, "fiscal_year": today.year}
    commitment = m.FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE-1",
        **dated,
    )
    m.FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="ADJUSTMENT",
        amount=Decimal("-5"),
        reference="AJ-1",
        **dated,
    )
    m.FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="REVERSAL",
        reversal_of=commitment,
        amount=Decimal("10"),
        reference="RV-1",
        **dated,
    )
    m.FinancialEntry.objects.create(
        supplier=supplier,
        appropriation=appropriation,
        description="Licences",
        entry_type="COMMITMENT",
        amount=Decimal("20"),
        reference="OB-1",
        **dated,
    )
    commitment.notes = "Process number corrected"
    commitment.save()
    request_export(actor=user_factory(role=Role.BUDGET_MANAGER), format="CSV", resource="FINANCIAL_ENTRIES")

    assert _counted("financial-ledger") == {
        ("financial-ledger-commit-commit", unit.pk): 1,
        ("financial-ledger-commit-adjust", unit.pk): 1,
        ("financial-ledger-reverse-reverse", unit.pk): 1,
        ("financial-ledger-commit-commit", other_unit.pk): 1,
        ("financial-ledger-edit-edit", unit.pk): 1,
        ("financial-ledger-export-export", None): 1,
    }


def test_forecasts_and_projection_exports_are_counted(finance, client, unit, other_unit, user_factory):
    supplier, contract, appropriation = finance
    month = timezone.localdate().replace(day=1)
    forecast = m.FinancialForecast.objects.create(period=month, amount=Decimal("50"), contract=contract)
    forecast.amount = Decimal("60")
    forecast.save()
    forecast.delete()
    m.FinancialForecast.objects.create(
        period=month,
        amount=Decimal("30"),
        appropriation=appropriation,
        supplier=supplier,
        description="Licences",
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER))
    assert client.get(reverse("management:finance-export-projection"), {"basis": "cash"}).status_code == 200

    assert _counted("financial-reporting") == {
        ("financial-reporting-forecast-forecast", unit.pk): 2,
        ("financial-reporting-forecast-remove", unit.pk): 1,
        ("financial-reporting-forecast-forecast", other_unit.pk): 1,
        ("financial-reporting-review-export", None): 1,
    }
