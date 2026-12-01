from __future__ import annotations

import csv
import io
import json
import re
import subprocess
from collections import defaultdict
from copy import copy
from datetime import date, timedelta
from decimal import Decimal
from random import Random

import pytest
from babel.numbers import get_currency_precision
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from pypdf import PdfReader

from core.localization import format_money, organization_locale, organization_settings
from core.models import AuditEvent, ModuleConfiguration, OrganizationUnit, Role
from governance.models import Contract, ContractInstrument, FinancialEntry, Supplier
from governance.services.contract_report import build_contract_report, render_report, report_xlsx
from governance.services.finance import add_months

pytestmark = pytest.mark.django_db


@pytest.fixture
def report_records(unit):
    supplier = Supplier.objects.create(legal_name="Report supplier")

    def contract(number, *, value="1000", owner_unit=None, end=None):
        item = Contract.objects.create(
            number=number, supplier=supplier, unit=owner_unit or unit, object=number
        )
        ContractInstrument.objects.create(
            contract=item,
            instrument_type="ORIGINAL",
            value=None if value is None else Decimal(value),
            start_date=date(2025, 1, 1),
            end_date=end,
        )
        item.refresh_from_db()
        return item

    def entry(contract, kind, amount, *, on=None, reversal_of=None):
        on = on or timezone.localdate()
        return FinancialEntry.objects.create(
            budget_exception_reason="Test fixture: unallocated contract accounting scenario.",
            contract=contract,
            entry_type=kind,
            amount=Decimal(amount),
            occurred_on=on,
            fiscal_year=on.year,
            reference=f"{kind}-{FinancialEntry.objects.count()}",
            reversal_of=reversal_of,
        )

    return contract, entry


def test_contract_financial_pdf_from_detail_in_initial_release(
    client, settings, user_factory, report_records
):
    settings.ENABLE_ALL_MODULES_BY_DEFAULT = False
    make, entry = report_records
    contract = make("FIN-042", value="480000")
    other = make("FIN-OTHER")
    commitment = entry(contract, "COMMITMENT", "310000")
    reversal = entry(contract, "REVERSAL", "10000", reversal_of=commitment)
    adjustment = entry(contract, "ADJUSTMENT", "2500")
    recognition = entry(contract, "SETTLEMENT", "40000")
    payment = entry(contract, "PAYMENT", "30000")
    excluded = entry(other, "COMMITMENT", "750")
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(manager)

    detail = reverse("management:contract-detail", args=[contract.pk])
    url = reverse("management:contract-financial-pdf", args=[contract.pk])
    page = client.get(detail)
    assert page.status_code == 200
    assert f'action="{url}' in page.text
    assert "Generate financial PDF" in page.text
    assert client.get(url).status_code == 405

    response = client.post(url)
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/pdf"
    assert (
        'attachment; filename="govtic-contract-fin-042-financial.pdf"'
        == response.headers["Content-Disposition"]
    )
    assert response.headers["Cache-Control"] == "private, no-store"
    pdf = PdfReader(io.BytesIO(response.content))
    assert pdf.trailer["/Root"]["/MarkInfo"]["/Marked"]
    text = " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)
    assert "Uncommitted balance Current value + adjustments − committed 182,500.00" in text
    assert "Committed awaiting recognition Committed − recognized 260,000.00" in text
    assert "Recognized awaiting payment Recognized − paid 10,000.00" in text
    assert "-10,000.00" in text
    for item in (commitment, reversal, adjustment, recognition, payment):
        assert item.reference in text
    assert excluded.reference not in text
    event = AuditEvent.objects.get(action="DOWNLOAD", object_id=str(contract.pk), actor=manager)
    assert event.metadata["resource"] == "CONTRACT_FINANCIAL_REPORT"


def test_contract_financial_pdf_requires_export_permission_and_contract_access(
    client, user_factory, report_records, other_unit
):
    make, _ = report_records
    contract = make("FIN-PRIVATE")
    other = make("FIN-OTHER-UNIT", owner_unit=other_unit)
    detail = reverse("management:contract-detail", args=[contract.pk])
    url = reverse("management:contract-financial-pdf", args=[contract.pk])
    client.force_login(user_factory(role=Role.VIEWER, unit=contract.unit))
    page = client.get(detail)
    assert page.status_code == 200
    assert "Generate financial PDF" not in page.text
    assert client.post(url).status_code == 403

    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit))
    assert client.post(reverse("management:contract-financial-pdf", args=[other.pk])).status_code == 404


@pytest.mark.locale("en-gb")
def test_contract_financial_pdf_edge_cases_and_module_gating(client, user_factory, report_records):
    make, _ = report_records
    contract = make("", value=None)
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    client.force_login(manager)
    url = reverse("management:contract-financial-pdf", args=[contract.pk])

    response = client.post(url)
    assert response.status_code == 200
    assert (
        f'attachment; filename="govtic-contract-{contract.pk}-financial.pdf"'
        == response.headers["Content-Disposition"]
    )
    pdf = PdfReader(io.BytesIO(response.content))
    text = " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)
    assert "Uncommitted balance Current value + adjustments − committed —" in text
    assert "Committed awaiting recognition Committed − recognised 0.00" in text
    assert "Recognised awaiting payment Recognised − paid 0.00" in text
    assert "No entries." in text

    ModuleConfiguration.objects.create(disabled_keys=["contracts-register"])
    assert client.post(url).status_code == 403


@pytest.mark.parametrize(
    "language,title",
    [
        ("en", "Restricted contract report"),
        ("pt-br", "Relatório restrito de contratos"),
        ("es", "Informe restringido de contratos"),
    ],
)
def test_contract_report_title_describes_all_exported_units(report_records, other_unit, language, title):
    from governance.services.exports import _table_html

    make, _ = report_records
    contracts = [make("IT-01"), make("ADM-02", owner_unit=other_unit)]
    with organization_locale(language=language):
        report = build_contract_report(contracts)
        for interactive in (True, False):
            html = render_report(report, interactive=interactive)
            assert title in html
            assert "IT-01" in html and "ADM-02" in html
        assert title in _table_html([], headers=[])


def test_tagged_contract_pdf_keeps_accents_and_uses_compatible_fonts(report_records):
    import shutil

    from pypdf import PdfReader

    from governance.services.exports import _report_pdf

    make, _ = report_records
    contract = make("CONTRATO-REVISÃO")
    with organization_locale(language="pt-br"):
        pdf = _report_pdf(build_contract_report([contract]))
    parsed = PdfReader(io.BytesIO(pdf))
    assert parsed.trailer["/Root"]["/MarkInfo"]["/Marked"]
    assert "CONTRATO-REVISÃO" in "\n".join(page.extract_text() for page in parsed.pages)
    if shutil.which("pdftotext") and shutil.which("fc-match"):
        font = subprocess.run(
            ["fc-match", "--format=%{family}", "DejaVu Sans"], capture_output=True, text=True, check=True
        )
        if "DejaVu Sans" in font.stdout:
            extracted = subprocess.run(["pdftotext", "-", "-"], input=pdf, capture_output=True, check=True)
            assert b"Embedded font file may be invalid" not in extracted.stderr
            assert "CONTRATO-REVISÃO" in extracted.stdout.decode()


@pytest.mark.parametrize("kind,column", [("COMMITMENT", 0), ("SETTLEMENT", 1), ("PAYMENT", 2)])
@pytest.mark.parametrize("months_ago", [1, 13])
def test_monthly_chart_draws_negative_reversals(report_records, kind, column, months_ago):
    make, entry = report_records
    today = timezone.localdate()
    contract = make("Reversed")
    if kind == "PAYMENT":
        entry(contract, "SETTLEMENT", "100", on=add_months(today, -months_ago))
    original = entry(contract, kind, "100", on=add_months(today, -months_ago))
    entry(contract, "REVERSAL", "30", reversal_of=original)
    report = build_contract_report([contract])
    key = ("committed", "settled", "paid")[column]
    assert report["rows"][0][key] == Decimal("70")
    assert report["finance_months"][-1][key] == Decimal("-30")
    chart = report["finance_chart"]
    bar = chart["groups"][-1]["bars"][column]
    assert bar["height"] > 0
    assert bar["y"] == chart["baseline"]
    assert any(tick["label"].startswith("-") for tick in chart["ticks"])
    html = render_report(report, interactive=False)
    assert f'data-tip="{bar["tip"]}"' in html


@pytest.mark.parametrize(
    "committed,settled,paid,adjustment",
    [
        ("1200", "400", "200", "0"),
        ("600", "700", "200", "0"),
        ("600", "400", "500", "0"),
        ("0", "0", "0", "-1100"),
    ],
)
def test_execution_does_not_invent_value_from_inconsistent_ledgers(
    report_records, committed, settled, paid, adjustment
):
    make, entry = report_records
    valid = make("Valid", value="3000")
    invalid = make("Inconsistent")
    entry(valid, "ADJUSTMENT", "50")
    kinds = ("COMMITMENT", "SETTLEMENT", "PAYMENT")
    for kind, amount in zip(kinds, ("600", "400", "200"), strict=True):
        entry(valid, kind, amount)
    # Ledgers recorded before the order rules may still break them: store this one as it was.
    today = timezone.localdate()
    FinancialEntry.objects.bulk_create(
        FinancialEntry(
            contract=invalid,
            entry_type=kind,
            amount=Decimal(amount),
            occurred_on=today,
            fiscal_year=today.year,
            reference=f"LEGACY-{kind}",
        )
        for kind, amount in zip(kinds, (committed, settled, paid), strict=True)
        if Decimal(amount)
    )
    if Decimal(adjustment):
        entry(invalid, "ADJUSTMENT", adjustment)
    report = build_contract_report([valid, invalid])
    chart = next(chart for chart in report["breakdowns"] if chart["key"] == "execution")
    assert chart["total"] == Decimal("3050")
    assert {item["key"]: item["value"] for item in chart["slices"]} == {
        "paid": Decimal("200"),
        "unpaid": Decimal("200"),
        "unrecognized": Decimal("200"),
        "uncommitted": Decimal("2450"),
    }
    assert "1 contract with financial inconsistencies is not included." in chart["note"]
    assert report["totals"]["paid"] == Decimal("200") + Decimal(paid)
    assert report["rows"][1]["finance_warnings"]


def test_csv_export_carries_the_financial_warnings_of_the_other_formats(report_records):
    from django.utils.translation import gettext

    from governance.services.exports import _contract_rows, _csv

    make, entry = report_records
    contract = make("Recognized beyond commitment")
    entry(contract, "COMMITMENT", "100")
    entry(contract, "SETTLEMENT", "500")
    content = _csv(list(_contract_rows([contract]))).decode("utf-8-sig")
    header, row = csv.reader(io.StringIO(content), delimiter=";")
    column = header.index(gettext("Financial inconsistencies"))
    assert row[column] == gettext("Recognized obligations exceed the committed amount.")


@pytest.mark.parametrize(
    "currency,amount,number_format",
    [
        ("JPY", "123", "#,##0"),
        ("BRL", "123.45", "#,##0.00"),
        ("KWD", "123.456", "#,##0.000"),
        ("CLF", "123.4567", "#,##0.0000"),
    ],
)
def test_xlsx_uses_the_currency_precision(report_records, currency, amount, number_format):
    make, _ = report_records
    profile = copy(organization_settings())
    profile.currency = currency
    profile.save()
    with organization_locale(profile, language="en"):
        report = build_contract_report([make("Precision", value=amount)])
        workbook = load_workbook(io.BytesIO(report_xlsx(report)))
    sheet = workbook["Financial execution"]
    column = next(cell.column for cell in sheet[1] if cell.value == "Current value")
    for row in (2, 3):
        assert Decimal(str(sheet.cell(row, column).value)) == Decimal(amount)
        assert sheet.cell(row, column).number_format == number_format


@pytest.mark.parametrize("base,label", [("80", "1.3%"), ("-10000", "0.0%")])
def test_paid_percentage_rounds_the_same_way_as_the_interactive_report(report_records, base, label):
    make, entry = report_records
    contract = make("Rounding", value=base)
    entry(contract, "SETTLEMENT", "1")
    entry(contract, "PAYMENT", "1")
    report = build_contract_report([contract])
    assert report["totals"]["paid_share_label"] == label
    assert report["rows"][0]["paid_share_label"] == label


@pytest.mark.parametrize("positive", ["0", "1000"])
def test_negative_unit_values_are_shown_without_misleading_pie_slices(report_records, other_unit, positive):
    make, _ = report_records
    report = build_contract_report(
        [
            make("Positive", value=positive),
            make("Negative", value="-100", owner_unit=other_unit),
        ]
    )
    chart = next(chart for chart in report["breakdowns"] if chart["key"] == "unit")
    assert chart["total"] == Decimal(positive) - 100
    assert all(not item["path"] and item["share"] is None for item in chart["slices"])
    assert not chart["has_pie"]
    assert "Negative values cannot be shown in a pie chart." in chart["note"]
    assert format_money(-100) in render_report(report, interactive=False)
    workbook = load_workbook(io.BytesIO(report_xlsx(report)))
    assert len(workbook["Overview"]._charts) == sum(chart["has_pie"] for chart in report["breakdowns"])


@pytest.mark.browser
@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
@pytest.mark.parametrize("currency", ["BRL", "JPY", "KWD", "CLF"])
def test_html_preserves_exact_money_and_filters_other_units(report_records, tmp_path, language, currency):
    make, entry = report_records
    profile = copy(organization_settings())
    profile.currency = currency
    profile.save()
    contracts = []
    for index in range(9):
        code = {2: "constructor", 7: "__other__"}.get(index, f"R{index}")
        unit = OrganizationUnit.objects.create(code=code, name=f"Report unit {index}")
        # A 4-digit amount: "es" skips its grouping in the browser unless told otherwise.
        value = 9800 if index == 2 else 1000 - index * 100
        contract = make(str(index), value=str(value), owner_unit=unit)
        contracts.append(contract)
    # Exercise the serializer with a valid Decimal beyond the exact-cent range of a JS Number.
    # Keep it in memory here: SQLite itself only preserves 15 significant digits for decimals.
    contracts[0].current_value = Decimal("100000000000000") + Decimal(1).scaleb(
        -get_currency_precision(currency)
    )
    rounding = make("Rounding", value="80", owner_unit=contracts[1].unit)
    entry(rounding, "SETTLEMENT", "1")
    entry(rounding, "PAYMENT", "1")
    contracts.append(rounding)
    with organization_locale(language=language):
        report = build_contract_report(contracts)
        path = tmp_path / "report.html"
        path.write_text(render_report(report, interactive=True))
        amounts = {
            "all": sum((item.current_value for item in contracts), Decimal(0)),
            "large": contracts[0].current_value,
            "other": Decimal("500"),
            "rounding": Decimal("80"),
            "constructor": Decimal("9800"),
            "other_unit": Decimal("300"),
        }
        payload = {
            "url": path.as_uri(),
            "amounts": {key: format_money(value) for key, value in amounts.items()},
            "other_unit_code": contracts[7].unit.code,
            "constructor_unit_code": contracts[2].unit.code,
        }
    result = subprocess.run(
        ["node", "tests/acceptance/contract-report-edge-cases.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_interactive_report_formats_amounts_as_plain_numbers_while_the_currency_is_unset(report_records):
    make, _entry = report_records
    profile = copy(organization_settings())
    profile.currency = ""
    profile.save()
    contract = make("1", value="1000")
    with organization_locale(language="en"):
        html = render_report(build_contract_report([contract]), interactive=True)
    declaration = re.search(r"const money = (new Intl\.NumberFormat\(.*\));\n", html).group(1)
    script = f"const document = {{documentElement: {{lang: 'en'}}}}; const data = {{currency: '', currency_digits: 2}}; console.log({declaration}.format('1000.00'));"
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1,000.00"


@pytest.mark.parametrize("seed", [7, 19, 101])
def test_simulated_portfolios_reconcile_records_groups_and_months(report_records, seed):
    make, entry = report_records
    random = Random(seed)
    today = timezone.localdate()
    units = [OrganizationUnit.objects.create(code=f"SIM{i}", name=f"Simulation {i}") for i in range(4)]
    suppliers = [
        Supplier.objects.create(legal_name="Same legal name", tax_id=str(i), tax_country="BR")
        for i in range(3)
    ]
    fields = ("value", "adjustments", "committed", "settled", "paid")
    expected, movements = {}, defaultdict(lambda: defaultdict(Decimal))
    contracts = []

    def cents(amount):
        return Decimal(amount) / 100

    for index in range(24):
        value = random.randint(10000, 100000)
        adjustment = random.randint(-1000, 1000)
        committed = random.randint(1, value + adjustment)
        settled = random.randint(1, committed)
        paid = random.randint(1, settled)
        payment_reversal = random.randint(0, paid)
        settlement_reversal = random.randint(0, settled - paid + payment_reversal)
        commitment_reversal = random.randint(0, committed - settled + settlement_reversal)
        contract = make(
            f"SIM-{index}",
            value=str(cents(value)),
            owner_unit=units[index % len(units)],
            end=today + timedelta(days=(-31, -1, 0, 30, 31, 90, 91, 180)[index % 8]),
        )
        Contract.objects.filter(pk=contract.pk).update(supplier=suppliers[index % len(suppliers)])
        originals = []
        for kind, key, amount, reversal in (
            ("COMMITMENT", "committed", committed, commitment_reversal),
            ("SETTLEMENT", "settled", settled, settlement_reversal),
            ("PAYMENT", "paid", paid, payment_reversal),
        ):
            occurred = add_months(today.replace(day=1), -(index % 13 + 1))
            originals.append((entry(contract, kind, cents(amount), on=occurred), reversal))
            if index % 7:
                movements[occurred][key] += cents(amount)
                movements[today.replace(day=1)][key] -= cents(reversal)
        # Reverse the later stages first: a payment never exceeds what remains recognized.
        for original, reversal in reversed(originals):
            if reversal:
                entry(contract, "REVERSAL", cents(reversal), reversal_of=original)
        if adjustment:
            entry(contract, "ADJUSTMENT", cents(adjustment))
        status = "CLOSED" if index % 7 == 0 else "SUSPENDED" if index % 5 == 0 else "NORMAL"
        Contract.objects.filter(pk=contract.pk).update(status=status, active=status != "CLOSED")
        contract.refresh_from_db()
        contracts.append(contract)
        if status != "CLOSED":
            expected[str(contract.pk)] = dict(
                zip(
                    fields,
                    map(
                        cents,
                        (
                            value,
                            adjustment,
                            committed - commitment_reversal,
                            settled - settlement_reversal,
                            paid - payment_reversal,
                        ),
                    ),
                    strict=True,
                )
            )
    report = build_contract_report(contracts)
    assert len(report["rows"]) == len(expected) == 20
    assert len(report["closed_rows"]) == 4
    for row in report["rows"]:
        assert {key: row[key] for key in fields} == expected[row["id"]]
        assert row["balance"] == row["value"] + row["adjustments"] - row["committed"]
        assert row["finance_warnings"] == []
    for key in fields:
        total = sum((item[key] for item in expected.values()), Decimal(0))
        assert report["totals"][key] == total
        for groups in (report["by_unit"], report["by_supplier"]):
            assert sum(group[key] for group in groups) == total
    # Supplier identity must survive homonymous legal names.
    assert len(report["by_supplier"]) == 3
    for month in report["finance_months"]:
        assert {key: month[key] for key in ("committed", "settled", "paid")} == {
            key: movements[month["month"]][key] for key in ("committed", "settled", "paid")
        }
    execution = next(chart for chart in report["breakdowns"] if chart["key"] == "execution")
    assert execution["total"] == report["totals"]["value"] + report["totals"]["adjustments"]
    for chart in report["breakdowns"]:
        if chart["measure"] == "count":
            assert chart["total"] == 20
    assert sum(item["count"] for item in report["expiry_months"]) == len(report["expiring"])
    workbook = load_workbook(io.BytesIO(report_xlsx(report)))
    finance = workbook["Financial execution"]
    assert [Decimal(str(finance.cell(finance.max_row, column).value)) for column in range(4, 9)] == [
        report["totals"][key] for key in fields
    ]


@pytest.mark.parametrize("format", ["CSV", "XLSX", "HTML", "PDF"])
def test_report_exports_reconcile_and_respect_unit_permissions(
    report_records, unit, other_unit, user_factory, tmp_path, format
):
    import csv

    from pypdf import PdfReader

    from core.models import Role
    from governance.models import ExportRequest
    from governance.services.exports import generate_export

    make, entry = report_records
    contract = make("VISIBLE", value="1280", end=timezone.localdate() + timedelta(days=30))
    make("OUTSIDE-REPORT-SCOPE", value="99999", owner_unit=other_unit)
    earlier = add_months(timezone.localdate(), -1)
    entry(contract, "ADJUSTMENT", "-80")
    entry(contract, "COMMITMENT", "800", on=earlier)
    entry(contract, "SETTLEMENT", "600", on=earlier)
    original = entry(contract, "PAYMENT", "400", on=earlier)
    entry(contract, "REVERSAL", "100", reversal_of=original)
    with organization_locale(language="pt-br"):
        export = ExportRequest.objects.create(
            requested_by=user_factory(role=Role.CONTRACT_MANAGER, unit=unit), format=format
        )
        export = generate_export(export)
        assert export.status == "READY", export.error
        content = bytes(export.content)
        (tmp_path / f"report.{format.lower()}").write_bytes(content)
        assert export.parameters["exported_scope"]["contract_ids"] == [str(contract.pk)]
        if format == "XLSX":
            book = load_workbook(io.BytesIO(content))
            sheet = book.worksheets[4]
            assert [sheet.cell(2, col).value for col in range(4, 10)] == [1280, -80, 800, 600, 300, 0.25]
            assert [sheet.cell(3, col).value for col in range(4, 10)] == [1280, -80, 800, 600, 300, 0.25]
        else:
            if format == "PDF":
                # Tagged for assistive technology: marked content with a structure tree.
                root = PdfReader(io.BytesIO(content)).trailer["/Root"]
                assert root["/MarkInfo"]["/Marked"] and "/StructTreeRoot" in root
            text = (
                "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages)
                if format == "PDF"
                else content.decode("utf-8-sig")
            )
            assert "OUTSIDE-REPORT-SCOPE" not in text
            if format == "CSV":
                # The CSV writes money columns as plain numbers.
                rows = list(csv.reader(io.StringIO(text), delimiter=";"))
                assert len(rows) == 2
                for amount in ("1280.00", "800.00", "600.00", "300.00"):
                    assert amount in rows[1]
                assert rows[1][-1] == "400.00"
            else:
                for amount in (1280, 800, 600, 300):
                    assert format_money(amount).replace("\xa0", " ") in text.replace("\xa0", " ")
                assert "25,0%" in text


def test_report_without_ledger_entries_states_it_once(report_records):
    make, _ = report_records
    contract = make("Plain")
    Contract.objects.filter(pk=contract.pk).update(
        procurement_process="PROC-0001/2026", payment_process="PROC-0001/2026"
    )
    report = build_contract_report(Contract.objects.filter(pk=contract.pk))
    html = render_report(report, interactive=False)

    assert [chart["key"] for chart in report["breakdowns"]] == ["state", "horizon", "execution", "unit"]
    assert not report["has_finance"]
    assert "No financial entries recorded for these contracts." in html
    assert "data-total" not in html
    # The unit chart already lists every unit; each procedure column shows its own number,
    # breakable only after the slash.
    assert [table["title"] for table in report["group_tables"]] == ["By supplier"]
    assert html.count("PROC-0001/<wbr>2026") == 2
    assert "Financial movements by month" not in html


@pytest.mark.parametrize("reference", ["1" * 75 + "/2026", "1" * 80])
def test_pdf_register_keeps_long_process_references_inside_the_page(report_records, reference):
    from weasyprint import HTML

    make, _ = report_records
    contract = make("LONG-PROCESS")
    contract.procurement_process = reference
    contract.payment_process = reference.replace("1", "0")
    document = HTML(string=render_report(build_contract_report([contract]), interactive=False)).render()
    tables = []
    for page in document.pages:
        right = page._page_box.content_box_x() + page._page_box.width
        for section in page._page_box.descendants():
            if section.element_tag != "section" or section.element.get("id") != "register":
                continue
            for box in section.descendants():
                if box.element_tag == "table":
                    tables.append(box)
                    assert box.position_x + box.margin_width() <= right + 1
    assert tables


def test_report_keeps_per_unit_figures_and_ledgers_that_cancel_out(report_records):
    make, entry = report_records
    first = make("First")
    second = make("Second", owner_unit=OrganizationUnit.objects.create(code="OTHER", name="Other unit"))
    Contract.objects.filter(pk=second.pk).update(status="SUSPENDED")
    entry(first, "ADJUSTMENT", "100")
    entry(second, "ADJUSTMENT", "-100")
    report = build_contract_report(Contract.objects.all())

    assert report["totals"]["adjustments"] == 0 and report["has_finance"]
    assert [table["title"] for table in report["group_tables"]] == ["By unit", "By supplier"]
    assert report["kpis"][0]["note"] == "2 active, including 1 suspended"
