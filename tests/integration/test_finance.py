from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance import models as m
from governance.services import finance, finance_imports
from tests.support.contract_integrity import financial_entry, month_period
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()
YEAR = TODAY.year


def _appropriation(unit, code="IT-01", amount="1000", **kwargs):
    return m.BudgetAppropriation.objects.create(
        fiscal_year=kwargs.pop("fiscal_year", YEAR),
        unit=unit,
        code=code,
        name="IT services",
        initial_amount=Decimal(amount),
        **kwargs,
    )


def _movement(appropriation, kind, amount, target=None, reference="M-1"):
    return m.BudgetMovement.objects.create(
        appropriation=appropriation,
        kind=kind,
        target=target,
        amount=Decimal(amount),
        occurred_on=TODAY,
        reference=reference,
        reason="Budget act",
    )


def _direct(supplier, appropriation, entry_type, amount, reference, **kwargs):
    return m.FinancialEntry.objects.create(
        supplier=supplier,
        appropriation=appropriation,
        description=kwargs.pop("description", "Software subscription"),
        entry_type=entry_type,
        amount=Decimal(amount),
        reference=reference,
        occurred_on=kwargs.pop("occurred_on", TODAY),
        fiscal_year=kwargs.pop("fiscal_year", YEAR),
        **kwargs,
    )


def _contract(unit, *, value="12000", start=date(YEAR, 1, 1), end=date(YEAR, 12, 31), number="FIN-1"):
    supplier = m.Supplier.objects.create(legal_name=f"Supplier {number}")
    contract = m.Contract.objects.create(
        number=number, year=YEAR, object="Service", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=start,
        end_date=end,
        value=Decimal(value),
    )
    contract.refresh_from_db()
    return contract


def test_movements_change_authorized_credit_and_are_recorded_once(unit):
    appropriation = _appropriation(unit)
    other = _appropriation(unit, code="IT-02", amount="0")
    _movement(appropriation, m.MovementKind.SUPPLEMENT, "500")
    _movement(appropriation, m.MovementKind.REDUCTION, "200", reference="M-2")
    transfer = _movement(appropriation, m.MovementKind.TRANSFER, "300", target=other, reference="M-3")
    assert (appropriation.authorized(), other.authorized()) == (Decimal("1000"), Decimal("300"))
    assert transfer.signed_amount(other) == Decimal("300")

    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    _direct(supplier, appropriation, "COMMITMENT", "900", "NE-1")
    with pytest.raises(ValidationError, match="below what is committed"):
        _movement(appropriation, m.MovementKind.REDUCTION, "101", reference="M-4")
    with pytest.raises(ValidationError, match="different appropriation"):
        _movement(appropriation, m.MovementKind.TRANSFER, "1", target=appropriation, reference="M-5")
    with pytest.raises(ValidationError, match="cannot be changed"):
        transfer.save()
    with pytest.raises(ValidationError, match="cannot be deleted"):
        transfer.delete()

    [row] = finance.appropriation_rows([appropriation])
    assert (row["movements"], row["authorized"], row["committed"], row["available"]) == (
        Decimal("0"),
        Decimal("1000"),
        Decimal("900"),
        Decimal("100"),
    )


def test_commitments_consume_the_appropriation(unit):
    appropriation = _appropriation(unit)
    contract = _contract(unit)
    financial_entry(contract, "COMMITMENT", "800", "NE-1", appropriation=appropriation)
    with pytest.raises(ValidationError, match="available credit of the appropriation"):
        financial_entry(contract, "COMMITMENT", "200.01", "NE-2", appropriation=appropriation)
    with pytest.raises(ValidationError, match="fiscal year"):
        financial_entry(
            contract, "COMMITMENT", "1", "NE-3", appropriation=appropriation, fiscal_year=YEAR + 1
        )
    with pytest.raises(ValidationError, match="supplier from the contract"):
        financial_entry(contract, "COMMITMENT", "1", "NE-4", supplier=contract.supplier)


def test_plan_budget_items_impose_their_appropriation_and_limit_plans(planning_case, unit):
    *_, revision, action = planning_case
    item = revision.planningbudgetitems.get()
    appropriation = _appropriation(unit, fiscal_year=item.fiscal_year, amount=str(item.planned_amount - 1))
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    assert any("exceed appropriation IT-01" in issue for issue in finance.appropriation_issues(revision))

    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    other = _appropriation(unit, code="IT-02", fiscal_year=item.fiscal_year)
    with pytest.raises(ValidationError, match="charges another appropriation"):
        _direct(supplier, other, "COMMITMENT", "10", "NE-X", budget_item=item, fiscal_year=item.fiscal_year)
    entry = m.FinancialEntry.objects.create(
        supplier=supplier,
        description="Licences",
        budget_item=item,
        entry_type="COMMITMENT",
        amount=Decimal("10"),
        reference="NE-ITEM",
        occurred_on=TODAY,
        fiscal_year=item.fiscal_year,
    )
    assert entry.appropriation == appropriation
    assert finance.appropriation_rows([appropriation])[0]["planned"] == item.planned_amount

    strategic = m.PlanningBudgetItem(
        plan_revision=revision, fiscal_year=item.fiscal_year, appropriation=appropriation
    )
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    revision.plan.refresh_from_db()
    with pytest.raises(ValidationError, match="tactical plan"):
        strategic.clean()


def test_direct_expenses_follow_the_ledger_rules(unit):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    with pytest.raises(ValidationError, match="Describe the expense"):
        _direct(supplier, appropriation, "COMMITMENT", "100", "NE-0", description="")
    commitment = _direct(supplier, appropriation, "COMMITMENT", "100", "NE-1")
    with pytest.raises(ValidationError, match="committed"):
        _direct(supplier, appropriation, "SETTLEMENT", "120", "NL-1")
    _direct(supplier, appropriation, "SETTLEMENT", "100", "NL-1")
    with pytest.raises(ValidationError, match="recognized"):
        _direct(supplier, appropriation, "PAYMENT", "101", "OB-1")
    _direct(supplier, appropriation, "PAYMENT", "60", "OB-1")
    with pytest.raises(ValidationError):
        _direct(supplier, appropriation, "COMMITMENT", "1", "NE-1")  # same supplier, type and reference
    with pytest.raises(ValidationError, match="choose a contract"):
        _direct(supplier, appropriation, "ADJUSTMENT", "1", "ADJ-1")
    contract = _contract(unit)
    with pytest.raises(ValidationError, match="belong to this contract"):
        financial_entry(contract, "REVERSAL", "1", "EST-1", reversal_of=commitment)
    reversal = m.FinancialEntry.objects.create(
        entry_type="REVERSAL",
        reversal_of=m.FinancialEntry.objects.get(reference="OB-1"),
        amount=Decimal("10"),
        reference="EST-OB",
        occurred_on=TODAY,
        fiscal_year=YEAR,
    )
    assert (reversal.supplier, reversal.appropriation) == (supplier, appropriation)
    assert finance.appropriation_rows([appropriation])[0]["paid"] == Decimal("50")


def test_ledger_is_scoped_by_contract_or_appropriation_unit(unit, other_unit, user_factory, client):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    _direct(supplier, appropriation, "COMMITMENT", "100", "NE-SCOPED")
    outsider = user_factory(role=Role.BUDGET_MANAGER, unit=other_unit)
    insider = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    assert not finance.entries_for(outsider).exists()
    assert finance.entries_for(insider).count() == 1
    client.force_login(outsider)
    assert "NE-SCOPED" not in client.get(reverse("management:finance-entry-list")).content.decode()
    assert client.get("/api/v1/management/finance/direct-entries/").json()["count"] == 0
    client.force_login(insider)
    assert "NE-SCOPED" in client.get(reverse("management:finance-entry-list")).content.decode()
    response = client.post(
        "/api/v1/management/finance/direct-entries/",
        {
            "supplier": str(supplier.pk),
            "appropriation": str(appropriation.pk),
            "description": "Cloud credits",
            "entry_type": "COMMITMENT",
            "reference": "NE-API",
            "occurred_on": TODAY.isoformat(),
            "amount": "50",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content


def test_api_entries_cannot_charge_another_units_budget(unit, other_unit, user_factory, client):
    theirs = _appropriation(other_unit, code="OTHER-01")
    supplier = m.Supplier.objects.create(legal_name="Their supplier")
    their_commitment = _direct(supplier, theirs, "COMMITMENT", "100", "NE-THEIRS")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    # A reversal is scoped on the original's appropriation, not the one sent.
    response = client.post(
        "/api/v1/management/finance/direct-entries/",
        {
            "supplier": str(supplier.pk),
            "appropriation": str(_appropriation(unit).pk),
            "description": "Cancel",
            "entry_type": "REVERSAL",
            "reversal_of": str(their_commitment.pk),
            "reference": "EST-THEIRS",
            "occurred_on": TODAY.isoformat(),
            "amount": "100",
        },
        content_type="application/json",
    )
    assert response.status_code == 403, response.content
    response = client.post(
        "/api/v1/portfolio/financial-entries/",
        {
            "contract": str(_contract(unit).pk),
            "appropriation": str(theirs.pk),
            "entry_type": "COMMITMENT",
            "reference": "NE-CROSS",
            "occurred_on": TODAY.isoformat(),
            "amount": "50",
        },
        content_type="application/json",
    )
    assert "appropriation" in response.json()["error"]["detail"], response.content
    assert not their_commitment.reversals.exists()
    assert theirs.committed() == Decimal("100")


def test_settlement_from_monitoring_records_its_accrual_month(unit, user_factory):
    contract = _contract(unit)
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    start = date(YEAR, 3, 1)
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(start),
        prepared_by=owner,
        summary="March delivery",
        gross_amount=Decimal("1000"),
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    financial_entry(contract, "COMMITMENT", "5000", "NE-1")
    with pytest.raises(ValidationError, match="approved monitoring"):
        financial_entry(contract, "SETTLEMENT", "100", "NL-0", performance_review=review)
    m.ContractPerformanceReview.objects.filter(pk=review.pk).update(state="APPROVED", approved_by=owner)
    review.refresh_from_db()
    settlement = financial_entry(contract, "SETTLEMENT", "600", "NL-1", performance_review=review)
    assert settlement.accrual_period == start
    with pytest.raises(ValidationError, match="monitoring accepted"):
        financial_entry(contract, "SETTLEMENT", "400.01", "NL-2", performance_review=review)
    payment = financial_entry(contract, "PAYMENT", "10", "OB-1", accrual_period=start)
    assert payment.accrual_period is None


def test_accrual_projection_prefers_actuals_then_adjustments_then_the_rate(unit, user_factory):
    contract = _contract(unit)
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    financial_entry(contract, "COMMITMENT", "12000", "NE-1")
    financial_entry(contract, "SETTLEMENT", "900", "NL-FEB", accrual_period=date(YEAR, 2, 1))
    m.FinancialForecast.objects.create(contract=contract, period=date(YEAR, 3, 15), amount=Decimal("500"))
    [row] = [row for row in finance.accrual_rows(reader, YEAR) if row["group"] == "contract"]
    cells = row["cells"]
    assert (cells[0]["kind"], cells[0]["value"]) == ("generated", Decimal("1000"))
    assert (cells[1]["kind"], cells[1]["value"]) == ("actual", Decimal("900"))
    assert (cells[2]["kind"], cells[2]["value"]) == ("override", Decimal("500"))
    assert cells[0]["pending"] is (date(YEAR, 1, 1) < TODAY.replace(day=1))
    data = finance.projection(reader, YEAR, finance.ACCRUAL)
    assert data["total"] == Decimal("1000") * 10 + Decimal("900") + Decimal("500")
    assert data["cumulative"][-1] == data["total"]


def test_a_contract_charged_to_two_appropriations_adds_both_up(unit, user_factory):
    contract = _contract(unit, start=date(YEAR - 1, 1, 1))
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    month = date(YEAR - 1, 6, 1)
    for code in ("IT-01", "IT-02"):
        charge = {
            "appropriation": _appropriation(unit, code=code, fiscal_year=YEAR - 1),
            "fiscal_year": YEAR - 1,
        }
        for entry_type in ("COMMITMENT", "SETTLEMENT", "PAYMENT"):
            financial_entry(contract, entry_type, "100", f"{entry_type}-{code}", occurred_on=month, **charge)
    [row] = [row for row in finance.accrual_rows(reader, YEAR - 1) if row["group"] == "contract"]
    assert row["cells"][5]["value"] == Decimal("200")
    assert not [alert for alert in finance.alerts(reader, YEAR) if alert["kind"] == "overdue"]


def test_cash_projection_shifts_by_the_payment_term(unit, user_factory, monkeypatch):
    monkeypatch.setattr(finance, "current_month", lambda: date(YEAR, 6, 1))
    contract = _contract(unit, start=date(YEAR, 6, 1), end=date(YEAR, 6, 30), value="300")
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    financial_entry(contract, "COMMITMENT", "1000", "NE-1", occurred_on=date(YEAR, 1, 10))
    financial_entry(contract, "SETTLEMENT", "200", "NL-1", occurred_on=date(YEAR, 1, 20))
    financial_entry(contract, "PAYMENT", "50", "OB-1", occurred_on=date(YEAR, 2, 5))
    [row] = finance.cash_rows(reader, YEAR)
    values = {cell["month"].month: cell["value"] for cell in row["cells"] if cell["value"]}
    # Paid in February; 150 overdue since February moves to June; the June accrual pays in July.
    assert values == {2: Decimal("50"), 6: Decimal("150"), 7: Decimal("300")}
    assert finance.payment_month(date(YEAR, 6, 1), 30) == date(YEAR, 7, 1)
    assert [alert["kind"] for alert in finance.alerts(reader, YEAR)] == ["overdue"]


def test_carried_over_commitments_balance_the_year(unit, user_factory):
    contract = _contract(unit, start=date(YEAR - 1, 1, 1), end=date(YEAR - 1, 12, 31))
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    last = {"fiscal_year": YEAR - 1}
    commitment = financial_entry(
        contract, "COMMITMENT", "1000", "NE-1", occurred_on=date(YEAR - 1, 3, 1), **last
    )
    financial_entry(contract, "SETTLEMENT", "400", "NL-1", occurred_on=date(YEAR - 1, 11, 1), **last)
    financial_entry(contract, "PAYMENT", "100", "OB-1", occurred_on=date(YEAR - 1, 12, 1), **last)
    financial_entry(contract, "PAYMENT", "300", "OB-2", occurred_on=date(YEAR, 1, 15), **last)
    # Dated this year, the cancellation still belongs to the commitment's budget year.
    cancel = financial_entry(
        contract, "REVERSAL", "200", "CANCEL-1", occurred_on=date(YEAR, 2, 1), reversal_of=commitment
    )
    assert cancel.fiscal_year == YEAR - 1
    commitment.fiscal_year = YEAR
    with pytest.raises(ValidationError, match="fiscal year"):
        commitment.save()
    [row] = finance.carried_over(reader, YEAR)
    assert (row["opening"], row["recognized"], row["unrecognized"]) == (
        Decimal("900"),
        Decimal("300"),
        Decimal("600"),
    )
    assert (row["paid"], row["cancelled"], row["closing"]) == (Decimal("300"), Decimal("200"), Decimal("400"))


def test_pipeline_spreads_from_the_expected_start_until_awarded(planning_case):
    from tests.support.planning_value import investment, procurement

    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment, amount=60000)
    year = record.allocations.get().fiscal_year
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year, 7, 10))
    [row] = finance._pipeline_rows(manager, year)
    assert [cell["value"] for cell in row["cells"]] == [Decimal(0)] * 6 + [Decimal("10000")] * 6
    contract = _contract(record.demand.unit, number="AWARD-1")
    m.ProcurementLot.objects.filter(procurement=record).update(contract=contract)
    assert finance._pipeline_rows(manager, year) == []


def test_plan_execution_reads_the_ledger_including_direct_expenses(planning_case, unit):
    from governance.management_views.planning import _MONITORING_FORMS
    from governance.services.contracts import item_totals

    *_, revision, _action = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    appropriation = _appropriation(unit, fiscal_year=item.fiscal_year)
    _direct(
        supplier, appropriation, "COMMITMENT", "70", "NE-1", budget_item=item, fiscal_year=item.fiscal_year
    )
    _direct(
        supplier, appropriation, "SETTLEMENT", "40", "NL-1", budget_item=item, fiscal_year=item.fiscal_year
    )
    assert item_totals(item) == {"committed": Decimal("70"), "settled": Decimal("40"), "paid": Decimal("0")}
    assert "budget" not in _MONITORING_FORMS  # manual budget reports are history only


def test_csv_import_previews_then_records_all_rows(unit, user_factory):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier", tax_id="TAX-1", tax_country="US")
    contract = _contract(unit)
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;contract;supplier_tax_id;description;appropriation"
    rows = [
        f"COMMITMENT;NE-1;{TODAY};100;;TAX-1;Licences;IT-01",
        f"SETTLEMENT;NL-1;{TODAY};100;;TAX-1;Licences;IT-01",
        f"COMMITMENT;NE-2;{TODAY};50;FIN-1/{YEAR};;;",
    ]
    bad = "\n".join([header, *rows, f"PAYMENT;OB-1;{TODAY};999;;TAX-1;Licences;IT-01"]).encode()
    results = finance_imports.import_entries(actor, bad, commit=True)
    assert [bool(result["error"]) for result in results] == [False, False, False, True]
    blanks = "\n".join(
        [header, "COMMITMENT;NE-3;;10;;TAX-1;Licences;IT-01", f"COMMITMENT;NE-4;{TODAY};NaN;;TAX-1;x;IT-01"]
    )
    results = finance_imports.import_entries(actor, blanks.encode(), commit=False)
    assert ["occurred_on" in results[0]["error"], "NaN" in results[1]["error"]] == [True, True]
    assert not m.FinancialEntry.objects.exists()
    good = "\n".join([header, *rows]).encode()
    finance_imports.import_entries(actor, good, commit=False)
    assert not m.FinancialEntry.objects.exists()
    finance_imports.import_entries(actor, good, commit=True)
    assert m.FinancialEntry.objects.filter(supplier=supplier).count() == 2
    assert m.FinancialEntry.objects.get(reference="NE-2").contract == contract
    assert appropriation.committed() == Decimal("100")


def test_pages_render_for_the_budget_manager(unit, user_factory, client):
    appropriation = _appropriation(unit)
    contract = _contract(unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    for name, args in (
        ("management:finance", []),
        ("management:finance-appropriation-list", []),
        ("management:finance-appropriation-detail", [appropriation.pk]),
        ("management:finance-entry-list", []),
        ("management:finance-accrual", []),
        ("management:finance-cash", []),
        ("management:finance-carryover", []),
        ("management:finance-import", []),
        ("management:contract-detail", [contract.pk]),
    ):
        response = client.get(reverse(name, args=args))
        assert response.status_code == 200, name
    assert (
        "Monthly schedule"
        in client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    )
    workbook = client.get(reverse("management:finance-export-projection") + f"?year={YEAR}&basis=cash")
    assert workbook.status_code == 200
    from io import BytesIO

    from openpyxl import load_workbook

    sheet = load_workbook(BytesIO(workbook.content)).active
    assert [cell.value for cell in sheet[1]][2:14] == [f"{YEAR}-{month:02d}" for month in range(1, 13)]
    response = client.post(
        reverse("management:finance-forecast-create") + f"?contract={contract.pk}&period={YEAR}-05-01",
        {"period": f"{YEAR}-05", "amount": "123"},
    )
    assert response.status_code == 302
    assert m.FinancialForecast.objects.get(contract=contract).period == date(YEAR, 5, 1)


def test_month_helpers():
    assert finance.add_months(date(YEAR, 11, 1), 3) == date(YEAR + 1, 2, 1)
    assert finance.month_span(date(YEAR, 1, 20), date(YEAR, 12, 1)) == 12
    assert finance.payment_month(date(YEAR, 12, 1), 30) == date(YEAR + 1, 1, 1)
