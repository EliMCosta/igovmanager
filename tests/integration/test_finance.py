import re
from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone, translation

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance import models as m
from governance.services import finance, finance_imports
from governance.templatetags.igovmanager import record_code
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry, month_period
from tests.support.planning_workspace import charged as _charged
from tests.support.planning_workspace import planning_case as _planning_case

charged = _charged
contract_case = _contract_case
planning_case = _planning_case

pytestmark = pytest.mark.django_db

TODAY = timezone.localdate()


@pytest.fixture
def user_factory(user_factory):
    # These scenarios exercise ledger calculations and unit scope with explicitly authorized operators.
    # The absence of automatic grants is covered separately in test_financial_separation.py.
    from tests.support.financial_permissions import grant_financial_operator

    def create(**kwargs):
        user = user_factory(**kwargs)
        if kwargs.get("role") in (Role.BUDGET_MANAGER, Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR):
            grant_financial_operator(user, kwargs.get("unit"))
        return user

    return create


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
        budget_exception_reason="Explicit isolated test exception.",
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
        budget_exception_reason="Explicit isolated test exception.",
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
        budget_exception_reason="Explicit isolated test exception.",
        entry_type="REVERSAL",
        reversal_of=m.FinancialEntry.objects.get(reference="OB-1"),
        amount=Decimal("10"),
        reference="EST-OB",
        occurred_on=TODAY,
        fiscal_year=YEAR,
    )
    assert (reversal.supplier, reversal.appropriation) == (supplier, appropriation)
    assert finance.appropriation_rows([appropriation])[0]["paid"] == Decimal("50")


def test_direct_settlement_preview_leaves_the_ledger_unchanged_and_rechecks_credit(
    client, unit, user_factory
):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Preview supplier")
    _direct(supplier, appropriation, "COMMITMENT", "100", "NE-1")
    client.force_login(user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit))
    url = reverse("management:finance-entry-create")
    data = {
        "entry_type": "SETTLEMENT",
        "supplier": supplier.pk,
        "appropriation": appropriation.pk,
        "description": "Work verified",
        "reference": "NL-REVIEW",
        "amount": "70",
        "occurred_on": TODAY.isoformat(),
    }
    review = client.post(url, {**data, "financial_stage": "review"})
    assert review.status_code == 200
    assert review.context["balance"] == Decimal("100")
    assert review.context["remaining"] == Decimal("30")
    assert [entry.reference for entry in review.context["references"]] == ["NE-1"]
    assert not m.FinancialEntry.objects.filter(reference="NL-REVIEW").exists()
    _direct(supplier, appropriation, "SETTLEMENT", "40", "NL-OTHER")
    response = client.post(url, {**data, "financial_stage": "record"})
    assert "amount" in response.context["form"].errors
    assert not m.FinancialEntry.objects.filter(reference="NL-REVIEW").exists()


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
    assert client.get("/api/v1/management/finance/entries/").json()["count"] == 0
    client.force_login(insider)
    assert "NE-SCOPED" in client.get(reverse("management:finance-entry-list")).content.decode()
    response = client.post(
        "/api/v1/management/finance/entries/",
        {
            "supplier": str(supplier.pk),
            "appropriation": str(appropriation.pk),
            "description": "Cloud credits",
            "budget_exception_reason": "Explicit isolated test exception.",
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
    # A reversal of another unit's entry is not offered to the user, whatever appropriation is sent.
    response = client.post(
        "/api/v1/management/finance/entries/",
        {
            "supplier": str(supplier.pk),
            "appropriation": str(_appropriation(unit).pk),
            "description": "Cancel",
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "REVERSAL",
            "reversal_of": str(their_commitment.pk),
            "reference": "EST-THEIRS",
            "occurred_on": TODAY.isoformat(),
            "amount": "100",
        },
        content_type="application/json",
    )
    assert response.status_code == 400 and "does not exist" in response.content.decode(), response.content
    response = client.post(
        "/api/v1/portfolio/contracts/financial-entries/",
        {
            "contract": str(_contract(unit).pk),
            "appropriation": str(theirs.pk),
            "budget_exception_reason": "Explicit isolated test exception.",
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


def test_a_renewal_addendum_spreads_the_global_value_over_the_whole_term(unit):
    # 12 months at 1000, renewed for 12 more: the addendum carries the global value after it (24000).
    contract = _contract(unit, start=date(YEAR, 1, 1), end=date(YEAR, 12, 31))
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ADDENDUM",
        sequence=1,
        start_date=date(YEAR + 1, 1, 1),
        end_date=date(YEAR + 1, 12, 31),
        value=Decimal("24000"),
    )
    contract.refresh_from_db()
    cells = finance.contract_schedule(contract, YEAR, actual={}, overrides={})
    assert {cell["value"] for cell in cells} == {Decimal("1000")}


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
    with pytest.raises(ValidationError, match="linked reversal"):
        commitment.save()
    [row] = finance.carried_over(reader, YEAR)
    assert (row["opening"], row["recognized"], row["unrecognized"]) == (
        Decimal("900"),
        Decimal("300"),
        Decimal("600"),
    )
    assert (row["paid"], row["cancelled"], row["closing"]) == (Decimal("300"), Decimal("200"), Decimal("400"))


def _last_year_recognized(unit, number):
    """Last year's commitment of 1000 on an appropriation, recognized in full by November."""
    contract = _contract(unit, start=date(YEAR - 1, 1, 1), end=date(YEAR - 1, 12, 31), number=number)
    appropriation = _appropriation(unit, code=f"AP-{number}", fiscal_year=YEAR - 1)
    last = {"fiscal_year": YEAR - 1}
    financial_entry(
        contract,
        "COMMITMENT",
        "1000",
        "NE-1",
        occurred_on=date(YEAR - 1, 3, 1),
        appropriation=appropriation,
        **last,
    )
    financial_entry(contract, "SETTLEMENT", "1000", "NL-1", occurred_on=date(YEAR - 1, 11, 1), **last)
    return contract, appropriation


def test_carried_over_matches_a_contracts_executions_by_payee_not_by_appropriation(unit, user_factory):
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    contract, _ = _last_year_recognized(unit, "CO-SPLIT")
    financial_entry(
        contract, "PAYMENT", "1000", "OB-1", occurred_on=date(YEAR - 1, 12, 15), fiscal_year=YEAR - 1
    )
    assert contract.paid_amount == contract.committed_amount == Decimal("1000")
    assert finance.carried_over(reader, YEAR) == []


def test_a_blank_fiscal_year_follows_the_payees_oldest_unpaid_earlier_commitment(unit, user_factory):
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    contract, appropriation = _last_year_recognized(unit, "CO-FY")
    january = date(YEAR, 1, 15)
    payee = finance.payee_key(contract.pk, None, None)
    assert finance.default_fiscal_year(payee, january, "PAYMENT") == YEAR - 1
    # A new commitment belongs to the year of its date; what an execution charges decides its year.
    assert finance.default_fiscal_year(payee, january, "COMMITMENT") == YEAR
    this_year = _appropriation(unit, code="AP-NEW")
    assert finance.default_fiscal_year(payee, january, "SETTLEMENT", charged=this_year) == YEAR
    assert finance.default_fiscal_year(payee, january, "PAYMENT", charged=appropriation) == YEAR - 1
    other = _contract(unit, number="CO-NONE")
    assert finance.default_fiscal_year(finance.payee_key(other.pk, None, None), january, "PAYMENT") == YEAR

    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;fiscal_year;contract"
    content = f"{header};budget_exception_reason\nPAYMENT;OB-1;{january};400;;CO-FY/{YEAR};Isolated test authorization".encode()
    [result] = finance_imports.import_entries(actor, content, commit=True)
    assert not result["error"] and result["entry"].fiscal_year == YEAR - 1
    [row] = finance.carried_over(reader, YEAR)
    assert (row["opening"], row["paid"], row["closing"]) == (Decimal("1000"), Decimal("400"), Decimal("600"))


def test_a_blank_fiscal_year_takes_an_earlier_year_only_when_its_open_remainder_covers_the_entry(
    unit, user_factory, client
):
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    contract = _contract(unit, start=date(YEAR - 1, 1, 1), end=date(YEAR, 12, 31), number="CO-REM")
    last = {"fiscal_year": YEAR - 1}
    financial_entry(contract, "COMMITMENT", "1000", "NE-1", occurred_on=date(YEAR - 1, 3, 1), **last)
    financial_entry(contract, "SETTLEMENT", "600", "NL-1", occurred_on=date(YEAR - 1, 11, 1), **last)
    financial_entry(contract, "PAYMENT", "600", "OB-1", occurred_on=date(YEAR - 1, 12, 1), **last)
    january = date(YEAR, 1, 10)
    financial_entry(contract, "COMMITMENT", "500", "NE-2", occurred_on=january)
    financial_entry(contract, "SETTLEMENT", "500", "NL-2", occurred_on=january)
    client.force_login(reader)
    response = client.post(
        reverse("management:financial-create", args=[contract.pk]),
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "PAYMENT",
            "reference": "OB-2",
            "amount": "500",
            "occurred_on": date(YEAR, 1, 15).isoformat(),
        },
    )
    assert response.status_code == 302
    assert m.FinancialEntry.objects.get(reference="OB-2").fiscal_year == YEAR
    [row] = finance.carried_over(reader, YEAR)
    assert (row["opening"], row["paid"], row["closing"]) == (Decimal("400"), Decimal("0"), Decimal("400"))
    payee = finance.payee_key(contract.pk, None, None)
    # Last year recognized everything it paid; 400 of its commitment is still to recognize.
    assert finance.default_fiscal_year(payee, january, "SETTLEMENT", amount=Decimal("500")) == YEAR
    assert finance.default_fiscal_year(payee, january, "SETTLEMENT", amount=Decimal("300")) == YEAR - 1


def test_csv_import_with_a_blank_year_resolves_the_appropriation_code_before_the_year(unit, user_factory):
    contract, _ = _last_year_recognized(unit, "IMP")
    _appropriation(unit, code="AP-NEW2")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;fiscal_year;contract;appropriation"
    content = f"{header}\nPAYMENT;OB-9;{date(YEAR, 1, 20)};100;;IMP/{YEAR};AP-NEW2".encode()
    [result] = finance_imports.import_entries(actor, content, commit=True)
    assert not result["error"], result["error"]
    assert (result["entry"].fiscal_year, result["entry"].appropriation.code) == (YEAR, "AP-NEW2")


def test_the_entry_form_pays_last_years_commitment_in_january_with_a_blank_fiscal_year(
    unit, user_factory, client
):
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    contract, _ = _last_year_recognized(unit, "CO-WEB")
    client.force_login(reader)
    response = client.post(
        reverse("management:financial-create", args=[contract.pk]),
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "PAYMENT",
            "reference": "OB-1",
            "amount": "1000",
            "occurred_on": date(YEAR, 1, 15).isoformat(),
        },
    )
    assert response.status_code == 302
    payment = m.FinancialEntry.objects.get(contract=contract, entry_type="PAYMENT")
    assert payment.fiscal_year == YEAR - 1
    [row] = finance.carried_over(reader, YEAR)
    assert (row["opening"], row["paid"], row["closing"]) == (Decimal("1000"), Decimal("1000"), Decimal("0"))


def test_pipeline_spreads_from_the_expected_start_until_contracted(planning_case):
    from tests.support.planning_value import investment, procurement

    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment, amount=60000)
    year = record.allocations.get().fiscal_year
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year, 7, 10))
    [row] = finance._pipeline_rows(manager, year)
    assert [cell["value"] for cell in row["cells"]] == [Decimal(0)] * 6 + [Decimal("10000")] * 6
    # The awarded contract's schedule (12000 this year) takes over its part of the allocation.
    contract = _contract(record.demand.unit, number="AWARD-1")
    m.ProcurementLot.objects.filter(procurement=record).update(state="AWARDED", contract=contract)
    [row] = finance._pipeline_rows(manager, year)
    assert [cell["value"] for cell in row["cells"]] == [Decimal(0)] * 6 + [Decimal("8000")] * 6
    m.PlanningProcurement.objects.filter(pk=record.pk).update(state="CONTRACTED")
    assert finance._pipeline_rows(manager, year) == []


def test_last_years_unawarded_procurement_stays_out_of_this_years_cash(planning_case, monkeypatch):
    from tests.support.planning_value import investment, procurement

    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment, amount=60000)
    year = record.allocations.get().fiscal_year
    # Still not awarded a year later, in October.
    monkeypatch.setattr(finance, "current_month", lambda: date(year + 1, 10, 1))
    cash = finance.projection(manager, year + 1, finance.CASH)
    assert not [row for row in cash["rows"] if row["group"] == "pipeline"]
    assert finance.projection(manager, year + 1, finance.ACCRUAL)["total"] == 0
    [row] = [row for row in finance.accrual_rows(manager, year) if row["group"] == "pipeline"]
    assert [cell["pending"] for cell in row["cells"]] == [True] * 12


@pytest.mark.parametrize("currency", ["JPY", "BRL", "KWD", "CLF"])
@pytest.mark.parametrize("start_month", [1, 7, 12])
@pytest.mark.parametrize("amount", [1, 100])
def test_pipeline_reconciles_allocations_in_currency_units(planning_case, currency, start_month, amount):
    from core.localization import money_quantum, organization_locale
    from core.models import GovernanceSettings
    from tests.support.planning_value import investment, procurement

    manager, *_ = planning_case
    profile = GovernanceSettings.load()
    profile.currency = currency
    with organization_locale(profile, language="en"):
        _, assessment, *_ = investment(planning_case)
        record = procurement(planning_case, assessment, amount=amount)
        year = record.allocations.get().fiscal_year
        m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year, start_month, 10))
        [row] = finance._pipeline_rows(manager, year)
        assert all(cell["value"] == 0 for cell in row["cells"][: start_month - 1])
        values = [cell["value"] for cell in row["cells"][start_month - 1 :]]
        assert sum(values) == record.allocations.get().amount == Decimal(amount)
        assert all(value >= 0 and value % money_quantum() == 0 for value in values)
        assert max(values) - min(values) <= money_quantum()


def test_pipeline_projection_and_xlsx_keep_the_allocated_total(planning_case, client):
    from io import BytesIO

    from openpyxl import load_workbook

    from tests.support.planning_value import investment, procurement

    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment, amount=100)
    year = record.allocations.get().fiscal_year
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year, 1, 1))
    data = finance.projection(manager, year, finance.ACCRUAL)
    row = next(row for row in data["rows"] if row["key"] == ("pipeline", record.pk))
    assert row["total"] == Decimal("100")
    client.force_login(manager)
    response = client.get(reverse("management:finance-export-projection"), {"year": year, "basis": "accrual"})
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content), data_only=True).worksheets[-1]
    exported = next(row for row in sheet.iter_rows(values_only=True) if row[1] == record.title)
    assert sum(Decimal(str(value)) for value in exported[2:14]) == Decimal("100")
    assert Decimal(str(exported[-1])) == Decimal("100")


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
        f"COMMITMENT;NE-2;{TODAY};50;FIN-1/{YEAR};;;IT-01",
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
    assert appropriation.committed() == Decimal("150")


@pytest.mark.parametrize("delimiter", [";", ","])
@pytest.mark.parametrize("commit", [False, True])
def test_financial_csv_rejects_normalized_duplicate_headers_without_posting(
    unit, user_factory, delimiter, commit
):
    appropriation = _appropriation(unit)
    m.Supplier.objects.create(legal_name="Direct supplier", tax_id="TAX-1", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    content = (
        delimiter.join(
            [
                "entry_type",
                "reference",
                "occurred_on",
                "amount",
                " AMOUNT ",
                "supplier_tax_id",
                "description",
                "appropriation",
            ]
        )
        + "\n"
        + delimiter.join(["COMMITMENT", "DUP-1", str(TODAY), "100", "999", "TAX-1", "Licences", "IT-01"])
    ).encode()
    with pytest.raises(ValidationError, match="duplicate columns"):
        finance_imports.import_entries(actor, content, commit=commit)
    assert not m.FinancialEntry.objects.exists()
    assert appropriation.committed() == 0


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


def test_overview_shows_contract_entries_without_appropriation(unit, other_unit, user_factory, client):
    from governance.forms import FinancialEntryForm

    _appropriation(unit)
    contract, elsewhere = _contract(unit), _contract(other_unit, number="FIN-2")
    for target, entry_type, amount in (
        (contract, "COMMITMENT", "300"),
        (contract, "SETTLEMENT", "200"),
        (contract, "PAYMENT", "50"),
        (elsewhere, "COMMITMENT", "999"),
    ):
        m.FinancialEntry.objects.create(
            budget_exception_reason="Explicit isolated test exception.",
            contract=target,
            entry_type=entry_type,
            amount=Decimal(amount),
            reference=f"NA-{entry_type}-{target.number}",
            occurred_on=TODAY,
            fiscal_year=YEAR,
        )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    response = client.get(reverse("management:finance"))
    assert response.context["without_appropriation"] == {
        "committed": Decimal("300"),
        "settled": Decimal("200"),
        "paid": Decimal("50"),
    }
    form = FinancialEntryForm(instance=m.FinancialEntry(contract=contract))
    assert "Without appropriation" in form.fields["appropriation"].help_text


def test_empty_overview_action_respects_budget_permissions_and_keeps_year_and_scope(
    unit, user_factory, client
):
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    role = AccessRole.objects.create(code="BUDGET_READ_ONLY_TEST", name="Budget reader")
    role.capabilities.add(Capability.objects.get(code="governance.budget.read"))
    reader = user_factory(role=role, unit=unit)
    creator = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    overview = reverse("management:finance")
    create = reverse("management:finance-appropriation-create")
    params = {"year": "2024", "scope_unit": str(unit.pk), "scope_mode": "subtree"}

    client.force_login(reader)
    response = client.get(overview, params)
    assert response.status_code == 200
    assert "Ask a budget manager to record the authorized credit." in response.text
    assert create not in response.text
    assert client.get(create, params).status_code == 403

    client.force_login(creator)
    response = client.get(overview, params)
    assert response.status_code == 200
    assert "Record the authorized credit to follow its commitment and payment." in response.text
    hrefs = re.findall(r'href="([^"]+)"', unescape(response.text))
    [href] = [href for href in hrefs if urlsplit(href).path == create]
    query = parse_qs(urlsplit(href).query)
    assert query["year"] == ["2024"]
    assert query["scope_unit"] == [str(unit.pk)] and query["scope_mode"] == ["subtree"]
    form = client.get(href)
    assert form.status_code == 200 and str(form.context["form"]["fiscal_year"].value()) == "2024"


def test_appropriation_xlsx_keeps_cents_of_amounts_beyond_spreadsheet_precision(unit, user_factory, client):
    from io import BytesIO
    from unittest.mock import patch

    from openpyxl import load_workbook

    from governance.services import finance

    # SQLite stores decimals as doubles, so feed the exact amounts PostgreSQL would return.
    amounts = {"IT-01": "100000000000000.01", "IT-02": "999999999999999.99", "IT-03": "1000.10"}
    keys = ("initial", "movements", "authorized", "planned", "committed", "settled", "paid", "available")
    rows = [
        {"appropriation": _appropriation(unit, code=code), **dict.fromkeys(keys, Decimal(amount))}
        for code, amount in amounts.items()
    ]
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    with patch.object(finance, "appropriation_rows", return_value=rows):
        workbook = client.get(reverse("management:finance-export-appropriations") + f"?year={YEAR}")
    sheet = list(load_workbook(BytesIO(workbook.content)).active.values)
    initial = sheet[0].index("Initial")
    assert {row[0]: Decimal(str(row[initial])) for row in sheet[1:]} == {
        code: Decimal(amount) for code, amount in amounts.items()
    }
    assert isinstance(sheet[3][initial], float)


def test_entry_export_keeps_the_origin_and_finance_off_hides_the_schedule(unit, user_factory, client):
    from core.models import ModuleConfiguration
    from governance.services.export_registry import RESOURCES

    contract = _contract(unit)
    appropriation = _appropriation(unit)
    _direct(m.Supplier.objects.create(legal_name="Direct"), appropriation, "COMMITMENT", "10", "NE-DIRECT")
    financial_entry(contract, "COMMITMENT", "20", reference="NE-CONTRACT")
    manager = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.post(
        reverse("management:export-create", args=["CSV"]),
        {"resource": "FINANCIAL_ENTRIES", "scope": "direct"},
    )
    assert response.status_code == 302
    assert client.get(response.url).status_code == 200
    export = m.ExportRequest.objects.get()
    assert export.parameters["filters"] == {"scope": "direct"}
    records = RESOURCES["FINANCIAL_ENTRIES"].records(manager, export.parameters)
    assert [entry.reference for entry in records] == ["NE-DIRECT"]

    ModuleConfiguration.objects.create(pk=1, disabled_keys=["finance"])
    page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert page.status_code == 200 and page.context["schedule"] is None


def test_recorded_entries_are_corrected_only_by_reversal(unit, client, user_factory):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    commitment = _direct(supplier, appropriation, "COMMITMENT", "100", "NE-1")
    settlement = _direct(supplier, appropriation, "SETTLEMENT", "80", "NL-1")
    for field, value in (("amount", Decimal("50")), ("entry_type", "PAYMENT"), ("fiscal_year", YEAR + 1)):
        setattr(commitment, field, value)
        with pytest.raises(ValidationError, match="linked reversal"):
            commitment.save()
        commitment.refresh_from_db()
    for entry in (commitment, settlement):
        with pytest.raises(ValidationError, match="linked reversal"):
            entry.delete()
    commitment.notes = "Document number checked"
    commitment.save()
    # The excess is reversed, within what the later entries leave of it.
    with pytest.raises(ValidationError, match="less committed than recognized"):
        _direct(supplier, appropriation, "REVERSAL", "21", "EST-1", reversal_of=commitment)
    _direct(supplier, appropriation, "REVERSAL", "20", "EST-1", reversal_of=commitment)
    assert m.FinancialEntry.objects.count() == 3
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    create = reverse("management:finance-entry-create")
    assert (
        f"{create}?reversal_of={settlement.pk}" in client.get(reverse("management:finance-entry-list")).text
    )
    # Reversed in full, as the contract page already shows it: nothing is left to reverse.
    _direct(supplier, appropriation, "REVERSAL", "80", "EST-2", reversal_of=settlement)
    listed = client.get(reverse("management:finance-entry-list")).text
    assert f"{create}?reversal_of={settlement.pk}" not in listed
    assert f"{create}?reversal_of={commitment.pk}" in listed
    form = client.get(create, {"reversal_of": settlement.pk}).context["form"]
    assert (form.initial["entry_type"], form.initial["reversal_of"]) == ("REVERSAL", str(settlement.pk))

    m.Supplier.objects.filter(pk=supplier.pk).update(status="BLOCKED", sanction="BARRED", sanction_reason="x")
    supplier.refresh_from_db()
    with pytest.raises(ValidationError, match="blocked"):
        _direct(supplier, appropriation, "COMMITMENT", "10", "NE-2")


def test_the_database_keeps_the_values_of_a_recorded_entry_and_takes_text_edits(unit):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    other = m.Supplier.objects.create(legal_name="Other supplier")
    entry = _direct(supplier, appropriation, "COMMITMENT", "100", "NE-1")
    rows = m.FinancialEntry._base_manager.filter(pk=entry.pk)
    for change in (
        {"amount": Decimal("50")},
        {"entry_type": "PAYMENT"},
        {"fiscal_year": YEAR - 1},
        {"occurred_on": date(YEAR - 1, 12, 31)},
        {"supplier": other},
        {"created_at": timezone.now()},
    ):
        with pytest.raises(IntegrityError, match="Ledger record is immutable"), transaction.atomic():
            rows.update(**change)
    rows.update(
        description="Annual subscription",
        reference="NE-1A",
        process_reference="CASE-1",
        notes="Document number checked",
        updated_at=timezone.now(),
    )
    entry.refresh_from_db()
    assert (entry.amount, entry.supplier, entry.reference) == (Decimal("100"), supplier, "NE-1A")


def test_the_database_refuses_ledger_values_the_model_refuses(unit):
    """S02-21: a path that skips the model (bulk_create, raw SQL) cannot store them either."""
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    valid = {
        "supplier": supplier,
        "appropriation": appropriation,
        "budget_exception_reason": "Explicit isolated test exception.",
        "entry_type": "COMMITMENT",
        "reference": "NE-1",
        "amount": Decimal("100"),
        "occurred_on": TODAY,
        "fiscal_year": YEAR,
    }
    for change in (
        {"amount": Decimal("0")},
        {"amount": Decimal("-1")},
        {"entry_type": "ADJUSTMENT", "amount": Decimal("0")},
        {"fiscal_year": 0},
        {"fiscal_year": 2101},
        {"entry_type": "GIFT"},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            m.FinancialEntry.objects.bulk_create([m.FinancialEntry(**{**valid, **change})])
    # A legacy adjustment keeps its sign.
    m.FinancialEntry.objects.bulk_create(
        [m.FinancialEntry(**{**valid, "entry_type": "ADJUSTMENT", "amount": -5})]
    )


def test_the_database_guard_lets_a_recorded_entry_change_exactly_its_editable_fields():
    from core.database_protection import LEDGER_TABLES

    # A field outside the ledger fields is editable in the app and must be in the guard's allow-list too.
    fixed = {*m.FinancialEntry.LEDGER_FIELDS, "id", "created_at"}
    editable = {field.column for field in m.FinancialEntry._meta.concrete_fields if field.name not in fixed}
    assert set(LEDGER_TABLES[m.FinancialEntry._meta.db_table]) == editable


@pytest.mark.postgres
def test_the_database_never_removes_a_recorded_entry(unit):
    entry = _direct(
        m.Supplier.objects.create(legal_name="Direct supplier"),
        _appropriation(unit),
        "COMMITMENT",
        "100",
        "NE-1",
    )
    rows = m.FinancialEntry._base_manager.filter(pk=entry.pk)
    with pytest.raises(IntegrityError, match="Ledger record is immutable"), transaction.atomic():
        rows._raw_delete(rows.db)
    assert rows.exists()


def test_closed_contracts_settle_but_take_no_new_commitments(unit):
    contract = _contract(unit)
    financial_entry(contract, "COMMITMENT", "100", "NE-1")
    m.Contract.objects.filter(pk=contract.pk).update(status="CLOSED")
    contract.refresh_from_db()
    with pytest.raises(ValidationError, match="closed contract"):
        financial_entry(contract, "COMMITMENT", "10", "NE-2")
    financial_entry(contract, "SETTLEMENT", "100", "NL-1")
    financial_entry(contract, "PAYMENT", "100", "OB-1")


def test_entries_charge_only_tactical_items_of_their_year(planning_case, unit):
    *_, revision, action = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    appropriation = _appropriation(unit, fiscal_year=item.fiscal_year)

    def commit(reference):
        return _direct(
            supplier,
            appropriation,
            "COMMITMENT",
            "1",
            reference,
            budget_item=item,
            fiscal_year=item.fiscal_year,
        )

    entry = commit("NE-OK")
    entry.fiscal_year = item.fiscal_year + 1
    with pytest.raises(ValidationError):
        entry.save()
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(action=None)
    with pytest.raises(ValidationError, match="budget item in force"):
        commit("NE-NO-ACTION")
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(action=action)
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(kind="STRATEGIC")
    with pytest.raises(ValidationError, match="budget item in force"):
        commit("NE-STRATEGIC")


def test_appropriations_keep_year_and_unit_once_used(planning_case, unit, other_unit):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    appropriation = _appropriation(unit, fiscal_year=item.fiscal_year)
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    appropriation.fiscal_year += 1
    with pytest.raises(ValidationError, match="cannot change its fiscal year"):
        appropriation.save()
    appropriation.refresh_from_db()
    _direct(
        m.Supplier.objects.create(legal_name="Direct"),
        appropriation,
        "COMMITMENT",
        "1",
        "NE-1",
        fiscal_year=item.fiscal_year,
    )
    appropriation.unit = other_unit
    with pytest.raises(ValidationError, match="cannot change its unit"):
        appropriation.save()


def test_csv_import_refuses_ambiguous_or_foreign_rows(unit, other_unit, user_factory):
    _appropriation(unit)
    _appropriation(other_unit, code="OTHER-01")
    m.Supplier.objects.create(legal_name="One", tax_id="TAX-1", tax_country="US")
    m.Supplier.objects.create(legal_name="Two", tax_id="TAX-1", tax_country="CA")
    direct = m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-2", tax_country="US")
    _direct(direct, m.BudgetAppropriation.objects.get(code="IT-01"), "COMMITMENT", "100", "SAME")
    _direct(direct, m.BudgetAppropriation.objects.get(code="IT-01"), "SETTLEMENT", "50", "SAME")
    _contract(other_unit)
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=None)
    header = "entry_type;reference;occurred_on;amount;contract;supplier_tax_id;description;appropriation;reversal_of;fiscal_year"
    rows = [
        f"COMMITMENT;NE-1;{TODAY};10;;TAX-1;Licences;IT-01;;",
        f"REVERSAL;EST-1;{TODAY};1;;TAX-2;;IT-01;SAME;",
        f"COMMITMENT;NE-2;{TODAY};10;FIN-1/{YEAR};;;IT-01;;",
        f"COMMITMENT;NE-3;{TODAY};10;;TAX-2;Licences;IT-01;;next",
    ]
    content = "\n".join([header, *rows]).encode()
    errors = [result["error"] for result in finance_imports.import_entries(actor, content, commit=False)]
    assert "Several suppliers" in errors[0]
    assert "Several entries" in errors[1]
    assert "contract's unit" in errors[2]
    assert "fiscal year" in errors[3]


def test_cash_flow_links_a_contract_seen_only_through_payments(unit, user_factory, client):
    old = YEAR - 3
    contract = _contract(unit, start=date(old, 1, 1), end=date(old, 12, 31), number="FIN-OLD")
    past = {"occurred_on": date(old, 3, 1), "fiscal_year": old}
    financial_entry(contract, "COMMITMENT", "100", "NE-1", **past)
    financial_entry(contract, "SETTLEMENT", "100", "NL-1", accrual_period=date(old, 3, 1), **past)
    financial_entry(contract, "PAYMENT", "40", "OB-1")
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    rows = [row for row in finance.cash_rows(reader, YEAR) if row["group"] == "contract"]
    assert [row["object"] for row in rows] == [contract]
    client.force_login(reader)
    assert client.get(reverse("management:finance-cash"), {"year": YEAR}).status_code == 200


def test_reversals_are_kept_as_recorded(unit):
    contract = _contract(unit)
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-1")
    reversal = financial_entry(contract, "REVERSAL", "50", "EST-NE", reversal_of=commitment)
    reversal.amount = Decimal("10")
    with pytest.raises(ValidationError, match="linked reversal"):
        reversal.save()
    with pytest.raises(ValidationError, match="linked reversal"):
        reversal.delete()
    assert m.Contract.objects.get(pk=contract.pk).committed_amount == Decimal("50")


def test_finance_import_checks_the_appropriation_named_by_the_budget_item(
    planning_case, unit, other_unit, user_factory
):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    theirs = _appropriation(other_unit, code="THEIRS", fiscal_year=item.fiscal_year, amount="100000")
    type(item).objects.filter(pk=item.pk).update(appropriation=theirs)
    m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-9", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;description;budget_action;budget_category;fiscal_year"
    row = f"COMMITMENT;NE-1;{TODAY};10;TAX-9;Licences;{item.action.code};{item.category};{item.fiscal_year}"
    [result] = finance_imports.import_entries(actor, f"{header}\n{row}".encode(), commit=True)
    assert result["error"].startswith("Budget item not found")
    assert not theirs.financial_entries.exists()


def test_a_direct_commitment_cannot_move_onto_a_blocked_supplier(unit):
    appropriation = _appropriation(unit)
    commitment = _direct(
        m.Supplier.objects.create(legal_name="Active"), appropriation, "COMMITMENT", "10", "NE-1"
    )
    blocked = m.Supplier.objects.create(legal_name="Blocked")
    m.Supplier.objects.filter(pk=blocked.pk).update(status=m.SupplierStatus.BLOCKED)
    commitment.supplier = m.Supplier.objects.get(pk=blocked.pk)
    with pytest.raises(ValidationError):
        commitment.save()


def test_finance_links_from_planning_suppliers_and_search(planning_case, unit, user_factory, client):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    appropriation = _appropriation(unit, code="SEARCH-01", fiscal_year=item.fiscal_year)
    supplier = m.Supplier.objects.create(legal_name="Searchable supplier")
    _direct(
        supplier, appropriation, "COMMITMENT", "10", "NE-ITEM", budget_item=item, fiscal_year=item.fiscal_year
    )
    _direct(supplier, appropriation, "COMMITMENT", "5", "NE-FREE", fiscal_year=item.fiscal_year)
    entries = finance.filter_entries(m.FinancialEntry.objects.all(), item=str(item.pk))
    assert [entry.reference for entry in entries] == ["NE-ITEM"]
    assert not finance.filter_entries(m.FinancialEntry.objects.all(), item="not-a-uuid").exists()

    manager = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    client.force_login(manager)
    page = client.get(reverse("management:finance-entry-list"), {"item": str(item.pk)})
    assert page.status_code == 200 and "NE-ITEM" in page.content.decode()
    assert "NE-FREE" not in page.content.decode()
    assert ("item", str(item.pk)) in page.context["filter_hidden"]
    from governance.services.contracts import item_totals

    assert item_totals(item, user=manager)["committed"] == Decimal("10")
    assert item_totals(item, user=user_factory(role=None))["committed"] == 0
    detail = client.get(reverse("management:finance-appropriation-detail", args=[appropriation.pk]))
    assert detail.status_code == 200
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    m.PlanningAction.objects.filter(pk=item.action_id).update(visibility="RESTRICTED")
    [funded] = client.get(
        reverse("management:finance-appropriation-detail", args=[appropriation.pk])
    ).context["budget_items"]
    # The budget manager reaches the plan but not its restricted action.
    assert funded.plan_url.endswith(f"#item-{item.pk}") and not funded.action_visible
    planner = revision.plan.cycle.owner
    client.force_login(planner)
    RoleAssignment.objects.get_or_create(user=planner, role_id=Role.BUDGET_MANAGER, unit=unit)
    [funded] = client.get(
        reverse("management:finance-appropriation-detail", args=[appropriation.pk])
    ).context["budget_items"]
    assert funded.plan_url.endswith(f"#item-{item.pk}") and funded.action_visible
    plan_page = client.get(funded.plan_url.split("#")[0])
    group = next(g for g in plan_page.context["groups"] if g["kind"] == "budget")
    assert ("Appropriation", reverse("management:finance-appropriation-detail", args=[appropriation.pk])) in [
        link for row in group["rows"] for link in row["links"]
    ]
    client.force_login(manager)
    supplier_page = client.get(reverse("management:supplier-detail", args=[supplier.pk]))
    assert supplier_page.status_code == 200
    assert supplier_page.context["ledger"]["committed"] == Decimal("15")
    labels = [
        row["label"]
        for row in client.get(reverse("management:global-search"), {"q": "SEARCH"}).json()["results"]
    ]
    assert any("SEARCH-01" in label for label in labels)
    labels = [
        row["label"]
        for row in client.get(reverse("management:global-search"), {"q": "Searchable"}).json()["results"]
    ]
    assert "Searchable supplier" in labels


def test_month_helpers():
    assert finance.add_months(date(YEAR, 11, 1), 3) == date(YEAR + 1, 2, 1)
    assert finance.month_span(date(YEAR, 1, 20), date(YEAR, 12, 1)) == 12
    assert finance.payment_month(date(YEAR, 12, 1), 30) == date(YEAR + 1, 1, 1)


def test_finance_links_only_to_contracts_the_user_can_open(unit, user_factory, client):
    contract = _contract(unit)
    financial_entry(contract, "COMMITMENT", "10", "NE-1")
    url = reverse("management:contract-detail", args=[contract.pk])
    budget_only = AccessRole.objects.create(code="BUDGET_ONLY", name="Budget only")
    # The budget manager's grants without any contract access.
    base = AccessRole.objects.get(code=Role.BUDGET_MANAGER)
    budget_only.capabilities.set(base.capabilities.exclude(code__startswith="contracts."))
    for linked in (False, True):
        user = user_factory(role=None)
        RoleAssignment.objects.create(user=user, role=budget_only, unit=unit)
        if linked:
            RoleAssignment.objects.create(user=user, role_id=Role.CONTRACT_MANAGER, unit=unit)
        client.force_login(user)
        assert (client.get(url).status_code == 200) is linked
        for name in ("management:finance", "management:finance-entry-list", "management:finance-accrual"):
            page = client.get(reverse(name))
            assert page.status_code == 200, name
            assert (url in page.content.decode()) is linked, (linked, name)


def test_commitment_shortfall_becomes_a_task_for_the_contract_manager_and_clears(unit, user_factory):
    from governance.services.responsibilities import collect_open_responsibilities

    contract = _contract(unit, number="FIN-GAP")
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", user=manager, name="Manager")
    stranger = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)

    def titles(user):
        return [str(item["state"]) for item in collect_open_responsibilities(user)["tasks"]]

    assert any("below the" in state for state in titles(manager))
    [task] = [i for i in collect_open_responsibilities(manager)["tasks"] if "below the" in str(i["state"])]
    assert str(task["title"]).startswith("Reinforce the commitment · FIN-GAP")
    assert task["due_date"] == date(YEAR, 1, 1)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", user=viewer, name="Viewer")
    assert not any("below the" in state for state in titles(viewer))
    assert not any("below the" in state for state in titles(stranger))
    financial_entry(contract, "COMMITMENT", "12000", "NE-1")
    assert not any("below the" in state for state in titles(manager))


def test_commitment_task_goes_to_one_designated_person_who_can_record_it(unit, user_factory):
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    contract = _contract(unit, number="FIN-ONE")
    viewer = user_factory(role=Role.VIEWER, unit=unit)  # the manager, who cannot record a commitment
    inspector = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    substitute = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    for role, user in (("MANAGER", viewer), ("INSPECTOR", inspector), ("SUBSTITUTE_INSPECTOR", substitute)):
        m.ContractAssignment.objects.create(contract=contract, role=role, user=user, name=role)
    reconcile_responsibilities({viewer.pk, inspector.pk, substitute.pk})
    [task] = Task.objects.filter(source_object_id=str(contract.pk), source_key__contains="commitment")
    assert task.assignee_id == inspector.pk and not task.required_capability_id
    # A finance follow-up, not plan execution: no false "plan action required" banner, and the amounts
    # are a recipe re-rendered in the reader's language, not frozen English text.
    from work.execution import planning_link_required

    assert not planning_link_required(task)
    with translation.override("pt-br"):
        assert "12.000,00" in task.source_state
    from work.source_adapters import ResponsibilitySourceAdapter

    with pytest.raises(ValidationError, match="designated people"):
        ResponsibilitySourceAdapter("governance").apply_assignment(
            task=task, assignee=substitute, actor=inspector, reason="Away"
        )


def test_payment_above_recognized_states_the_available_balance(unit):
    contract = _contract(unit, number="FIN-PAY")
    financial_entry(contract, "COMMITMENT", "100", "NE-1")
    financial_entry(contract, "SETTLEMENT", "60", "NL-1", accrual_period=TODAY.replace(day=1))
    with pytest.raises(ValidationError, match="Recognized and not yet paid"):
        financial_entry(contract, "PAYMENT", "80", "OB-1")


# --- journeys r2: reversals, liquidation from monitoring, labels (FIN-03/04/07/14/16) ----------------


def _approved_review(contract, owner, start=date(YEAR, 3, 1), gross="1000"):
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        **month_period(start),
        prepared_by=owner,
        summary="Delivery",
        gross_amount=Decimal(gross),
        recommendation="ACCEPT_WITH_DEDUCTION",
    )
    m.ContractPerformanceReview.objects.filter(pk=review.pk).update(state="APPROVED", approved_by=owner)
    review.refresh_from_db()
    return review


def test_reversal_refusal_states_the_most_that_can_be_reversed(unit):
    from core.localization import format_money

    contract = _contract(unit, number="FIN-REV")
    financial_entry(contract, "COMMITMENT", "100", "NE-1")
    settlement = financial_entry(contract, "SETTLEMENT", "80", "NL-1", accrual_period=TODAY.replace(day=1))
    financial_entry(contract, "PAYMENT", "60", "OB-1")
    with pytest.raises(ValidationError) as refused:
        financial_entry(contract, "REVERSAL", "40", "EST-1", reversal_of=settlement)
    text = " ".join(refused.value.messages)
    assert "at most" in text and format_money(Decimal("20")) in text
    financial_entry(contract, "REVERSAL", "20", "EST-2", reversal_of=settlement)


def test_ledger_lists_show_a_reversal_as_negative_with_its_original(unit, user_factory, client):
    from core.localization import format_money

    appropriation = _appropriation(unit)
    contract = _contract(unit, number="FIN-LIST")
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-1", appropriation=appropriation)
    financial_entry(contract, "REVERSAL", "30", "EST-1", reversal_of=commitment)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    for name, args in (
        ("management:contract-detail", [contract.pk]),
        ("management:finance-entry-list", []),
        ("management:finance-appropriation-detail", [appropriation.pk]),
    ):
        html = client.get(reverse(name, args=args)).content.decode()
        assert f"↶ {record_code('NE-1')}" in html[html.index("EST-1") :][:700], name
        assert format_money(Decimal("-30")) in html and format_money(Decimal("100")) in html, name
        # Newest first on the same day: the reversal precedes the commitment it undoes.
        assert html.index("EST-1") < re.search(r">\s*NE-1\b", html).start(), name


def test_settlement_from_monitoring_prefills_the_balance_and_the_commitment_credit(
    unit, user_factory, client
):
    appropriation = _appropriation(unit, amount="10000")
    contract = _contract(unit, number="FIN-LIQ")
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    review = _approved_review(contract, owner)
    financial_entry(contract, "COMMITMENT", "5000", "NE-1", appropriation=appropriation)
    financial_entry(
        contract,
        "SETTLEMENT",
        "400",
        "NL-1",
        performance_review=review,
        appropriation=appropriation,
        accrual_period=date(YEAR, 3, 1),
    )
    client.force_login(owner)
    form = client.get(
        reverse("management:financial-create", args=[contract.pk]), {"review": review.pk}
    ).context["form"]
    assert form.initial["amount"] == Decimal("600")
    assert form.initial["appropriation"] == appropriation.pk
    # The reference is the number of the settlement document, not a description of the monitoring.
    assert not form.initial.get("reference")
    assert form.fields["reference"].widget.attrs["placeholder"] == "Recognized obligation number"
    detail = reverse("management:contract-detail", args=[contract.pk])
    assert f"?review={review.pk}" in client.get(detail).content.decode()
    financial_entry(
        contract, "SETTLEMENT", "600", "NL-2", performance_review=review, appropriation=appropriation
    )
    assert f"?review={review.pk}" not in client.get(detail).content.decode()


@pytest.mark.locale("en")
def test_settlement_from_monitoring_prefills_the_latest_unreversed_commitment_and_its_year(
    unit, user_factory, client
):
    from core.localization import format_money

    last_year = _appropriation(unit, code="CR-OLD", amount="10000", fiscal_year=YEAR - 1)
    this_year = _appropriation(unit, code="CR-NEW", amount="10000")
    contract = _contract(unit, number="FIN-PRE")
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    review = _approved_review(contract, owner)
    url = reverse("management:financial-create", args=[contract.pk])
    client.force_login(owner)
    financial_entry(contract, "COMMITMENT", "5000", "NE-OLD", fiscal_year=YEAR - 1, appropriation=last_year)
    initial = client.get(url, {"review": review.pk}).context["form"].initial
    # Last year's commitment is the one left to execute: the settlement keeps its fiscal year.
    assert (initial["appropriation"], initial["fiscal_year"]) == (last_year.pk, YEAR - 1)
    assert format_money(Decimal("1000")) in initial["notes"] and ".0000" not in initial["notes"]
    financial_entry(contract, "COMMITMENT", "800", "NE-2", appropriation=this_year)
    newer = financial_entry(
        contract, "COMMITMENT", "100", "NE-3", fiscal_year=YEAR - 1, appropriation=last_year
    )
    financial_entry(contract, "REVERSAL", "100", "NE-3-R", reversal_of=newer)
    initial = client.get(url, {"review": review.pk}).context["form"].initial
    assert (initial["appropriation"], initial["fiscal_year"]) == (this_year.pk, YEAR)
    response = client.post(
        url,
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "SETTLEMENT",
            "reference": "NL-9",
            "amount": str(initial["amount"]),
            "occurred_on": initial["occurred_on"].isoformat(),
            "fiscal_year": str(initial["fiscal_year"]),
            "appropriation": str(initial["appropriation"]),
            "performance_review": str(review.pk),
            "accrual_period": initial["accrual_period"].strftime("%Y-%m"),
        },
    )
    assert response.status_code == 302


def test_commitment_alert_skips_a_closed_contract(unit, user_factory):
    contract = _contract(unit, number="CLOSED-1")
    # Contract entries without a plan budget item may recognize before committing.
    financial_entry(contract, "SETTLEMENT", "500", "NL-1", accrual_period=date(YEAR, 1, 1))
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    assert [a["kind"] for a in finance.alerts(reader, YEAR)] == ["commitment"]
    m.Contract.objects.filter(pk=contract.pk).update(status="CLOSED")
    assert finance.alerts(reader, YEAR) == []


def test_an_open_commitment_carried_over_from_last_year_covers_this_years_forecast(unit, user_factory):
    """S03-13(b): January recognized against last year's open commitment needs no second commitment."""
    from governance.services.responsibilities import collect_open_responsibilities

    last_year = _appropriation(unit, code="OLD", amount="100000", fiscal_year=YEAR - 1)
    contract = _contract(
        unit, value="2400", start=date(YEAR - 1, 12, 1), end=date(YEAR, 1, 31), number="CARRY-1"
    )
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", user=manager, name="Manager")
    commitment = financial_entry(
        contract,
        "COMMITMENT",
        "2400",
        "NE-1",
        occurred_on=date(YEAR - 1, 12, 1),
        fiscal_year=YEAR - 1,
        appropriation=last_year,
    )
    financial_entry(
        contract,
        "SETTLEMENT",
        "1200",
        "NL-1",
        occurred_on=date(YEAR - 1, 12, 20),
        fiscal_year=YEAR - 1,
        appropriation=last_year,
        accrual_period=date(YEAR - 1, 12, 1),
    )
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)

    def gaps():
        alerts = [alert["object"] for alert in finance.alerts(reader, YEAR) if alert["kind"] == "commitment"]
        tasks = [
            item["url"]
            for item in collect_open_responsibilities(manager)["tasks"]
            if str(item["title"]).startswith("Reinforce the commitment")
        ]
        return alerts, tasks

    # January's 1,200 forecast is what last year's commitment has not recognized yet.
    assert gaps() == ([], [])
    # Half of that cancelled this year no longer covers it.
    financial_entry(
        contract, "REVERSAL", "600", "NE-1-R", occurred_on=date(YEAR, 1, 2), reversal_of=commitment
    )
    assert gaps() == ([contract], [reverse("management:contract-detail", args=[contract.pk])])
    # January recognized at 600 against what is left, keeping last year's fiscal year, is covered again.
    financial_entry(
        contract,
        "SETTLEMENT",
        "600",
        "NL-2",
        occurred_on=date(YEAR, 1, 5),
        fiscal_year=YEAR - 1,
        appropriation=last_year,
        accrual_period=date(YEAR, 1, 1),
    )
    assert gaps() == ([], [])


def test_commitment_cover_ignores_later_year_cancellations_and_restores_prior_recognition(unit):
    contract = _contract(unit, number="HISTORICAL-COVER")
    commitment = financial_entry(
        contract,
        "COMMITMENT",
        "1000",
        "NE-HISTORY",
        occurred_on=date(YEAR - 1, 12, 1),
        fiscal_year=YEAR - 1,
    )
    recognized = financial_entry(
        contract,
        "SETTLEMENT",
        "600",
        "NL-HISTORY",
        occurred_on=date(YEAR - 1, 12, 20),
        fiscal_year=YEAR - 1,
    )
    entries = m.FinancialEntry.objects.all()
    assert finance.commitment_cover(entries, YEAR)[contract.pk] == Decimal("400")
    financial_entry(
        contract, "REVERSAL", "200", "NL-UNDO", reversal_of=recognized, occurred_on=date(YEAR, 2, 1)
    )
    assert finance.commitment_cover(entries, YEAR)[contract.pk] == Decimal("600")
    financial_entry(
        contract, "REVERSAL", "100", "NE-FUTURE", reversal_of=commitment, occurred_on=date(YEAR + 1, 1, 1)
    )
    assert finance.commitment_cover(entries, YEAR)[contract.pk] == Decimal("600")


def test_current_year_commitment_cover_excludes_future_cancellations(unit):
    contract = _contract(unit, number="CURRENT-COVER")
    commitment = financial_entry(
        contract, "COMMITMENT", "1000", "NE-CURRENT", occurred_on=date(YEAR, 1, 1), fiscal_year=YEAR
    )
    financial_entry(
        contract, "REVERSAL", "100", "NE-LATER", reversal_of=commitment, occurred_on=date(YEAR + 1, 1, 1)
    )
    assert finance.commitment_cover(m.FinancialEntry.objects.all(), YEAR)[contract.pk] == Decimal("1000")


def test_an_execution_dated_before_its_commitment_is_saved_with_a_warning(unit, user_factory, client):
    """S02-15: recorded as entered (a regularization), but the monthly views will show it out of order."""
    from django.contrib.messages import get_messages

    def warning(response):
        # Followed, so the page shows (and uses up) the messages of this save.
        assert response.redirect_chain, response.context["form"].errors
        return [
            str(message)
            for message in get_messages(response.wsgi_request)
            if "before the first" in str(message)
        ]

    appropriation = _appropriation(unit, amount="100000")
    last_year = _appropriation(unit, code="OLD", amount="100000", fiscal_year=YEAR - 1)
    contract = _contract(unit, number="EARLY-1")
    financial_entry(
        contract, "COMMITMENT", "5000", "NE-1", occurred_on=date(YEAR, 6, 10), appropriation=appropriation
    )
    financial_entry(
        contract,
        "COMMITMENT",
        "500",
        "NE-0",
        occurred_on=date(YEAR - 1, 12, 1),
        fiscal_year=YEAR - 1,
        appropriation=last_year,
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    contract_url = reverse("management:financial-create", args=[contract.pk])

    def settle(reference, occurred_on, fiscal_year):
        return client.post(
            contract_url,
            follow=True,
            data={
                "budget_exception_reason": "Explicit isolated test exception.",
                "entry_type": "SETTLEMENT",
                "reference": reference,
                "amount": "100",
                "occurred_on": occurred_on.isoformat(),
                "fiscal_year": str(fiscal_year),
                "appropriation": str(appropriation.pk if fiscal_year == YEAR else last_year.pk),
                "accrual_period": f"{occurred_on.year}-{occurred_on.month:02}",
            },
        )

    assert warning(settle("NL-1", date(YEAR, 1, 2), YEAR)) == [
        f"This entry is dated 01/02/{YEAR}, before the first commitment of fiscal year {YEAR} for the same payee "
        f"(06/10/{YEAR}). It is recorded as entered; check the date."
    ]
    # January drawing on last year's commitment keeps that fiscal year and is in order.
    assert warning(settle("NL-2", date(YEAR, 1, 3), YEAR - 1)) == []
    assert warning(settle("NL-3", date(YEAR, 6, 11), YEAR)) == []

    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    _direct(supplier, appropriation, "COMMITMENT", "1000", "NE-D", occurred_on=date(YEAR, 6, 10))
    response = client.post(
        reverse("management:finance-entry-create"),
        follow=True,
        data={
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "SETTLEMENT",
            "supplier": str(supplier.pk),
            "description": "Licences",
            "appropriation": str(appropriation.pk),
            "reference": "NL-D",
            "amount": "100",
            "fiscal_year": str(YEAR),
            "occurred_on": date(YEAR, 2, 1).isoformat(),
            "accrual_period": f"{YEAR}-02",
        },
    )
    assert len(warning(response)) == 1


def test_settlement_warns_when_the_month_was_already_recognized_without_the_monitoring(
    unit, user_factory, client
):
    from django.contrib.messages import get_messages

    def warned(response):
        return "without the monitoring" in " ".join(str(m) for m in get_messages(response.wsgi_request))

    contract = _contract(unit, number="FIN-DUP")
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    review = _approved_review(contract, owner)
    financial_entry(contract, "COMMITMENT", "5000", "NE-1")
    financial_entry(contract, "SETTLEMENT", "400", "NL-MANUAL", accrual_period=date(YEAR, 3, 1))
    client.force_login(owner)
    url = reverse("management:financial-create", args=[contract.pk])
    # A monitoring with no other recognition for its month warns about nothing.
    other = _approved_review(contract, owner, start=date(YEAR, 4, 1))
    assert not warned(client.get(url, {"review": other.pk}))
    assert warned(client.get(url, {"review": review.pk}))
    response = client.post(
        url,
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "SETTLEMENT",
            "reference": "NL-2",
            "amount": "100",
            "occurred_on": TODAY.isoformat(),
            "performance_review": str(review.pk),
            "accrual_period": f"{YEAR}-03",
        },
    )
    assert response.status_code == 302 and warned(response)


def test_a_manual_settlement_warns_when_its_month_has_a_monitoring_to_recognize(unit, user_factory, client):
    from django.contrib.messages import get_messages

    from governance.forms import FinancialEntryForm
    from governance.services.contracts import month_text, unlinked_settlement_warning

    contract = _contract(unit, number="FIN-REV")
    owner = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    _approved_review(contract, owner)
    financial_entry(contract, "COMMITMENT", "5000", "NE-1")
    client.force_login(owner)
    response = client.post(
        reverse("management:financial-create", args=[contract.pk]),
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "SETTLEMENT",
            "reference": "NL-MANUAL",
            "amount": "100",
            "occurred_on": TODAY.isoformat(),
            "accrual_period": f"{YEAR}-03",
        },
    )
    assert response.status_code == 302
    text = " ".join(str(message) for message in get_messages(response.wsgi_request))
    march = month_text(date(YEAR, 3, 1))
    assert (
        f"The approved monitoring of {march} still has" in text and "“Contract execution monitoring”" in text
    )
    # A recorded entry cannot be linked later: the warning says to reverse it and record it again.
    assert "reverse it and record the obligation linked to that monitoring" in text and "edit it" not in text
    # The other way round, the warning names the entry to reverse instead.
    other_way = unlinked_settlement_warning(contract.pk, date(YEAR, 3, 1))
    assert f"for {march} was already recorded without the monitoring (NL-MANUAL)" in other_way
    assert "reverse it and record the obligation linked to this monitoring" in other_way
    with translation.override("pt-br"):
        assert month_text(date(YEAR, 3, 1)) == f"março de {YEAR}"
    form = FinancialEntryForm(instance=m.FinancialEntry(contract=contract))
    assert form.fields["performance_review"].label == "Contract execution monitoring"


def test_labels_say_what_the_balances_and_the_monitoring_type_mean(unit, user_factory, client):
    from governance.forms import FinancialEntryForm

    appropriation = _appropriation(unit)
    contract = _contract(unit, number="FIN-LABEL")
    entry = m.FinancialEntry(contract=contract)
    label = FinancialEntryForm(instance=entry).fields["appropriation"].label_from_instance(appropriation)
    assert "available for commitment" in label
    # A payment or a reversal does not draw on the credit left for commitments: no figure to misread.
    for kind in ("PAYMENT", "REVERSAL", "SETTLEMENT"):
        form = FinancialEntryForm(initial={"entry_type": kind}, instance=entry)
        assert form.fields["appropriation"].label_from_instance(appropriation) == str(appropriation)
    posted = FinancialEntryForm({"entry_type": "PAYMENT"}, instance=entry)
    assert "available" not in posted.fields["appropriation"].label_from_instance(appropriation)
    assert str(m.MonitoringKind.PERIODIC.label) == "Periodic"
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert "Uncommitted balance" in html and "Balance available" not in html


def _import_preview(actor, header, row):
    [result] = finance_imports.import_entries(actor, f"{header}\n{row}".encode(), commit=False)
    return result["error"]


def test_csv_import_answers_a_budget_item_of_another_unit_like_an_unknown_one(
    planning_case, unit, other_unit, user_factory
):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    theirs = _appropriation(other_unit, code="THEIRS", fiscal_year=item.fiscal_year, amount="7777")
    type(item).objects.filter(pk=item.pk).update(appropriation=theirs)
    m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-9", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;description;budget_action;budget_category;fiscal_year"

    def commit(action):
        row = f"COMMITMENT;NE-1;{TODAY};999999999;TAX-9;Licences;{action};{item.category};{item.fiscal_year}"
        return _import_preview(actor, header, row)

    foreign, unknown = commit(item.action.code), commit("NO-SUCH-ACTION")

    assert foreign.replace(item.action.code, "X") == unknown.replace("NO-SUCH-ACTION", "X")
    assert "7,777" not in foreign and "not found" in foreign


def test_csv_reversal_of_another_units_entry_answers_like_an_unknown_reference(
    unit, other_unit, user_factory
):
    theirs = _appropriation(other_unit, code="THEIRS", amount="100000")
    supplier = m.Supplier.objects.create(legal_name="Their supplier", tax_id="TAX-F", tax_country="US")
    _direct(supplier, theirs, "COMMITMENT", "7777", "NE-F")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;reversal_of"

    def reverse(reference, amount):
        return _import_preview(actor, header, f"REVERSAL;EST-1;{TODAY};{amount};TAX-F;{reference}")

    unknown = reverse("NE-NOPE", "10")

    assert unknown.startswith("Original entry not found")
    for amount in ("10", "7776", "7778"):
        assert reverse("NE-F", amount).replace("NE-F", "REF") == unknown.replace("NE-NOPE", "REF")


def test_csv_reversal_of_own_direct_entry_still_works(unit, user_factory):
    mine = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Our supplier", tax_id="TAX-M", tax_country="US")
    _direct(supplier, mine, "COMMITMENT", "100", "NE-M")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;reversal_of"

    assert _import_preview(actor, header, f"REVERSAL;EST-1;{TODAY};40;TAX-M;NE-M") == ""


def test_direct_entry_form_offers_no_budget_item_of_another_units_appropriation(
    planning_case, unit, other_unit
):
    from governance.forms import DirectFinancialEntryForm

    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    mine = _appropriation(unit, code="MINE", fiscal_year=item.fiscal_year)
    theirs = _appropriation(other_unit, code="THEIRS", fiscal_year=item.fiscal_year)
    scoped = m.BudgetAppropriation.objects.filter(pk=mine.pk)

    def offered(appropriation):
        type(item).objects.filter(pk=item.pk).update(appropriation=appropriation)
        form = DirectFinancialEntryForm(appropriations=scoped)
        return list(form.fields["budget_item"].queryset)

    assert offered(theirs) == []
    assert offered(mine) == [item]
    assert offered(None) == [item]


def test_fiscal_year_zero_no_longer_switches_the_ledger_rules_off(unit):
    contract = _contract(unit, number="ZERO-1")
    with pytest.raises(ValidationError, match="exceeds what this contract has recognized"):
        financial_entry(contract, "PAYMENT", "500", "PAY-ZERO", fiscal_year=YEAR)
    with pytest.raises(ValidationError, match="fiscal_year"):
        financial_entry(contract, "PAYMENT", "500", "PAY-ZERO", fiscal_year=0)
    assert not m.FinancialEntry.objects.exists()


@pytest.mark.parametrize("year", [1999, 2101])
def test_fiscal_years_outside_2000_2100_are_refused(unit, year):
    with pytest.raises(ValidationError, match="fiscal_year"):
        _appropriation(unit, fiscal_year=year)
    with pytest.raises(ValidationError, match="fiscal_year"):
        financial_entry(_contract(unit, number="RANGE-1"), "COMMITMENT", "10", "NE-R", fiscal_year=year)


def test_an_entry_cannot_be_charged_to_a_later_fiscal_year_than_its_date(unit):
    contract = _contract(unit, number="LATE-1")
    with pytest.raises(ValidationError, match="cannot be later than the year of the entry date"):
        financial_entry(contract, "COMMITMENT", "10", "NE-F", fiscal_year=YEAR + 1)
    # An earlier fiscal year stays allowed: January pays what December committed.
    financial_entry(contract, "COMMITMENT", "10", "NE-P", fiscal_year=YEAR - 1)
    # A reversal keeps its original's year, even dated years after it.
    original = financial_entry(contract, "COMMITMENT", "10", "NE-O", fiscal_year=YEAR)
    reversal = financial_entry(
        contract,
        "REVERSAL",
        "5",
        "NE-O-R",
        reversal_of=original,
        occurred_on=date(YEAR + 2, 1, 5),
        fiscal_year=YEAR + 2,
    )
    assert reversal.fiscal_year == YEAR


def test_a_recorded_entry_of_a_later_fiscal_year_still_takes_a_text_edit(unit):
    # Recorded before the rule: written without the model's checks.
    (entry,) = m.FinancialEntry.objects.bulk_create(
        [
            m.FinancialEntry(
                contract=_contract(unit, number="LEGACY-1"),
                entry_type="COMMITMENT",
                amount=Decimal("10"),
                reference="NE-L",
                occurred_on=TODAY,
                fiscal_year=YEAR + 1,
            )
        ]
    )
    entry.refresh_from_db()
    entry.notes = "Corrected note"
    entry.save()


def test_csv_import_applies_the_ledger_rules_to_year_zero_and_refuses_non_ascii_digits(unit, user_factory):
    _appropriation(unit)
    m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-1", tax_country="US")
    contract = _contract(unit, number="FIN-9")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;description;appropriation;fiscal_year;contract"
    rows = [
        f"PAYMENT;PAY-0;{TODAY};500;;;;0;FIN-9/{YEAR}",
        f"COMMITMENT;NE-S;{TODAY};10;TAX-1;x;IT-01;²;",
        f"COMMITMENT;NE-C;{TODAY};10;;;;;FIN-9/²",
        f"COMMITMENT;NE-F;{TODAY};10;;;;{YEAR + 1};FIN-9/{YEAR}",
        f"COMMITMENT;NE-LOW;{TODAY};10;TAX-1;x;IT-01;1999;",
        f"COMMITMENT;NE-OK;{TODAY};10;TAX-1;x;IT-01;0;",
    ]
    results = finance_imports.import_entries(actor, "\n".join([header, *rows]).encode(), commit=False)
    assert [bool(result["error"]) for result in results] == [True, True, True, True, True, False]
    assert "exceeds what this contract has recognized" in results[0]["error"]
    assert "Invalid fiscal year" in results[1]["error"]
    assert "later than the year of the entry date" in results[3]["error"]
    finance_imports.import_entries(actor, "\n".join([header, rows[-1]]).encode(), commit=True)
    assert list(m.FinancialEntry.objects.values_list("reference", "fiscal_year")) == [("NE-OK", YEAR)]
    assert contract.paid_amount == 0


def test_admin_ledger_form_applies_the_ledger_rules_to_year_zero_and_blank(client, user_factory, unit):
    contract = _contract(unit, number="ADM-1")
    staff = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    client.force_login(staff)
    data = {
        "contract": str(contract.pk),
        "budget_exception_reason": "Explicit isolated test exception.",
        "entry_type": "PAYMENT",
        "reference": "ADM-Z",
        "occurred_on": TODAY.isoformat(),
        "amount": "500",
        "fiscal_year": "0",
        "process_reference": "",
        "notes": "",
        "description": "",
    }
    url = reverse("admin:governance_financialentry_add")
    for year in ("0", "", "1999"):
        assert client.post(url, {**data, "fiscal_year": year}).status_code == 200
    assert not m.FinancialEntry.objects.exists()
    assert client.post(url, {**data, "entry_type": "COMMITMENT", "fiscal_year": ""}).status_code == 302
    assert m.FinancialEntry.objects.get(reference="ADM-Z").fiscal_year == YEAR


@pytest.mark.parametrize(
    "name",
    [
        "management:finance",
        "management:finance-appropriation-list",
        "management:finance-accrual",
        "management:finance-cash",
        "management:finance-carryover",
        "management:finance-entry-list",
        "management:finance-export-appropriations",
        "management:finance-export-projection",
    ],
)
def test_finance_pages_treat_a_non_ascii_digit_year_as_no_year(unit, user_factory, client, name):
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    assert client.get(reverse(name), {"year": "²"}).status_code == 200


def test_contract_page_treats_a_non_ascii_digit_year_as_no_year(unit, user_factory, client):
    contract = _contract(unit, number="YEAR-1")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    assert (
        client.get(reverse("management:contract-detail", args=[contract.pk]), {"year": "²"}).status_code
        == 200
    )


def test_ledger_filter_ignores_a_non_ascii_digit_year():
    assert list(finance.filter_entries(m.FinancialEntry.objects.all(), year="²")) == []


def test_blank_entry_type_on_a_direct_expense_is_a_form_error(unit, user_factory, client):
    appropriation = _appropriation(unit, code="BLANK-1")
    supplier = m.Supplier.objects.create(legal_name="Blank type supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    response = client.post(
        reverse("management:finance-entry-create"),
        {
            "entry_type": "",
            "supplier": str(supplier.pk),
            "description": "Licences",
            "appropriation": str(appropriation.pk),
            "reference": "NE-BLANK",
            "amount": "100",
            "fiscal_year": str(YEAR),
            "occurred_on": TODAY.isoformat(),
        },
    )
    assert response.status_code == 200
    assert "entry_type" in response.context["form"].errors
    assert not m.FinancialEntry.objects.exists()


def test_blank_entry_type_on_a_direct_expense_is_a_form_error_in_admin(unit, user_factory, client):
    appropriation = _appropriation(unit, code="BLANK-2")
    supplier = m.Supplier.objects.create(legal_name="Blank admin supplier")
    staff = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    client.force_login(staff)
    response = client.post(
        reverse("admin:governance_financialentry_add"),
        {
            "contract": "",
            "entry_type": "",
            "supplier": str(supplier.pk),
            "description": "Licences",
            "appropriation": str(appropriation.pk),
            "reference": "NE-BLANK-ADMIN",
            "amount": "100",
            "fiscal_year": str(YEAR),
            "occurred_on": TODAY.isoformat(),
            "process_reference": "",
            "notes": "",
        },
    )
    assert response.status_code == 200
    assert "entry_type" in response.context["adminform"].form.errors
    assert not m.FinancialEntry.objects.exists()


def test_blank_entry_type_on_a_contract_with_a_plan_item_is_a_form_error(charged, client):
    manager, approver, revision, action, item, contract = charged
    from tests.support.financial_permissions import grant_financial_operator

    grant_financial_operator(manager, contract.unit)
    client.force_login(manager)
    response = client.post(
        reverse("management:financial-create", args=[contract.pk]),
        {
            "entry_type": "",
            "budget_item": str(item.pk),
            "reference": "NE-BLANK-ITEM",
            "amount": "100",
            "fiscal_year": str(item.fiscal_year),
            "occurred_on": TODAY.isoformat(),
        },
    )
    assert response.status_code == 200
    assert "entry_type" in response.context["form"].errors
    assert not m.FinancialEntry.objects.filter(reference="NE-BLANK-ITEM").exists()


def test_unknown_entry_type_is_a_validation_error_not_a_crash(unit):
    entry = m.FinancialEntry(
        supplier=m.Supplier.objects.create(legal_name="Unknown type supplier"),
        appropriation=_appropriation(unit, code="UNKNOWN-1"),
        description="Licences",
        entry_type="BOGUS",
        amount=Decimal("10"),
        reference="NE-UNKNOWN",
        occurred_on=TODAY,
        fiscal_year=YEAR,
    )
    with pytest.raises(ValidationError) as exc:
        entry.full_clean()
    assert "entry_type" in exc.value.message_dict


# --- ledger edges (S02-09, S02-10, S02-15, S02-19, S02-24, S08-12) -----------------------------------


def test_an_old_entry_without_item_still_takes_a_text_edit_after_its_contract_is_linked(
    planning_case, contract_case, client
):
    from governance.services import planning
    from tests.support.planning import _approve_plan, _decision

    manager, approver, _, _, _, revision, action = planning_case
    actor, _supplier, contract = contract_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-LINK-LATER"))
    item = revision.planningbudgetitems.get()
    entry = financial_entry(contract, "COMMITMENT", "10", "NE-OLD", fiscal_year=item.fiscal_year)
    type(action).contracts.through.objects.create(planningaction=action, contract=contract)
    entry = m.FinancialEntry.objects.get(pk=entry.pk)
    entry.notes = "fixing the document number"
    entry.save()
    client.force_login(actor)
    response = client.post(
        reverse("management:financial-edit", args=[contract.pk, entry.pk]),
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "COMMITMENT",
            "reference": "NE-OLD-FIXED",
            "amount": "10",
            "occurred_on": str(entry.occurred_on),
        },
    )
    entry.refresh_from_db()
    assert response.status_code == 302 and entry.reference == "NE-OLD-FIXED"
    # A new entry still has to name the item.
    with pytest.raises(ValidationError, match="Select the plan budget item"):
        financial_entry(contract, "COMMITMENT", "5", "NE-NEW", fiscal_year=item.fiscal_year)


def test_a_reversal_cannot_be_dated_before_its_original(unit):
    contract = _contract(unit, number="FIN-REVDATE")
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-1", occurred_on=date(YEAR, 6, 10))
    with pytest.raises(ValidationError) as refused:
        financial_entry(
            contract, "REVERSAL", "40", "EST-1", reversal_of=commitment, occurred_on=date(YEAR, 1, 2)
        )
    assert "occurred_on" in refused.value.message_dict
    financial_entry(
        contract, "REVERSAL", "40", "EST-2", reversal_of=commitment, occurred_on=date(YEAR, 6, 10)
    )


def test_csv_reversal_of_an_earlier_year_ignores_the_appropriation_and_item_columns(unit, user_factory):
    appropriation = _appropriation(unit, code="IT-01", fiscal_year=YEAR - 1)
    supplier = m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-1", tax_country="US")
    _direct(
        supplier,
        appropriation,
        "COMMITMENT",
        "100",
        "NE-OLD",
        occurred_on=date(YEAR - 1, 11, 3),
        fiscal_year=YEAR - 1,
    )
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;appropriation;budget_action;reversal_of"
    row = f"REVERSAL;EST-1;{YEAR}-01-10;40;TAX-1;IT-01;NO-SUCH-ACTION;NE-OLD"
    [result] = finance_imports.import_entries(actor, f"{header}\n{row}".encode(), commit=True)
    assert not result["error"]
    reversal = m.FinancialEntry.objects.get(reference="EST-1")
    assert reversal.appropriation_id == appropriation.pk and reversal.fiscal_year == YEAR - 1


def _two_line_import_case(planning_case, unit, user_factory, second_category="Hardware"):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    funded = _appropriation(unit, code="PLAN-01", fiscal_year=item.fiscal_year, amount="100000")
    type(item).objects.filter(pk=item.pk).update(appropriation=funded)
    other = None
    if second_category:
        other = m.PlanningBudgetItem.objects.create(
            plan_revision=revision,
            action=item.action,
            fiscal_year=item.fiscal_year,
            category=second_category,
            planned_amount=Decimal("1"),
            appropriation=funded,
        )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    m.Supplier.objects.create(legal_name="Direct", tax_id="TAX-9", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;description;budget_action;budget_category;fiscal_year"
    return item, other, actor, header


def test_csv_budget_line_without_category_matches_the_only_item_of_the_action(
    planning_case, unit, user_factory
):
    item, _other, actor, header = _two_line_import_case(planning_case, unit, user_factory, second_category="")
    row = f"COMMITMENT;NE-1;{TODAY};10;TAX-9;Licences;{item.action.code};;{item.fiscal_year}"
    [result] = finance_imports.import_entries(actor, f"{header}\n{row}".encode(), commit=True)
    assert not result["error"] and m.FinancialEntry.objects.get(reference="NE-1").budget_item_id == item.pk


def test_csv_budget_line_matching_several_items_is_ambiguous_not_missing(planning_case, unit, user_factory):
    item, _other, actor, header = _two_line_import_case(planning_case, unit, user_factory)
    row = f"COMMITMENT;NE-1;{TODAY};10;TAX-9;Licences;{item.action.code};;{item.fiscal_year}"
    error = _import_preview(actor, header, row)
    assert error.startswith("Several budget items match") and "not found" not in error
    named = row.replace(";;", f";{item.category};", 1)
    assert not _import_preview(actor, header, named)


def test_direct_reversal_through_the_api_needs_no_supplier_or_appropriation(unit, user_factory, client):
    appropriation = _appropriation(unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    original = _direct(supplier, appropriation, "COMMITMENT", "100", "NE-1")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    response = client.post(
        "/api/v1/management/finance/entries/",
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "REVERSAL",
            "reversal_of": str(original.pk),
            "reference": "EST-1",
            "occurred_on": TODAY.isoformat(),
            "amount": "10",
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    stored = m.FinancialEntry.objects.get(reference="EST-1")
    assert stored.supplier_id == supplier.pk and stored.appropriation_id == appropriation.pk
    # Anything but a reversal still names both.
    bare = client.post(
        "/api/v1/management/finance/entries/",
        {
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "COMMITMENT",
            "reference": "NE-2",
            "occurred_on": TODAY.isoformat(),
            "amount": "10",
            "description": "x",
        },
        content_type="application/json",
    )
    assert bare.status_code == 400


def test_the_entry_form_of_a_closed_contract_offers_no_commitment_or_adjustment(contract_case, client):
    from governance.services.contracts import close_contract

    actor, _supplier, contract = contract_case
    close_contract(actor=actor, contract=contract, reason="Done", objectives="ok", lessons_learned="ok")
    client.force_login(actor)
    form = client.get(reverse("management:financial-create", args=[contract.pk])).context["form"]
    offered = {value for value, _label in form.fields["entry_type"].choices}
    assert {"SETTLEMENT", "PAYMENT", "REVERSAL"} <= offered
    assert not offered & {"COMMITMENT", "ADJUSTMENT"}


def test_reverse_is_offered_only_while_something_is_left_to_reverse(contract_case, client):
    actor, _supplier, contract = contract_case
    whole = financial_entry(contract, "COMMITMENT", "100", "NE-WHOLE")
    part = financial_entry(contract, "COMMITMENT", "100", "NE-PART")
    financial_entry(contract, "REVERSAL", "100", "EST-WHOLE", reversal_of=whole)
    financial_entry(contract, "REVERSAL", "40", "EST-PART", reversal_of=part)
    client.force_login(actor)
    html = client.get(reverse("management:contract-detail", args=[contract.pk])).content.decode()
    assert f"?reversal_of={whole.pk}" not in html
    assert f"?reversal_of={part.pk}" in html


def test_over_reversal_refusal_states_the_amount_left(contract_case):
    from core.localization import format_money

    _actor, _supplier, contract = contract_case
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-1")
    financial_entry(contract, "REVERSAL", "70", "EST-1", reversal_of=commitment)
    with pytest.raises(ValidationError) as refused:
        financial_entry(contract, "REVERSAL", "50", "EST-2", reversal_of=commitment)
    assert format_money(Decimal("30")) in " ".join(refused.value.messages)


def _clone(obj, **changes):
    """A copy saved without the model guards: the same action code in another plan."""
    values = {f.attname: getattr(obj, f.attname) for f in obj._meta.concrete_fields if f.name != "id"}
    for name, value in changes.items():
        values.pop(name + "_id", None)
        values[name] = value
    copy = type(obj)(**values)
    type(obj).objects.bulk_create([copy])
    return copy


def test_csv_ambiguous_budget_line_with_a_category_does_not_ask_for_one(planning_case, unit, user_factory):
    item, _other, actor, header = _two_line_import_case(planning_case, unit, user_factory, second_category="")
    revision = item.plan_revision
    plan = _clone(
        m.ICTPlan.objects.get(pk=revision.plan_id),
        code="OTHER-PLAN",
        slug="other-plan",
        kind="TACTICAL",
        unit=unit,
        current_revision=None,
    )
    twin_revision = _clone(m.ICTPlanRevision.objects.get(pk=revision.pk), plan=plan, state="APPROVED")
    m.ICTPlan.objects.filter(pk=plan.pk).update(current_revision=twin_revision)
    action = _clone(m.PlanningAction.objects.get(pk=item.action_id), plan_revision=twin_revision)
    _clone(m.PlanningBudgetItem.objects.get(pk=item.pk), plan_revision=twin_revision, action=action)
    row = f"COMMITMENT;NE-1;{TODAY};10;TAX-9;Licences;{item.action.code};{item.category};{item.fiscal_year}"
    error = _import_preview(actor, header, row)
    assert error.startswith("Several budget items match") and "category" not in error


# Contracts audit W3-3: projections ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "start", "end"),
    [
        ("100", date(YEAR, 1, 1), date(YEAR, 12, 31)),
        ("200", date(YEAR, 1, 1), date(YEAR, 3, 31)),
        ("20000", date(YEAR, 1, 1), date(YEAR, 12, 31)),
        ("2600", date(YEAR, 1, 1), date(YEAR + 1, 12, 31)),
    ],
)
def test_the_contract_schedule_spreads_rounding_so_the_term_adds_up(unit, value, start, end):
    contract = _contract(unit, value=value, start=start, end=end)
    cells = [
        cell
        for year in range(start.year, end.year + 1)
        for cell in finance.contract_schedule(contract, year, actual={}, overrides={})
    ]
    assert sum(cell["value"] for cell in cells) == Decimal(value)
    generated = [cell["value"] for cell in cells if cell["kind"] == "generated"]
    assert max(generated) - min(generated) <= Decimal("0.01")


def test_a_fully_committed_uneven_contract_raises_no_commitment_alert(unit, user_factory):
    appropriation = _appropriation(unit, amount="100000")
    contract = _contract(unit, value="200", start=date(YEAR, 1, 1), end=date(YEAR, 3, 31), number="RND-1")
    financial_entry(contract, "COMMITMENT", "200", "NE-1", appropriation=appropriation)
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    assert not [alert for alert in finance.alerts(reader, YEAR) if alert["kind"] == "commitment"]


def test_an_adjusted_month_outside_the_dated_term_reaches_the_projection(unit, user_factory):
    late = _contract(unit, start=date(YEAR - 1, 1, 1), end=date(YEAR - 1, 12, 31), number="LATE-1")
    m.FinancialForecast.objects.create(contract=late, period=date(YEAR, 3, 1), amount=Decimal("700"))
    supplier = m.Supplier.objects.create(legal_name="No dates")
    undated = m.Contract.objects.create(
        number="NODATES-1", year=YEAR, object="x", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=undated, instrument_type="ORIGINAL", sequence=0, value=Decimal("1200")
    )
    m.FinancialForecast.objects.create(contract=undated, period=date(YEAR, 3, 1), amount=Decimal("300"))
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    rows = {row["object"].pk: row for row in finance.accrual_rows(reader, YEAR) if row["group"] == "contract"}
    assert set(rows) == {late.pk, undated.pk}
    assert (rows[late.pk]["cells"][2]["kind"], rows[late.pk]["cells"][2]["value"]) == (
        "override",
        Decimal("700"),
    )
    assert finance.projection(reader, YEAR, finance.ACCRUAL)["total"] == Decimal("1000")


def _procurement_with_lots(planning_case, *, lots=1):
    from tests.support.planning_value import investment, lot, procurement

    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment, amount=60000)
    for number in range(2, lots + 1):
        lot(manager, record, number=number)
    return manager, record, record.allocations.get().fiscal_year


def test_an_awarded_contract_without_a_schedule_leaves_the_allocation_in_the_pipeline(planning_case):
    # Lot 2 still open: the procurement is not contracted yet.
    manager, record, year = _procurement_with_lots(planning_case, lots=2)
    supplier = m.Supplier.objects.create(legal_name="Awardee")
    contract = m.Contract.objects.create(
        number="AWARD-0", year=year, object="Lot", supplier=supplier, unit=record.demand.unit
    )
    m.ProcurementLot.objects.filter(procurement=record, number=1).update(state="AWARDED", contract=contract)
    [row] = finance._pipeline_rows(manager, year)
    assert sum(cell["value"] for cell in row["cells"]) == Decimal("60000")


def test_awarding_one_lot_of_two_keeps_the_rest_of_the_allocation_in_the_pipeline(planning_case):
    manager, record, year = _procurement_with_lots(planning_case, lots=2)
    contract = _contract(record.demand.unit, value="20000", number="LOT-1")
    m.ProcurementLot.objects.filter(procurement=record, number=1).update(state="AWARDED", contract=contract)
    [row] = finance._pipeline_rows(manager, year)
    assert sum(cell["value"] for cell in row["cells"]) == Decimal("40000")
    data = finance.projection(manager, year, finance.ACCRUAL)
    assert [group[0] for group in data["groups"]] == ["contract", "pipeline"]
    assert data["total"] == Decimal("60000")


def test_a_pending_allocation_lifts_the_projection_cap_only_for_its_year(planning_case):
    from governance.services import contracts as contract_service
    from governance.services import planning_value as value
    from tests.support.planning_value import investment, procurement

    manager, *_, need, _revision, action = planning_case
    _, assessment, *_ = investment(planning_case)
    item = action.budget_items.get()
    record = procurement(planning_case, assessment, amount=60000)
    value.save_record(manager, record, {"state": "SELECTION"})
    supplier = m.Supplier.objects.create(legal_name="Awarded supplier")
    contract = m.Contract.objects.create(
        number="PROJ-YEAR", year=item.fiscal_year, object="Service", supplier=supplier, unit=need.unit
    )
    m.ProcurementLot.objects.filter(procurement=record).update(state="AWARDED", contract=contract)
    allocation = record.allocations.get()

    def pending(fiscal_year):
        m.PlanningProcurementAllocation.objects.bulk_create(
            [
                m.PlanningProcurementAllocation(
                    procurement=record,
                    assessment=allocation.assessment,
                    budget_item=None,
                    action=action,
                    fiscal_year=fiscal_year,
                    amount=Decimal("1"),
                    scope=allocation.scope,
                )
            ]
        )

    def commit(amount, reference):
        return m.FinancialEntry.objects.create(
            budget_exception_reason="Explicit isolated test exception.",
            contract=contract,
            entry_type="COMMITMENT",
            reference=reference,
            amount=Decimal(amount),
            occurred_on=timezone.localdate(),
            fiscal_year=item.fiscal_year,
            budget_item=item,
        )

    # An allocation of next year awaiting distribution keeps this year's projection as the cap.
    pending(item.fiscal_year + 1)
    assert contract_service.procurement_projection(contract, item) is not None
    with pytest.raises(ValidationError, match="procurement projected"):
        commit("60000.01", "NE-OVER")
    commit("50000", "NE-1")
    # One of this year lifts it, and the contract's own procurement no longer reserves the item against it.
    pending(item.fiscal_year)
    assert contract_service.procurement_projection(contract, item) is None
    commit("50000", "NE-2")


def test_an_allocation_before_the_expected_start_year_is_flagged(planning_case):
    from governance.services import planning_assurance as assurance

    _manager, record, year = _procurement_with_lots(planning_case)
    flag = f"for {year} falls before the expected contract start"
    assert not [issue for issue in assurance.procurement_issues(record) if flag in issue]
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year + 1, 3, 1))
    record.refresh_from_db()
    assert [issue for issue in assurance.procurement_issues(record) if flag in issue]


def test_an_allocation_before_the_expected_start_year_blocks_supplier_selection(planning_case):
    from governance.services import planning_value as value

    manager, record, year = _procurement_with_lots(planning_case)
    _grant_every_capability(manager)
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year + 1, 3, 1))
    record.refresh_from_db()
    # The last moment to fix it: allocations are fixed from supplier selection on.
    with pytest.raises(ValidationError, match="falls before the expected contract start"):
        value.save_record(manager, record, {"state": "SELECTION"})
    assert m.PlanningProcurement.objects.get(pk=record.pk).state != "SELECTION"


def _grant_every_capability(user):
    role = AccessRole.objects.create(code="W33_ALL", name="Every capability")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)


def test_a_later_expected_start_does_not_block_the_award_after_supplier_selection(planning_case):
    from governance.services import planning_assurance as assurance
    from governance.services import planning_value as value

    manager, record, year = _procurement_with_lots(planning_case)
    _grant_every_capability(manager)
    value.save_record(manager, record, {"state": "SELECTION"})
    # Allocations are fixed from supplier selection on: the flag no longer applies.
    m.PlanningProcurement.objects.filter(pk=record.pk).update(expected_start=date(year + 1, 3, 1))
    record.refresh_from_db()
    assert not [issue for issue in assurance.procurement_issues(record) if "expected contract start" in issue]
    contract = _contract(record.demand.unit, number="LATE-START")
    value.award_lot(manager, record.lots.get(), contract, "Best bid")
    assert m.PlanningProcurement.objects.get(pk=record.pk).state == "CONTRACTED"


def test_a_contracted_procurement_stays_in_the_pipeline_until_its_contract_has_a_schedule(
    planning_case, monkeypatch
):
    from governance.services import planning_value as value

    manager, record, year = _procurement_with_lots(planning_case)
    monkeypatch.setattr(finance, "current_month", lambda: date(year, 1, 1))
    _grant_every_capability(manager)
    supplier = m.Supplier.objects.create(legal_name="Awardee")
    contract = m.Contract.objects.create(
        number="SINGLE-1", year=year, object="Lot", supplier=supplier, unit=record.demand.unit
    )
    value.save_record(manager, record, {"state": "SELECTION"})
    value.award_lot(manager, record.lots.get(), contract, "Best bid")
    assert m.PlanningProcurement.objects.get(pk=record.pk).state == "CONTRACTED"
    data = finance.projection(manager, year, finance.ACCRUAL)
    assert data["total"] == Decimal("60000")
    assert [group[0] for group in data["groups"]] == ["pipeline"]
    # Once the contract has a valued, dated instrument, its schedule takes over.
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(year, 1, 1),
        end_date=date(year, 12, 31),
        value=Decimal("50000"),
    )
    assert finance._pipeline_rows(manager, year) == []


def test_the_payment_term_moves_each_accrual_month_by_whole_months(unit, user_factory, monkeypatch):
    assert finance.payment_month(date(YEAR, 1, 1), 30) == date(YEAR, 2, 1)
    assert finance.payment_month(date(YEAR, 2, 1), 30) == date(YEAR, 3, 1)
    assert finance.payment_month(date(YEAR, 1, 1), 0) == date(YEAR, 1, 1)
    assert finance.payment_month(date(YEAR, 1, 1), 31) == date(YEAR, 3, 1)
    year = YEAR + 1
    monkeypatch.setattr(finance, "current_month", lambda: date(year, 1, 1))
    _contract(unit, start=date(year, 1, 1), end=date(year, 12, 31), number="TERM-1")
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    totals = finance.projection(reader, year, finance.CASH)["totals"]
    assert totals[:3] == [Decimal(0), Decimal("1000"), Decimal("1000")]


def test_the_ledger_sorts_by_the_signed_amount_it_shows(client, unit, user_factory):
    appropriation = _appropriation(unit)
    contract = _contract(unit, number="SORT-1")
    big = financial_entry(contract, "COMMITMENT", "100", "NE-BIG", appropriation=appropriation)
    financial_entry(contract, "COMMITMENT", "30", "NE-SMALL", appropriation=appropriation)
    financial_entry(contract, "REVERSAL", "50", "ES-HALF", appropriation=appropriation, reversal_of=big)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    for sort, expected in (
        ("amount", ["ES-HALF", "NE-SMALL", "NE-BIG"]),
        ("-amount", ["NE-BIG", "NE-SMALL", "ES-HALF"]),
    ):
        page = client.get(reverse("management:finance-entry-list"), {"sort": sort}).context["page"]
        assert [entry.reference for entry in page] == expected


def test_the_appropriation_api_lists_totals_in_the_same_queries_for_more_rows(client, unit, user_factory):
    """S03-18: authorized and available come from appropriation_rows for the whole page."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    url = "/api/v1/management/finance/appropriations/"

    def add(start, count):
        for index in range(start, start + count):
            appropriation = _appropriation(unit, code=f"AP-{index:02}")
            _movement(appropriation, m.MovementKind.SUPPLEMENT, "50", reference=f"M-{index}")
            _direct(supplier, appropriation, "COMMITMENT", "30", f"NE-{index}")

    def listed():
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
        assert response.status_code == 200
        return response.json()["results"], len(queries)

    add(0, 2)
    rows, few = listed()
    add(2, 4)
    rows, many = listed()
    assert many == few
    assert {(row["authorized"], row["available"]) for row in rows} == {("1050.0000", "1020.0000")}
    detail = client.get(f"{url}{rows[0]['id']}/").json()
    assert (detail["authorized"], detail["available"]) == ("1050.0000", "1020.0000")


def test_the_ledger_import_has_its_own_row_and_time_limits(unit, user_factory, settings):
    """S03-10/S02-16 (user decision): the file holds the global locks, so its rows and time are bounded by the
    ledger's own limits, not the contract import's; past either, nothing is kept."""
    _appropriation(unit)
    m.Supplier.objects.create(legal_name="Direct supplier", tax_id="TAX-1", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;supplier_tax_id;description;appropriation"
    content = "\n".join(
        [header, *(f"COMMITMENT;NE-{index};{TODAY};10;TAX-1;Licences;IT-01" for index in range(3))]
    ).encode()
    # Defaults that fit the files each import accepts (docs/reference/configuration.md).
    assert (
        settings.LEDGER_IMPORT_MAX_ROWS,
        settings.LEDGER_IMPORT_MAX_SECONDS,
        settings.IMPORT_MAX_SECONDS,
    ) == (
        2500,
        45,
        120,
    )
    settings.LEDGER_IMPORT_MAX_ROWS = 2
    with pytest.raises(ValidationError, match="Import at most 2 entries at a time."):
        finance_imports.import_entries(actor, content, commit=True)
    settings.LEDGER_IMPORT_MAX_ROWS = 3
    settings.LEDGER_IMPORT_MAX_SECONDS = 0.000001
    with pytest.raises(ValidationError, match="Split it into smaller files."):
        finance_imports.import_entries(actor, content, commit=True)
    assert not m.FinancialEntry.objects.exists()
    # The contract import's limits do not bound the ledger import.
    settings.LEDGER_IMPORT_MAX_SECONDS = 60
    settings.MAX_IMPORT_ROWS = 1
    settings.IMPORT_MAX_SECONDS = 0.000001
    results = finance_imports.import_entries(actor, content, commit=True)
    assert not [result for result in results if result["error"]]
    assert m.FinancialEntry.objects.count() == 3


@pytest.mark.django_db(transaction=True)
def test_a_kept_ledger_import_is_not_refused_when_its_task_sync_outlasts_the_deadline(
    unit, user_factory, settings, monkeypatch
):
    """W3-12 review: the deadline bounds the import, not its commit or the task sync that follows it."""
    import time

    from django.contrib.auth import get_user_model

    from work import reconciliation

    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    contract = m.Contract.objects.create(
        number="SYNC-1",
        year=YEAR,
        object="Service",
        supplier=m.Supplier.objects.create(legal_name="S"),
        unit=unit,
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(YEAR, 1, 1),
        end_date=date(YEAR, 12, 31),
        value=Decimal("1000"),
    )
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", user=manager, name="Manager")
    synced = []

    def slow_sync(user_ids):
        time.sleep(0.3)  # past the deadline below
        synced.append(get_user_model().objects.filter(pk__in=user_ids).count())
        return {"failures": 0}

    monkeypatch.setattr(reconciliation, "reconcile_responsibilities", slow_sync)
    settings.LEDGER_IMPORT_MAX_SECONDS = 0.2
    content = f"entry_type;reference;occurred_on;amount;contract\nCOMMITMENT;NE-1;{TODAY};10;{contract.display_number}"
    content = "\n".join(
        [
            line + (";budget_exception_reason" if i == 0 else ";Isolated test authorization")
            for i, line in enumerate(content.splitlines())
        ]
    )
    results = finance_imports.import_entries(manager, content.encode(), commit=True)
    assert [result["error"] for result in results] == [""]
    assert synced == [1]
    assert m.FinancialEntry.objects.filter(contract=contract, reference="NE-1").exists()


def test_csv_import_finds_a_contract_whose_number_contains_a_slash(unit, user_factory):
    contract = _contract(unit, number="PE-12/2023")
    unnumbered = m.Contract.objects.create(
        number="SLASH/7", object="Service", supplier=contract.supplier, unit=unit
    )
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    header = "entry_type;reference;occurred_on;amount;contract"
    rows = [f"COMMITMENT;NE-1;{TODAY};10;PE-12/2023/{YEAR}", f"COMMITMENT;NE-2;{TODAY};10;SLASH/7"]
    results = finance_imports.import_entries(
        actor,
        "\n".join(
            [header + ";budget_exception_reason", *[row + ";Isolated test authorization" for row in rows]]
        ).encode(),
        commit=True,
    )
    assert [result["error"] for result in results] == ["", ""]
    assert m.FinancialEntry.objects.get(reference="NE-1").contract == contract
    assert m.FinancialEntry.objects.get(reference="NE-2").contract == unnumbered


def test_csv_import_refuses_a_fiscal_year_longer_than_four_digits(unit, user_factory):
    _appropriation(unit)
    m.Supplier.objects.create(legal_name="Direct supplier", tax_id="TAX-1", tax_country="US")
    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    content = (
        "entry_type;reference;occurred_on;amount;fiscal_year;supplier_tax_id;description;appropriation\n"
        f"COMMITMENT;NE-1;{TODAY};10;{'9' * 5000};TAX-1;Licences;IT-01"
    )
    [result] = finance_imports.import_entries(actor, content.encode(), commit=False)
    assert result["error"] == f"Invalid fiscal year: {'9' * 5000}."


def test_a_far_future_entry_date_is_refused_and_an_old_one_keeps_the_pages_up(unit, user_factory, client):
    contract = _contract(unit)
    financial_entry(contract, "COMMITMENT", "100", "NE-1")
    far = m.FinancialEntry(
        contract=contract,
        entry_type="SETTLEMENT",
        amount=Decimal("100"),
        reference="NL-1",
        occurred_on=date(9999, 12, 31),
        fiscal_year=YEAR,
    )
    with pytest.raises(ValidationError) as error:
        far.save()
    assert list(error.value.message_dict) == ["occurred_on"]
    # A row recorded before the bound still reads: it falls due on its own date.
    m.FinancialEntry.objects.bulk_create([far])
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    for name in ("management:finance", "management:finance-cash"):
        assert client.get(reverse(name) + f"?year={YEAR}").status_code == 200, name


def test_editing_direct_entry_preserves_superseded_budget_item(client, unit, user_factory, planning_case):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    appropriation = _appropriation(unit, fiscal_year=item.fiscal_year, amount=str(item.planned_amount))
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    entry = m.FinancialEntry.objects.create(
        supplier=supplier,
        description="Licences",
        budget_item=item,
        entry_type="COMMITMENT",
        amount=Decimal("10"),
        reference="NE-SUPERSEDED",
        occurred_on=date(item.fiscal_year, 1, 10),
        fiscal_year=item.fiscal_year,
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    client.force_login(user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit))
    url = reverse("management:finance-entry-edit", args=[entry.pk])
    response = client.post(
        url,
        {
            "entry_type": "COMMITMENT",
            "supplier": str(supplier.pk),
            "description": "Licences updated",
            "reference": "NE-SUPERSEDED",
            "process_reference": "PROC-1",
            "appropriation": str(appropriation.pk),
            "budget_item": str(item.pk),
            "fiscal_year": str(item.fiscal_year),
            "amount": "10.0000",
            "occurred_on": date(item.fiscal_year, 1, 10).isoformat(),
            "notes": "Updated notes",
        },
    )
    assert response.status_code == 302, getattr(response.context.get("form"), "errors", None)
    entry.refresh_from_db()
    assert entry.description == "Licences updated"
    assert entry.notes == "Updated notes"


def test_financial_forms_validate_missing_target_or_reversal_before_permission_denied(
    unit, user_factory, planning_case
):
    from django.core.exceptions import PermissionDenied

    from governance.forms import DirectFinancialEntryForm, FinancialEntryForm
    from governance.services.finance import ledger_appropriations_for

    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    appropriation = _appropriation(unit, code="FORM-AP", fiscal_year=item.fiscal_year)
    supplier = m.Supplier.objects.create(legal_name="Form supplier")
    contract = _contract(unit, number="FORM-CON")
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-FORM")

    executor = user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit)
    scoped = ledger_appropriations_for(executor, "create")

    missing_target = DirectFinancialEntryForm(
        data={
            "entry_type": "COMMITMENT",
            "supplier": str(supplier.pk),
            "description": "Missing target",
            "reference": "NE-MISSING-TARGET",
            "amount": "10",
            "occurred_on": TODAY.isoformat(),
        },
        appropriations=scoped,
        user=executor,
    )
    assert not missing_target.is_valid()
    assert "appropriation" in missing_target.errors

    unlinked_item = DirectFinancialEntryForm(
        data={
            "entry_type": "COMMITMENT",
            "supplier": str(supplier.pk),
            "budget_item": str(item.pk),
            "description": "Unlinked budget item",
            "reference": "NE-UNLINKED-ITEM",
            "amount": "10",
            "occurred_on": TODAY.isoformat(),
            "fiscal_year": str(item.fiscal_year),
        },
        appropriations=scoped,
        user=executor,
    )
    assert not unlinked_item.is_valid()
    assert "appropriation" in unlinked_item.errors

    payment_officer = user_factory(role=Role.PAYMENT_OFFICER, unit=unit)
    reversal_missing_source = FinancialEntryForm(
        data={
            "entry_type": "REVERSAL",
            "reference": "EST-NO-SOURCE",
            "amount": "10",
            "occurred_on": TODAY.isoformat(),
        },
        instance=m.FinancialEntry(contract=contract),
        user=payment_officer,
    )
    assert not reversal_missing_source.is_valid()
    assert "reversal_of" in reversal_missing_source.errors

    # A valid-unit unauthorized reversal still raises PermissionDenied.
    forbidden_reversal = FinancialEntryForm(
        data={
            "entry_type": "REVERSAL",
            "reversal_of": str(commitment.pk),
            "reference": "EST-FORBIDDEN",
            "amount": "10",
            "occurred_on": TODAY.isoformat(),
        },
        instance=m.FinancialEntry(contract=contract),
        user=payment_officer,
    )
    with pytest.raises(PermissionDenied):
        forbidden_reversal.is_valid()

    # Valid-unit unauthorized direct commitment reversal still raises PermissionDenied.
    direct_commitment = _direct(supplier, appropriation, "COMMITMENT", "50", "NE-DIR-FORB")
    forbidden_direct = DirectFinancialEntryForm(
        data={
            "entry_type": "REVERSAL",
            "reversal_of": str(direct_commitment.pk),
            "supplier": str(supplier.pk),
            "appropriation": str(appropriation.pk),
            "description": "Unauthorized commitment reversal",
            "reference": "EST-FORBIDDEN-DIR",
            "amount": "10",
            "occurred_on": TODAY.isoformat(),
        },
        appropriations=ledger_appropriations_for(payment_officer, "create"),
        user=payment_officer,
    )
    with pytest.raises(PermissionDenied):
        forbidden_direct.is_valid()
