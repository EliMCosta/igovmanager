"""Finance API unit scope: a write is authorized for the unit of the record's resulting state, and reads
list what the pages show."""

import re
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance import models as m
from governance.models import ImportBatch
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry
from tests.support.contract_integrity import measured_contract as _measured_contract
from tests.support.planning_helpers import month_period
from tests.support.planning_workspace import planning_case as _planning_case

contract_case = _contract_case
measured_contract = _measured_contract
planning_case = _planning_case

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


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


YEAR = timezone.localdate().year
FORECASTS = "/api/v1/management/finance/forecasts/"


def _contract(unit, number="F-1"):
    supplier = m.Supplier.objects.create(legal_name=f"Supplier {number}")
    contract = m.Contract.objects.create(
        number=number, year=YEAR, object="Service", supplier=supplier, unit=unit
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(YEAR, 1, 1),
        end_date=date(YEAR, 12, 31),
        value=Decimal("12000"),
    )
    return contract


def _forecast(unit, number="F-1"):
    return m.FinancialForecast.objects.create(
        contract=_contract(unit, number), period=date(YEAR, 3, 1), amount=Decimal("500")
    )


def test_forecast_patch_cannot_move_it_to_another_units_appropriation(client, unit, other_unit, user_factory):
    forecast = _forecast(unit)
    theirs = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=other_unit, code="THEIRS", name="IT", initial_amount=Decimal("1000")
    )
    supplier = m.Supplier.objects.create(legal_name="Any supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))  # unit A only

    # Control: a direct forecast aimed at the other unit's appropriation is refused on create.
    created = client.post(
        FORECASTS,
        {
            "period": f"{YEAR}-04-01",
            "amount": "10",
            "appropriation": str(theirs.pk),
            "supplier": str(supplier.pk),
            "description": "x",
        },
        content_type="application/json",
    )
    response = client.patch(
        f"{FORECASTS}{forecast.pk}/",
        {
            "contract": None,
            "appropriation": str(theirs.pk),
            "supplier": str(supplier.pk),
            "description": "injected",
        },
        content_type="application/json",
    )

    assert created.status_code == 400
    assert response.status_code == 400
    forecast.refresh_from_db()
    assert forecast.contract_id and forecast.appropriation_id is None and forecast.description == ""


def test_forecast_patch_of_amount_on_own_units_contract_still_works(client, unit, user_factory):
    forecast = _forecast(unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    response = client.patch(f"{FORECASTS}{forecast.pk}/", {"amount": "700"}, content_type="application/json")

    assert response.status_code == 200
    forecast.refresh_from_db()
    assert forecast.amount == Decimal("700")


# Relations are limited to the user's write scope before model validation, so a refusal never says
# whether a record of another unit exists or what its balances are.

MOVEMENTS = "/api/v1/management/finance/movements/"
ENTRIES = "/api/v1/management/finance/entries/"
CONTRACT_ENTRIES = "/api/v1/portfolio/contracts/financial-entries/"


@pytest.mark.parametrize("resource", ["financial-execution", "payments"])
def test_direct_entry_operators_can_read_their_ledger_without_budget_management(
    client, unit, other_unit, user_factory, resource
):
    role = AccessRole.objects.create(code="ENTRY_OPERATOR", name="Ledger operator")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[f"governance.{resource}.{action}" for action in ("read", "create", "update")]
        )
    )
    operator = user_factory(role=role, unit=unit)
    _, _, entry = _theirs(unit)
    other_appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=other_unit, code="OTHER-READ", name="IT", initial_amount=Decimal("1000")
    )
    other_entry = m.FinancialEntry.objects.create(
        supplier=entry.supplier,
        appropriation=other_appropriation,
        description="Foreign entry",
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE-OTHER-READ",
        occurred_on=timezone.localdate(),
        fiscal_year=YEAR,
        budget_exception_reason="Explicit isolated test exception.",
    )
    client.force_login(operator)
    response = client.get(ENTRIES)
    assert response.status_code == 200, response.content
    assert [row["id"] for row in response.json()["results"]] == [str(entry.pk)]
    assert client.get(f"{ENTRIES}{entry.pk}/").status_code == 200
    assert client.get(f"{ENTRIES}{other_entry.pk}/").status_code == 404
    assert client.get("/api/v1/management/finance/appropriations/").status_code == 403


def test_direct_entry_authorizes_the_appropriation_derived_from_its_budget_item(
    client, unit, user_factory, planning_case
):
    from tests.support.financial_permissions import grant_financial_operator

    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year, unit=unit, code="DERIVED", name="IT", initial_amount=Decimal("10000")
    )
    type(item).objects.filter(pk=item.pk).update(appropriation=appropriation)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    operator = user_factory(role=None)
    grant_financial_operator(operator, unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    client.force_login(operator)
    response = _post(
        client,
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "budget_item": str(item.pk),
            "description": "Direct cost",
            "entry_type": "COMMITMENT",
            "reference": "DERIVED-ENTRY",
            "amount": "10",
            "occurred_on": date(item.fiscal_year, 1, 1).isoformat(),
            "fiscal_year": item.fiscal_year,
        },
    )
    assert response.status_code == 201, response.content
    assert response.json()["appropriation"] == str(appropriation.pk)


def _post(client, url, payload):
    return client.post(url, payload, content_type="application/json")


def _detail(response):
    return str(response.json()["error"]["detail"])


def _same_refusal(foreign, missing, foreign_pk, missing_pk):
    """A foreign record is refused exactly like a random identifier, with nothing from its balances."""
    assert foreign.status_code == missing.status_code == 400
    body = _detail(foreign)
    assert "does not exist" in body and "Available" not in body
    assert body.replace(str(foreign_pk), "PK") == _detail(missing).replace(str(missing_pk), "PK")


def _direct_entry(supplier, appropriation, reference, entry_type="COMMITMENT", amount="100", **extra):
    return {
        "supplier": str(supplier.pk),
        "appropriation": str(appropriation),
        "description": "probe",
        "entry_type": entry_type,
        "reference": reference,
        "occurred_on": timezone.localdate().isoformat(),
        "amount": amount,
        **extra,
    }


def _theirs(other_unit):
    theirs = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=other_unit, code="THEIRS", name="IT", initial_amount=Decimal("777")
    )
    supplier = m.Supplier.objects.create(legal_name="Their supplier")
    commitment = m.FinancialEntry.objects.create(
        budget_exception_reason="Explicit isolated test exception.",
        supplier=supplier,
        appropriation=theirs,
        description="x",
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE-THEIRS",
        occurred_on=timezone.localdate(),
        fiscal_year=YEAR,
    )
    return theirs, supplier, commitment


def test_movement_against_another_units_appropriation_is_refused_like_an_unknown_one(
    client, unit, other_unit, user_factory
):
    theirs, _, _ = _theirs(other_unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    unknown = uuid4()

    def reduce(pk):
        return _post(
            client,
            MOVEMENTS,
            {
                "appropriation": str(pk),
                "kind": "REDUCTION",
                "amount": "999999999",
                "occurred_on": timezone.localdate().isoformat(),
                "reference": "R-1",
                "reason": "probe",
            },
        )

    _same_refusal(reduce(theirs.pk), reduce(unknown), theirs.pk, unknown)


def test_transfer_to_another_units_appropriation_is_refused_like_an_unknown_target(
    client, unit, other_unit, user_factory
):
    mine = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="MINE", name="IT", initial_amount=Decimal("1000")
    )
    theirs = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR + 1, unit=other_unit, code="THEIRS", name="IT", initial_amount=Decimal("777")
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    unknown = uuid4()

    def transfer(pk):
        return _post(
            client,
            MOVEMENTS,
            {
                "appropriation": str(mine.pk),
                "kind": "TRANSFER",
                "target": str(pk),
                "amount": "1",
                "occurred_on": timezone.localdate().isoformat(),
                "reference": "T-1",
                "reason": "probe",
            },
        )

    foreign, missing = transfer(theirs.pk), transfer(unknown)
    _same_refusal(foreign, missing, theirs.pk, unknown)
    assert "fiscal year" not in foreign.content.decode()


def test_direct_entry_on_another_units_appropriation_is_refused_like_an_unknown_one(
    client, unit, other_unit, user_factory
):
    theirs, supplier, _ = _theirs(other_unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    unknown = uuid4()

    foreign = _post(client, ENTRIES, _direct_entry(supplier, theirs.pk, "NE-X", amount="999999999"))
    missing = _post(client, ENTRIES, _direct_entry(supplier, unknown, "NE-X", amount="999999999"))

    _same_refusal(foreign, missing, theirs.pk, unknown)


def test_direct_reversal_of_another_units_entry_is_refused_like_an_unknown_one(
    client, unit, other_unit, user_factory
):
    theirs, supplier, commitment = _theirs(other_unit)
    mine = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="MINE", name="IT", initial_amount=Decimal("1000")
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    unknown = uuid4()

    def reverse(pk):
        return _post(
            client,
            ENTRIES,
            _direct_entry(
                supplier, mine.pk, "EST-X", entry_type="REVERSAL", amount="999", reversal_of=str(pk)
            ),
        )

    _same_refusal(reverse(commitment.pk), reverse(unknown), commitment.pk, unknown)
    assert not commitment.reversals.exists()


def test_direct_entry_budget_item_of_another_units_appropriation_is_refused(
    client, unit, other_unit, user_factory, planning_case
):
    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    theirs = m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=other_unit,
        code="THEIRS",
        name="IT",
        initial_amount=Decimal("7777"),
    )
    type(item).objects.filter(pk=item.pk).update(appropriation=theirs)
    mine = m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year, unit=unit, code="MINE", name="IT", initial_amount=Decimal("10")
    )
    supplier = m.Supplier.objects.create(legal_name="Any supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    response = client.post(
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "appropriation": str(mine.pk),
            "budget_item": str(item.pk),
            "description": "probe",
            "budget_exception_reason": "Explicit isolated test exception.",
            "entry_type": "COMMITMENT",
            "reference": "NE-ITEM",
            "occurred_on": timezone.localdate().isoformat(),
            "amount": "999999999",
            "fiscal_year": item.fiscal_year,
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    assert "does not exist" in response.content.decode() and "7,777" not in response.content.decode()


def test_contract_entry_on_another_units_contract_is_refused_like_an_unknown_one(
    client, unit, other_unit, user_factory
):
    foreign_contract = _contract(other_unit, "FOREIGN")
    for kind, amount, reference in (("COMMITMENT", "700", "NE-1"), ("SETTLEMENT", "300", "NL-1")):
        m.FinancialEntry.objects.create(
            budget_exception_reason="Explicit isolated test exception.",
            contract=foreign_contract,
            entry_type=kind,
            amount=Decimal(amount),
            reference=reference,
            occurred_on=timezone.localdate(),
            fiscal_year=YEAR,
        )
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    unknown = uuid4()

    def pay(pk):
        return _post(
            client,
            CONTRACT_ENTRIES,
            {
                "contract": str(pk),
                "budget_exception_reason": "Explicit isolated test exception.",
                "entry_type": "PAYMENT",
                "reference": "OB-X",
                "occurred_on": timezone.localdate().isoformat(),
                "amount": "999999",
            },
        )

    foreign, missing = pay(foreign_contract.pk), pay(unknown)

    assert foreign.status_code == missing.status_code == 400
    # Only the detail can carry a balance; it names the requested id, a random UUID that may contain "300".
    assert "300" not in _detail(foreign).replace(str(foreign_contract.pk), "PK")
    assert _detail(foreign).replace(str(foreign_contract.pk), "PK") == _detail(missing).replace(
        str(unknown), "PK"
    )


def test_confirming_an_import_batch_without_access_answers_the_same_for_any_identifier(client, user_factory):
    uploader = user_factory(role=Role.CONTRACT_MANAGER)
    batch = ImportBatch.objects.create(
        original_name="c.csv", source_hash="4" * 64, source_content=b"x", uploaded_by=uploader, summary={}
    )
    client.force_login(user_factory(role=Role.VIEWER))

    existing = client.post(f"/api/v1/operation/imports/{batch.pk}/confirm/")
    missing = client.post(f"/api/v1/operation/imports/{uuid4()}/confirm/")

    assert existing.status_code == missing.status_code == 403


def test_direct_entry_patch_cannot_clear_the_reversal_link(client, unit, user_factory):
    mine = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="MINE", name="IT", initial_amount=Decimal("1000")
    )
    supplier = m.Supplier.objects.create(legal_name="Our supplier")
    entry = {"supplier": supplier, "appropriation": mine, "occurred_on": timezone.localdate()}
    commitment = m.FinancialEntry.objects.create(
        budget_exception_reason="Explicit isolated test exception.",
        **entry,
        description="x",
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE",
        fiscal_year=YEAR,
    )
    reversal = m.FinancialEntry.objects.create(
        budget_exception_reason="Explicit isolated test exception.",
        **entry,
        description="x",
        entry_type="REVERSAL",
        amount=Decimal("10"),
        reference="EST",
        fiscal_year=YEAR,
        reversal_of=commitment,
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    response = client.patch(
        f"{ENTRIES}{reversal.pk}/", {"reversal_of": None}, content_type="application/json"
    )

    assert response.status_code == 400
    reversal.refresh_from_db()
    assert reversal.reversal_of_id == commitment.pk


def test_contract_reader_sees_the_adjusted_months_of_the_contracts_it_reads(unit, other_unit, user_factory):
    from governance.services import finance

    contract = _contract(unit, "MIX-1")  # 12000 over the year: 1000 a month
    m.FinancialForecast.objects.create(contract=contract, period=date(YEAR, 3, 1), amount=Decimal("5000"))
    # Reads the contracts of `unit` as their manager, budget only at `other_unit`.
    user = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=user, role_id=Role.BUDGET_MANAGER, unit=other_unit)
    [row] = [row for row in finance.accrual_rows(user, YEAR) if row["group"] == "contract"]
    assert row["cells"][2]["value"] == Decimal("5000")
    assert row["cells"][2]["kind"] == finance.contract_schedule(contract, YEAR)[2]["kind"] == "override"


def test_contract_inspector_reads_suppliers_in_the_api_as_on_the_page(client, unit, user_factory):
    supplier = m.Supplier.objects.create(legal_name="Inspected supplier")
    m.Contract.objects.create(number="9", year=YEAR, object="Obj", supplier=supplier, unit=unit)
    client.force_login(user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit))
    assert client.get(reverse("management:supplier-list")).status_code == 200
    response = client.get("/api/v1/portfolio/suppliers/")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [str(supplier.pk)]


def test_contract_reader_reads_the_contract_ledger_in_the_api_as_on_the_page(client, unit, user_factory):
    contract = _contract(unit, "L-1")
    financial_entry(contract, "COMMITMENT", "500", "NE-LEDGER-VISIBLE")
    role = AccessRole.objects.create(code="CONTRACT_READER_ONLY", name="Contract reader only")
    role.capabilities.set(Capability.objects.filter(code="contracts.records.read"))
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    assert "NE-LEDGER-VISIBLE" in client.get(reverse("management:contract-detail", args=[contract.pk])).text
    response = client.get("/api/v1/portfolio/contracts/financial-entries/")
    assert response.status_code == 200
    assert [row["reference"] for row in response.json()["results"]] == ["NE-LEDGER-VISIBLE"]


def test_receiving_unit_lists_an_incoming_transfer_and_the_page_names_its_origin(
    client, unit, other_unit, user_factory
):
    source = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="SOURCE-CODE", name="IT", initial_amount=Decimal("1000")
    )
    target = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=other_unit, code="TARGET-CODE", name="IT", initial_amount=Decimal("0")
    )
    transfer = m.BudgetMovement.objects.create(
        appropriation=source,
        kind=m.MovementKind.TRANSFER,
        target=target,
        amount=Decimal("300"),
        occurred_on=timezone.localdate(),
        reference="M-1",
        reason="Budget act",
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=other_unit))
    listed = client.get("/api/v1/management/finance/movements/").json()["results"]
    assert [row["id"] for row in listed] == [str(transfer.pk)]
    html = client.get(reverse("management:finance-appropriation-detail", args=[target.pk])).text
    movements = html[html.index("Budget movements") :].split("</table>")[0]
    assert "SOURCE-CODE" in movements


def test_budget_manager_sees_the_approved_monitoring_of_the_contract(
    client, unit, user_factory, measured_contract
):
    actor, contract, current, _previous = measured_contract
    review = m.ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=actor,
        summary="Monitoring analysis.",
        gross_amount=Decimal("1000.00"),
        **month_period(timezone.localdate()),
    )
    review.measurements.add(current)
    m.ContractPerformanceReview.objects.filter(pk=review.pk).update(
        state=m.MeasurementState.APPROVED, approved_by=actor
    )
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    detail = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert [item.pk for item in detail.context["performance_reviews"]] == [review.pk]
    listed = client.get("/api/v1/portfolio/contracts/performance-reviews/").json()["results"]
    assert [row["id"] for row in listed] == [str(review.pk)]


def test_supplier_page_links_list_only_that_suppliers_records(client, unit, user_factory):
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code="IT-01", name="IT", initial_amount=Decimal("1000")
    )
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=reader, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    first = m.Supplier.objects.create(legal_name="Acme")
    second = m.Supplier.objects.create(legal_name="Acme Services")
    for supplier, reference in ((first, "NE-ACME"), (second, "NE-SERVICES")):
        m.FinancialEntry.objects.create(
            budget_exception_reason="Explicit isolated test exception.",
            supplier=supplier,
            appropriation=appropriation,
            description="Licences",
            entry_type="COMMITMENT",
            amount=Decimal("100"),
            reference=reference,
            occurred_on=timezone.localdate(),
            fiscal_year=YEAR,
        )
        m.SupplierEvaluation.objects.create(
            supplier=supplier,
            unit=unit,
            period_start=date(YEAR, 1, 1),
            period_end=date(YEAR, 6, 30),
            quality_score=3,
            timeliness_score=3,
            support_score=3,
            compliance_score=3,
            findings=f"Review of {reference}",
            evaluator=reader,
        )
    client.force_login(reader)
    detail = client.get(reverse("management:supplier-detail", args=[first.pk])).text
    for route, own, other in (
        ("management:finance-entry-list", "NE-ACME", "NE-SERVICES"),
        ("management:supplier-evaluation-list", "Acme", "Acme Services"),
    ):
        path = reverse(route)
        hrefs = re.findall(rf'href="({path}\?[^"]*)"', detail)
        [link] = {href.replace("&amp;", "&") for href in hrefs if "q=" in href or "supplier=" in href}
        listing = client.get(link).text
        assert own in listing and other not in listing


# Create, PATCH, listing scope and DELETE of the three collections that carry a unit through an
# appropriation (appropriations, movements, forecasts).

APPROPRIATIONS = "/api/v1/management/finance/appropriations/"


def _appropriation(unit, code, amount="1000"):
    return m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=unit, code=code, name="IT", initial_amount=Decimal(amount)
    )


def _movement(appropriation):
    return m.BudgetMovement.objects.create(
        appropriation=appropriation,
        kind="SUPPLEMENT",
        amount=Decimal("10"),
        occurred_on=timezone.localdate(),
        reference="MV-1",
        reason="probe",
    )


def _patch(client, url, payload):
    return client.patch(url, payload, content_type="application/json")


def test_creating_a_finance_record_for_another_unit_is_refused_and_stores_nothing(
    client, unit, other_unit, user_factory
):
    theirs = _appropriation(other_unit, "THEIRS")
    foreign_contract = _contract(other_unit, "FOREIGN")
    supplier = m.Supplier.objects.create(legal_name="Any supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    appropriation = _post(
        client,
        APPROPRIATIONS,
        {"fiscal_year": YEAR, "unit": str(other_unit.pk), "code": "NEW", "name": "n", "initial_amount": "10"},
    )
    contract_forecast = _post(
        client, FORECASTS, {"contract": str(foreign_contract.pk), "period": f"{YEAR}-05-01", "amount": "5"}
    )
    direct_forecast = _post(
        client,
        FORECASTS,
        {
            "appropriation": str(theirs.pk),
            "supplier": str(supplier.pk),
            "description": "d",
            "period": f"{YEAR}-05-01",
            "amount": "5",
        },
    )
    movement = _post(
        client,
        MOVEMENTS,
        {
            "appropriation": str(theirs.pk),
            "kind": "SUPPLEMENT",
            "amount": "10",
            "occurred_on": timezone.localdate().isoformat(),
            "reference": "R",
            "reason": "r",
        },
    )

    assert appropriation.status_code == 403
    assert contract_forecast.status_code == direct_forecast.status_code == movement.status_code == 400
    assert not m.BudgetAppropriation.objects.filter(code="NEW").exists()
    assert not m.FinancialForecast.objects.exists() and not m.BudgetMovement.objects.exists()


def test_patching_a_finance_record_of_another_unit_is_refused_like_an_unknown_one(
    client, unit, other_unit, user_factory
):
    theirs = _appropriation(other_unit, "THEIRS")
    foreign_forecast = _forecast(other_unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    appropriation = _patch(client, f"{APPROPRIATIONS}{theirs.pk}/", {"name": "taken over"})
    forecast = _patch(client, f"{FORECASTS}{foreign_forecast.pk}/", {"amount": "1"})
    unknown = _patch(client, f"{FORECASTS}{uuid4()}/", {"amount": "1"})

    assert appropriation.status_code == forecast.status_code == unknown.status_code == 404
    theirs.refresh_from_db()
    foreign_forecast.refresh_from_db()
    assert theirs.name == "IT" and foreign_forecast.amount == Decimal("500")


def test_an_appropriation_patch_cannot_hand_it_to_another_unit(client, unit, other_unit, user_factory):
    mine = _appropriation(unit, "MINE")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    response = _patch(client, f"{APPROPRIATIONS}{mine.pk}/", {"unit": str(other_unit.pk)})

    # Moving it is an update at the other unit too, which the user may not write.
    assert response.status_code == 403, response.content
    mine.refresh_from_db()
    assert mine.unit_id == unit.pk


def test_scope_unit_narrows_direct_and_contract_records_of_a_two_unit_budget_manager(
    client, unit, other_unit, user_factory
):
    user = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=user, role=Role.BUDGET_MANAGER, unit=other_unit)
    mine, theirs = _appropriation(unit, "MINE"), _appropriation(other_unit, "THEIRS")
    supplier = m.Supplier.objects.create(legal_name="Any supplier")
    own_contract_forecast = _forecast(unit)
    direct_forecast = m.FinancialForecast.objects.create(
        appropriation=theirs, supplier=supplier, description="d", period=date(YEAR, 4, 1), amount=Decimal("5")
    )
    own_movement, their_movement = _movement(mine), _movement(theirs)
    their_entry = m.FinancialEntry.objects.create(
        budget_exception_reason="Explicit isolated test exception.",
        supplier=supplier,
        appropriation=theirs,
        description="x",
        entry_type="COMMITMENT",
        amount=Decimal("10"),
        reference="NE-T",
        occurred_on=timezone.localdate(),
        fiscal_year=YEAR,
    )
    client.force_login(user)

    def ids(url, **query):
        return {row["id"] for row in client.get(url, query).json()["results"]}

    assert ids(FORECASTS, scope_unit=unit.pk, scope_mode="own") == {str(own_contract_forecast.pk)}
    assert ids(FORECASTS, scope_unit=other_unit.pk, scope_mode="own") == {str(direct_forecast.pk)}
    assert ids(FORECASTS, scope_unit="all") == {str(own_contract_forecast.pk), str(direct_forecast.pk)}
    assert ids(MOVEMENTS, scope_unit=unit.pk, scope_mode="own") == {str(own_movement.pk)}
    assert ids(MOVEMENTS, scope_unit=other_unit.pk, scope_mode="own") == {str(their_movement.pk)}
    assert ids(ENTRIES, scope_unit=unit.pk, scope_mode="own") == set()
    assert ids(ENTRIES, scope_unit=other_unit.pk, scope_mode="own") == {str(their_entry.pk)}


def test_scope_unit_never_grants_access_to_a_unit_outside_the_budget_managers_scope(
    client, unit, other_unit, user_factory
):
    theirs = _appropriation(other_unit, "THEIRS")
    _movement(theirs)
    _forecast(other_unit, "F-2")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    for url in (APPROPRIATIONS, MOVEMENTS, FORECASTS):
        response = client.get(url, {"scope_unit": str(other_unit.pk), "scope_mode": "own"})
        assert response.status_code == 400
        assert "results" not in response.json()


def test_finance_collections_delete_only_a_forecast_of_the_users_own_scope(
    client, unit, other_unit, user_factory
):
    mine, theirs = _appropriation(unit, "MINE"), _appropriation(other_unit, "THEIRS")
    own_movement, their_movement = _movement(mine), _movement(theirs)
    own_forecast, their_forecast = _forecast(unit), _forecast(other_unit, "F-2")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    # Appropriations are retired and movements corrected, never deleted.
    assert client.delete(f"{APPROPRIATIONS}{mine.pk}/").status_code == 405
    assert client.delete(f"{MOVEMENTS}{own_movement.pk}/").status_code == 405
    assert client.delete(f"{MOVEMENTS}{their_movement.pk}/").status_code == 405
    assert client.delete(f"{FORECASTS}{their_forecast.pk}/").status_code == 404
    assert client.delete(f"{FORECASTS}{uuid4()}/").status_code == 404
    assert m.BudgetAppropriation.objects.filter(pk=mine.pk).exists()
    assert m.BudgetMovement.objects.count() == 2
    assert m.FinancialForecast.objects.filter(pk=their_forecast.pk).exists()

    assert client.delete(f"{FORECASTS}{own_forecast.pk}/").status_code == 204
    assert not m.FinancialForecast.objects.filter(pk=own_forecast.pk).exists()


def test_direct_entry_api_returns_400_for_missing_target_or_unlinked_budget_item(
    client, unit, user_factory, planning_case
):
    from tests.support.financial_permissions import grant_financial_operator

    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    operator = user_factory(role=None)
    grant_financial_operator(operator, unit)
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")
    client.force_login(operator)

    missing_target = _post(
        client,
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "description": "Missing target",
            "entry_type": "COMMITMENT",
            "reference": "NE-NO-TARGET",
            "occurred_on": date(item.fiscal_year, 1, 1).isoformat(),
            "amount": "10",
            "fiscal_year": item.fiscal_year,
        },
    )
    unlinked_item = _post(
        client,
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "budget_item": str(item.pk),
            "description": "Unlinked item",
            "entry_type": "COMMITMENT",
            "reference": "NE-UNLINKED",
            "occurred_on": date(item.fiscal_year, 1, 1).isoformat(),
            "amount": "10",
            "fiscal_year": item.fiscal_year,
        },
    )

    assert missing_target.status_code == 400
    assert unlinked_item.status_code == 400


def test_payment_officer_reversal_without_source_returns_400_while_wrong_kind_returns_403(
    client, unit, user_factory
):
    contract = _contract(unit, "REV-400")
    commitment = financial_entry(contract, "COMMITMENT", "100", "NE-REV")
    appropriation = _appropriation(unit, "PAY-AP")
    supplier = m.Supplier.objects.create(legal_name="Pay supplier")
    direct_commitment = m.FinancialEntry.objects.create(
        budget_exception_reason="Explicit isolated test exception.",
        supplier=supplier,
        appropriation=appropriation,
        description="Direct commitment",
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE-DIR-REV",
        occurred_on=timezone.localdate(),
        fiscal_year=YEAR,
    )
    client.force_login(user_factory(role=Role.PAYMENT_OFFICER, unit=unit))

    direct_missing_source = _post(
        client,
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "appropriation": str(appropriation.pk),
            "description": "Missing reversal_of",
            "entry_type": "REVERSAL",
            "reference": "EST-DIR-NONE",
            "occurred_on": timezone.localdate().isoformat(),
            "amount": "10",
        },
    )
    contract_missing_source = _post(
        client,
        CONTRACT_ENTRIES,
        {
            "contract": str(contract.pk),
            "entry_type": "REVERSAL",
            "reference": "EST-CON-NONE",
            "occurred_on": timezone.localdate().isoformat(),
            "amount": "10",
        },
    )
    direct_forbidden_reversal = _post(
        client,
        ENTRIES,
        {
            "supplier": str(supplier.pk),
            "appropriation": str(appropriation.pk),
            "description": "Unauthorized commitment reversal",
            "entry_type": "REVERSAL",
            "reversal_of": str(direct_commitment.pk),
            "reference": "EST-DIR-403",
            "occurred_on": timezone.localdate().isoformat(),
            "amount": "10",
        },
    )
    contract_forbidden_reversal = _post(
        client,
        CONTRACT_ENTRIES,
        {
            "contract": str(contract.pk),
            "entry_type": "REVERSAL",
            "reversal_of": str(commitment.pk),
            "reference": "EST-CON-403",
            "occurred_on": timezone.localdate().isoformat(),
            "amount": "10",
        },
    )

    assert direct_missing_source.status_code == 400
    assert contract_missing_source.status_code == 400
    assert direct_forbidden_reversal.status_code == 403
    assert contract_forbidden_reversal.status_code == 403
