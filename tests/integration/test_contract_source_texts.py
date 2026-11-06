"""English source texts of contracts, suppliers and finance read as English, and say what the screen does."""

import re
from datetime import date, timedelta
from decimal import Decimal
from html import unescape

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import translation

from core.models import Role
from governance import models as m
from governance.services.oversight import submit_supplier_evaluation
from tests.support.financial_permissions import grant_financial_operator

pytest_plugins = ["tests.support.contracts"]
pytestmark = pytest.mark.django_db


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _page(client, route, *args) -> str:
    return client.get(reverse(route, args=args)).content.decode()


def _labels(html: str, pattern: str) -> list[str]:
    return [_text(found) for found in re.findall(pattern, html, re.S)]


@pytest.fixture
def evaluation_setup(unit, user_factory, contract):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mary", user=manager)
    today = date.today()
    evaluation = m.SupplierEvaluation.objects.create(
        supplier=contract.supplier,
        unit=unit,
        contract=contract,
        evaluator=manager,
        period_start=today - timedelta(days=90),
        period_end=today,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Findings.",
    )
    submit_supplier_evaluation(evaluation, manager, reviewer)
    return manager, reviewer, evaluation


def test_screens_use_plain_english_labels(client, contract, evaluation_setup):
    manager, reviewer, evaluation = evaluation_setup
    client.force_login(manager)

    html = _page(client, "management:supplier-list")
    assert _labels(html, r'<option value="(?:visible|blocked)"[^>]*>([^<]*)<') == [
        "Visible in my scope",
        "Blocked",
    ]
    assert "Legal name, trade name or tax identifier" in html

    description = _labels(
        _page(client, "management:contract-list"), r'<p class="page-header-description">(.*?)</p>'
    )
    assert description and "liability" not in description[0] and "risks" not in description[0]

    html = _page(client, "management:contract-detail", contract.pk)
    headers = _labels(html[html.index('id="contract-monitoring"') :], r"<th[^>]*>(.*?)</th>")[:4]
    assert headers[1] == "Prepared by"

    html = _page(client, "management:contract-review-list")
    assert _labels(html, r'<label class="ui-choice-label" for="review-mine">(.*?)</label>') == [
        "Assigned to me"
    ]

    html = _page(client, "management:supplier-evaluation-list")
    assert "Overdue action" in _labels(html, r'<option value="(?:action-required|overdue)"[^>]*>([^<]*)<')
    assert "Supplier, unit or evaluator" in html

    client.force_login(reviewer)
    html = _page(client, "management:supplier-evaluation-detail", evaluation.pk)
    buttons = _labels(html, r"<button[^>]*>(.*?)</button>")
    assert "Approve evaluation" in buttons and "Approving evaluation" not in buttons


def test_supplier_evaluation_flow_speaks_of_evaluations(client, unit, evaluation_setup):
    _manager, reviewer, evaluation = evaluation_setup
    client.force_login(reviewer)
    html = _page(client, "management:supplier-detail", evaluation.supplier_id)
    assert "Performance evaluations" in html and "Performance assessments" not in html
    html = _page(client, "management:supplier-evaluation-create")
    heading = _labels(html, r"<h1[^>]*>(.*?)</h1>")
    assert heading and "Supplier evaluation" in heading[0] and "assessment" not in heading[0].lower()


def test_record_without_registration_says_so(client, unit, user_factory, contract):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    m.ContractAssignment.objects.create(contract=contract, role="MANAGER", name="Mary", user=manager)
    client.force_login(manager)
    html = _page(client, "management:contract-detail", contract.pk)
    assert "No registration" in html and "No enrollment" not in html


def test_import_row_messages_are_complete_sentences(unit, user_factory):
    from governance.services.finance_imports import parse

    header = "entry_type;reference;occurred_on;amount;appropriation;accrual_month\n"
    with translation.override("en"), pytest.raises(ValidationError) as caught:
        parse((header + "COMMITMENT;NE-1;2026-05-10;100\n").encode())
    assert caught.value.messages == ["Line 2 has 4 fields; 6 were expected."]


def test_import_limit_messages_are_translated(settings):
    from governance.services import imports

    settings.MAX_IMPORT_ROWS = 1
    content = b"number;supplier_name;object\n1;Acme;A\n2;Acme;B\n"
    english = ["CSV exceeds the maximum number of data rows."]
    with translation.override("en"), pytest.raises(imports.ImportLimitExceeded) as caught:
        imports._csv_rows(content)
    assert caught.value.messages == english
    with translation.override("pt-br"), pytest.raises(imports.ImportLimitExceeded) as caught:
        imports._csv_rows(content)
    assert caught.value.messages != english
    token = imports._import_deadline.set(0.0)
    try:
        with translation.override("es"), pytest.raises(imports.ImportLimitExceeded) as caught:
            imports._check_import_time()
    finally:
        imports._import_deadline.reset(token)
    assert caught.value.messages != ["Import processing deadline exceeded."]


def test_forecast_removal_message_follows_the_kind_of_forecast(client, unit, user_factory, contract):
    manager = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=date.today().year, unit=unit, code="IT-01", name="IT", initial_amount=Decimal("1000")
    )
    month = date.today().replace(day=1)
    adjusted = m.FinancialForecast.objects.create(contract=contract, period=month, amount=Decimal("10"))
    direct = m.FinancialForecast.objects.create(
        supplier=contract.supplier,
        appropriation=appropriation,
        description="Licences",
        period=month,
        amount=Decimal("20"),
    )
    client.force_login(manager)
    for forecast, expected in (
        (adjusted, "Adjustment removed; the generated amount applies again."),
        (direct, "Forecast removed."),
    ):
        response = client.post(reverse("management:finance-forecast-delete", args=[forecast.pk]), follow=True)
        assert [str(message) for message in response.context["messages"]] == [expected]


def test_carried_over_rows_are_ordered_by_label_within_a_year(unit, user_factory, supplier):
    from governance.services import finance

    user = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    year = date.today().year
    # Created in an order that no UUID sorting would reproduce for every run: names run against the ids.
    contracts = [
        m.Contract.objects.create(
            number=number, year=year - 1, object="Service", supplier=supplier, unit=unit
        )
        for number in ("30", "10", "20", "50", "40", "60")
    ]
    for item in contracts:
        m.FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=item,
            entry_type="COMMITMENT",
            amount=Decimal("5"),
            reference=f"NE-{item.number}",
            occurred_on=date(year - 1, 3, 1),
            fiscal_year=year - 1,
        )
    labels = [row["label"] for row in finance.carried_over(user, year)]
    assert labels == sorted(labels) and len(labels) == 6


def _hints(html: str, name: str) -> list[str]:
    start = html.index(f'data-field-name="{name}"')
    end = html.find("data-field-name=", start + 10)
    block = html[start : end if end != -1 else len(html)]
    return _labels(block, r'<div class="ui-hint"[^>]*>(.*?)</div>')


def _label(html: str, name: str) -> str:
    start = html.index(f'data-field-name="{name}"')
    return _labels(html[start:], r"<label[^>]*>(.*?)</label>")[0]


def test_entry_type_has_one_hint_naming_the_types_it_offers(client, unit, user_factory, contract):
    m.BudgetAppropriation.objects.create(
        fiscal_year=date.today().year, unit=unit, code="IT-01", name="IT", initial_amount=Decimal("1000")
    )
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)
    html = _page(client, "management:financial-create", contract.pk)
    assert _hints(html, "entry_type") == [
        "Use Reversal to undo an identified entry. Adjustments change the available balance only."
    ]
    assert _label(html, "occurred_on").startswith("Entry date")
    assert "release" not in " ".join(_hints(html, "fiscal_year")).lower()

    actor = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)
    html = _page(client, "management:finance-entry-create")
    assert 'value="ADJUSTMENT"' not in html
    [hint] = _hints(html, "entry_type")
    assert hint.startswith("Types available with your current permissions:")
    assert hint.endswith("Use Reversal to undo an identified entry.")
    assert "Adjustment" not in hint


def test_recorded_entry_keeps_only_the_recorded_notice_on_its_locked_type(
    client, unit, user_factory, contract
):
    entry = m.FinancialEntry.objects.create(
        budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
        contract=contract,
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference="NE-1",
        occurred_on=date.today(),
        fiscal_year=date.today().year,
    )
    actor = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    grant_financial_operator(actor, unit)
    client.force_login(actor)
    hints = _hints(_page(client, "management:financial-edit", contract.pk, entry.pk), "entry_type")
    assert len(hints) == 1 and hints[0].startswith("A recorded entry keeps")


def test_forecast_and_receipt_amounts_do_not_describe_a_financial_entry():
    from governance.acquisition_forms import ConsumptionForm
    from governance.forms import FinancialForecastForm

    for form_class in (FinancialForecastForm, ConsumptionForm):
        assert "financial entry" not in str(form_class.field_descriptions["amount"])
