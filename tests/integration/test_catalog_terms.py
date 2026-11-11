"""Terms of the pt-BR/es catalogs and small contract/finance screen fixes: one term per concept, one gender per list."""

import re
from datetime import date
from decimal import Decimal
from html import unescape

import pytest
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext, pgettext

from core.models import Role
from governance import models as m
from tests.support.acquisitions import actor as _fixture_actor

pytest_plugins = ["tests.support.contracts"]
pytestmark = pytest.mark.django_db

YEAR = date.today().year
actor = _fixture_actor


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _appropriation(unit, year=YEAR, code="IT-01"):
    return m.BudgetAppropriation.objects.create(
        fiscal_year=year, unit=unit, code=code, name="IT services", initial_amount=Decimal("100000")
    )


def _commitment(contract, appropriation, year, reference):
    return m.FinancialEntry.objects.create(
        contract=contract,
        entry_type="COMMITMENT",
        amount=Decimal("100"),
        reference=reference,
        occurred_on=date(year, 3, 1),
        fiscal_year=year,
        appropriation=appropriation,
    )


def _select_values(html: str, select_name: str) -> list[tuple[str, bool]]:
    block = re.search(rf'<select[^>]*name="{select_name}"[^>]*>(.*?)</select>', html, re.S).group(1)
    return [
        (re.search(r'value="([^"]*)"', attrs).group(1), "selected" in attrs)
        for attrs in re.findall(r"<option([^>]*)>", block)
    ]


@pytest.mark.locale("pt-br")
def test_appropriation_headers_and_import_button_agree_in_portuguese(client, unit, user_factory):
    _appropriation(unit)
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    html = client.get(reverse("management:finance-appropriation-list")).content.decode()
    heads = [_text(head) for head in re.findall(r"<th[^>]*>(.*?)</th>", html, re.S)]
    assert {"Planejado", "Empenhado", "Pago"} <= set(heads) and "Planejada" not in heads
    client.force_login(user_factory(role=Role.FINANCIAL_EXECUTOR, unit=unit))
    html = client.get(reverse("management:finance-import")).content.decode()
    buttons = [_text(button) for button in re.findall(r"<button[^>]*>(.*?)</button>", html, re.S)]
    assert "Importar" in buttons and "Importação" not in buttons


@pytest.mark.locale("pt-br")
def test_acquisition_item_views_are_all_masculine_in_portuguese(client, actor, contract):
    client.force_login(actor)
    html = client.get(reverse("management:acquisition-items"), {"contract": contract.pk}).content.decode()
    options = dict(
        re.findall(
            r'<option[^>]*value="(planning|planned|procuring|contracted|consumed|accepted|supplied|suspended|cancelled|closed)"[^>]*>([^<]*)<',
            html,
        )
    )
    assert options["planned"] == "Planejado" and options["contracted"] == "Contratado"
    assert options["cancelled"] == "Cancelado" and options["closed"] == "Encerrado"


def test_item_messages_name_an_acquisition_item_in_spanish():
    with translation.override("es"):
        assert pgettext("acquisition item", "Item added.") == "Artículo añadido."
        assert pgettext("acquisition item", "Item saved.") == "Artículo guardado."
        assert gettext("Item added.") == "Elemento añadido."


@pytest.mark.parametrize(
    "language,date_error,month_error",
    [
        ("pt-br", "Data inválida: 2026-13-45.", "Mês de competência inválido: 2026-13."),
        ("es", "Fecha no válida: 2026-13-45.", "Mes de devengo no válido: 2026-13."),
    ],
)
def test_import_row_errors_are_full_sentences(unit, user_factory, language, date_error, month_error):
    from governance.services.finance_imports import import_entries

    _appropriation(unit)
    user = user_factory(role=Role.BUDGET_MANAGER, unit=unit)
    content = (
        b"entry_type;reference;occurred_on;amount;appropriation;accrual_month\n"
        b"COMMITMENT;NE-1;2026-13-45;100;IT-01;\n"
        b"SETTLEMENT;NL-1;2026-05-10;100;IT-01;2026-13\n"
    )
    with translation.override(language):
        errors = [result["error"] for result in import_entries(user, content, commit=False)]
    assert errors == [date_error, month_error]


@pytest.mark.locale("pt-br")
def test_monitoring_flow_says_glosa_everywhere_in_portuguese():
    with translation.override("pt-br"):
        assert str(m.AcceptanceRecommendation("ACCEPT_WITH_DEDUCTION").label) == "Aceitar com glosa"
        assert gettext("Deduction") == "Glosa"


def test_review_list_empty_state_and_clear_link_follow_the_filters(client, unit, user_factory, contract):
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    html = client.get(reverse("management:contract-review-list")).content.decode()
    titles = [_text(title) for title in re.findall(r'<h2 class="empty-state-title">(.*?)</h2>', html, re.S)]
    assert titles == ["No monitoring records assigned to you yet."]
    assert 'class="filter-clear"' not in html

    html = client.get(reverse("management:contract-review-list"), {"mine": "0"}).content.decode()
    titles = [_text(title) for title in re.findall(r'<h2 class="empty-state-title">(.*?)</h2>', html, re.S)]
    assert titles == ["No monitoring records yet."]
    assert html.count('class="filter-clear"') == 1

    html = client.get(reverse("management:contract-review-list"), {"state": "DRAFT"}).content.decode()
    titles = [_text(title) for title in re.findall(r'<h2 class="empty-state-title">(.*?)</h2>', html, re.S)]
    assert titles == ["No monitoring record matches the selected filters."]
    assert html.count('class="filter-clear"') == 1


def test_carry_over_and_ledger_cells_carry_their_labels_on_narrow_screens(
    client, unit, user_factory, contract
):
    old = YEAR - 1
    credit = _appropriation(unit, year=old, code="OLD")
    _commitment(contract, credit, old, "NE-LBL")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))
    for route, year in (("management:finance-entry-list", old), ("management:finance-carryover", YEAR)):
        html = client.get(reverse(route), {"year": year}).content.decode()
        body = html[html.index("<tbody") : html.index("</tbody>")]
        unlabeled = [cell for cell in re.findall(r"<td([^>]*)>", body) if "data-label" not in cell]
        cells = re.findall(r"<td([^>]*)>", body)
        assert len(cells) >= 9 and not unlabeled, route


def test_fiscal_year_selector_keeps_the_current_year_and_every_year_with_data(
    client, unit, user_factory, contract
):
    old = YEAR - 6
    credit = _appropriation(unit, year=old, code="OLD")
    _commitment(contract, credit, old, "NE-OLD")
    client.force_login(user_factory(role=Role.BUDGET_MANAGER, unit=unit))

    for year in (YEAR, old):
        html = client.get(reverse("management:finance"), {"year": year}).content.decode()
        options = _select_values(html, "year")
        values = [int(value) for value, _selected in options]
        assert YEAR in values and old in values and (str(year), True) in [(v, s) for v, s in options]
        assert "<noscript>" in html

    html = client.get(reverse("management:finance-entry-list"), {"year": old}).content.decode()
    assert (str(old), True) in _select_values(html, "year")
    html = client.get(reverse("management:finance-appropriation-list"), {"year": old}).content.decode()
    assert str(YEAR) in [value for value, _selected in _select_values(html, "year")]
