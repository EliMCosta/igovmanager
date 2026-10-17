"""Finance API unit scope: a write is authorized for the unit of the record's resulting state."""

from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone

from core.models import Role
from governance import models as m

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]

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


def _forecast(unit):
    return m.FinancialForecast.objects.create(
        contract=_contract(unit), period=date(YEAR, 3, 1), amount=Decimal("500")
    )


def test_forecast_patch_cannot_move_it_to_another_units_appropriation(client, unit, other_unit, user_factory):
    forecast = _forecast(unit)
    theirs = m.BudgetAppropriation.objects.create(
        fiscal_year=YEAR, unit=other_unit, code="THEIRS", name="IT", initial_amount=Decimal("1000")
    )
    supplier = m.Supplier.objects.create(legal_name="Any supplier")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))  # unit A only

    # Control: a direct forecast aimed at the other unit is refused on create.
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

    assert created.status_code == 403
    assert response.status_code == 403
    forecast.refresh_from_db()
    assert forecast.contract_id and forecast.appropriation_id is None and forecast.description == ""


def test_forecast_patch_of_amount_on_own_units_contract_still_works(client, unit, user_factory):
    forecast = _forecast(unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    response = client.patch(f"{FORECASTS}{forecast.pk}/", {"amount": "700"}, content_type="application/json")

    assert response.status_code == 200
    forecast.refresh_from_db()
    assert forecast.amount == Decimal("700")
