"""Contract management report shared by the XLSX, PDF and HTML exports.

Every figure is computed once from the exported contracts, so the overview, its charts and the
detail lists of one file always agree with each other and with the contract screens.
"""

from __future__ import annotations

import io
import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from babel.numbers import (
    format_compact_currency,
    format_compact_decimal,
    format_percent,
    get_currency_precision,
)
from django.db.models import Sum
from django.db.models.functions import TruncMonth
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import get_language, gettext, gettext_lazy, ngettext

from core.localization import format_money, organization_settings
from core.models import AuditEvent
from core.pdf import render_pdf_from_html
from governance.models import (
    CONTRACT_EFFECTIVE_STATUSES,
    Contract,
    ContractAssignmentRole,
    ContractStatus,
    FinancialEntry,
    FinancialEntryType,
    InstrumentType,
    RenewalState,
)
from governance.services.contracts import contract_renewal_state, financial_warnings
from governance.services.dashboard import CONTRACT_ACTION_STATES
from governance.services.finance import add_months

ZERO = Decimal("0")
IN_FORCE_STATUSES = {ContractStatus.NORMAL, ContractStatus.SUSPENDED}
# Colors validated with the dataviz palette checker (adjacent CVD and normal-vision separation);
# grays mark "no data" and residual slices. Legends and tables always carry the numbers too.
NEUTRAL, LIGHT_NEUTRAL = "#898781", "#c3c2b7"
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#4a3aa7"]
RENEWAL_COLORS = {
    RenewalState.ON_TRACK: "#0ca30c",
    RenewalState.RENEWING: "#2a78d6",
    RenewalState.NEW_PROCUREMENT: "#4a3aa7",
    RenewalState.START: "#eda100",
    RenewalState.URGENT: "#e34948",
    RenewalState.EXPIRED: "#9b2226",
    RenewalState.NO_DATE: NEUTRAL,
    RenewalState.NO_RENEWAL: LIGHT_NEUTRAL,
}
# "expired" is any open contract past its end date, suspended ones too.
EXPIRY_HORIZONS = [
    ("expired", -1, gettext_lazy("Expired"), "#9b2226"),
    ("30", 30, gettext_lazy("Ends within 30 days"), "#e34948"),
    ("90", 90, gettext_lazy("Ends in 31 to 90 days"), "#eda100"),
    ("180", 180, gettext_lazy("Ends in 91 to 180 days"), "#2a78d6"),
    ("later", math.inf, gettext_lazy("Ends in more than 180 days"), "#0ca30c"),
    ("none", None, gettext_lazy("No end date"), NEUTRAL),
]
EXECUTION_PARTS = [
    ("paid", gettext_lazy("Paid"), "#184f95"),
    ("unpaid", gettext_lazy("Recognized, not paid"), "#3987e5"),
    ("unrecognized", gettext_lazy("Committed, not recognized"), "#86b6ef"),
    ("uncommitted", gettext_lazy("Not committed"), LIGHT_NEUTRAL),
]
MONTH_SERIES = [
    ("committed", gettext_lazy("Committed"), SERIES[0]),
    ("settled", gettext_lazy("Recognized obligations"), SERIES[1]),
    ("paid", gettext_lazy("Paid"), SERIES[2]),
]
FINANCE_KEYS = {
    FinancialEntryType.COMMITMENT: "committed",
    FinancialEntryType.SETTLEMENT: "settled",
    FinancialEntryType.PAYMENT: "paid",
    FinancialEntryType.ADJUSTMENT: "adjustments",
}
TOP_GROUPS = 7
# Closed contracts stay out of the figures; only those closed this recently are listed at the end.
RECENT_CLOSURE_DAYS = 180


def _locale() -> str:
    return (get_language() or "en").replace("-", "_")


def percent(part, total) -> Decimal | None:
    if not total:
        return None
    return Decimal(part) * 100 / Decimal(total) if part else ZERO


def format_share(value: Decimal | None) -> str:
    if value is None:
        return "—"
    rounded = value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return format_percent((rounded or ZERO) / 100, "#,##0.0%", locale=_locale())


def compact_money(value) -> str:
    return format_compact_currency(
        value, organization_settings().currency, locale=_locale(), fraction_digits=1
    )


def month_label(month) -> str:
    return date_format(month, "M/y")


def _ledger_effect(entry_type, reversed_type, amount):
    if entry_type == FinancialEntryType.REVERSAL:
        return FINANCE_KEYS.get(reversed_type), -amount
    return FINANCE_KEYS.get(entry_type), amount


def _uncommitted_balance(value, money):
    return None if value is None else value + money["adjustments"] - money["committed"]


def render_contract_financial_pdf(contract: Contract) -> bytes:
    entries = list(
        contract.financial_entries.select_related("reversal_of").order_by("occurred_on", "created_at", "pk")
    )
    # Use the same ledger snapshot for the printed rows and their totals.
    money = dict.fromkeys(FINANCE_KEYS.values(), ZERO)
    for entry in entries:
        reversed_type = entry.reversal_of.entry_type if entry.reversal_of_id else None
        key, amount = _ledger_effect(entry.entry_type, reversed_type, entry.amount)
        if key is not None:
            money[key] += amount
    html = render_to_string(
        "exports/contract_financial_pdf.html",
        {
            "contract": contract,
            "entries": entries,
            "today": timezone.localdate(),
            "currency": organization_settings().currency,
            "money": money,
            "uncommitted": _uncommitted_balance(contract.current_value, money),
            "awaiting_recognition": money["committed"] - money["settled"],
            "awaiting_payment": money["settled"] - money["paid"],
        },
    )
    return render_pdf_from_html(html)


def finance_totals(contract_ids) -> tuple[dict, dict]:
    """Net ledger totals per contract and net movements per month, aggregated in SQL.

    Reversals subtract from their original entry's type: from its contract total, and from the month
    in which the reversal occurred.
    """
    totals = defaultdict(lambda: dict.fromkeys(FINANCE_KEYS.values(), ZERO))
    months = defaultdict(lambda: dict.fromkeys(("committed", "settled", "paid"), ZERO))
    ids = list(contract_ids)
    if not ids:
        return totals, months
    base = FinancialEntry.objects.filter(contract_id__in=ids)
    for row in (
        base.values("contract_id", "entry_type", "reversal_of__entry_type")
        .annotate(total=Sum("amount"))
        .order_by()
    ):
        key, amount = _ledger_effect(row["entry_type"], row["reversal_of__entry_type"], row["total"] or ZERO)
        if key is not None:
            totals[row["contract_id"]][key] += amount
    for row in (
        base.annotate(month=TruncMonth("occurred_on"))
        .values("month", "entry_type", "reversal_of__entry_type")
        .annotate(total=Sum("amount"))
        .order_by()
    ):
        key, amount = _ledger_effect(row["entry_type"], row["reversal_of__entry_type"], row["total"] or ZERO)
        if key is None or key == "adjustments" or row["month"] is None:
            continue
        month_date = row["month"].date() if hasattr(row["month"], "date") else row["month"]
        months[month_date.replace(day=1)][key] += amount
    return totals, months


def closing_dates(contract_ids) -> dict:
    """Local date of each contract's latest close action, keyed by contract id.

    Contracts closed without the close action (imported already closed) have no closing date and are
    not listed as recently closed.
    """
    events = AuditEvent.objects.filter(
        object_type=Contract._meta.label_lower,
        object_id__in=[str(pk) for pk in contract_ids],
        action="WORKFLOW_CLOSE",
    ).order_by("occurred_at")
    return {
        object_id: timezone.localdate(occurred_at)
        for object_id, occurred_at in events.values_list("object_id", "occurred_at")
    }


def expiry_horizon(end_date, today) -> str:
    if end_date is None:
        return "none"
    days = (end_date - today).days
    return next(key for key, limit, _, _ in EXPIRY_HORIZONS[:-1] if days <= limit)


def _contract_row(contract, *, profile, today, finance) -> dict:
    state = RenewalState(contract_renewal_state(contract, profile, today))
    money = finance.get(contract.pk) or dict.fromkeys(FINANCE_KEYS.values(), ZERO)
    value = contract.current_value
    balance = _uncommitted_balance(value, money)
    current = [item for item in contract.assignments.all() if item.is_current(today)]
    instruments = list(contract.instruments.all())
    starts = [item.start_date for item in instruments if item.start_date]
    end = contract.current_end_date
    closed = contract.status == ContractStatus.CLOSED
    status = contract.effective_status_on(today)
    paid_share = percent(money["paid"], value + money["adjustments"]) if value is not None else None
    return {
        "id": str(contract.pk),
        "number": contract.display_number,
        "supplier_id": str(contract.supplier_id),
        "supplier": contract.supplier.legal_name,
        "tax_id": contract.supplier.tax_id,
        "tax_country": contract.supplier.tax_country,
        "object": contract.object,
        "unit": contract.unit.code,
        "unit_name": contract.unit.name,
        "status": status,
        "status_label": str(dict(CONTRACT_EFFECTIVE_STATUSES)[status]),
        "phase_label": contract.get_phase_display(),
        "decision": contract.renewal_decision,
        "decision_label": contract.get_renewal_decision_display(),
        "state": state.value,
        "state_label": state.label,
        "action": state in CONTRACT_ACTION_STATES,
        # Closed contracts have no horizon: they no longer expire.
        "horizon": None if closed else expiry_horizon(end, today),
        "start_date": min(starts) if starts else None,
        "end_date": end,
        "days_to_end": None if end is None else (end - today).days,
        "amendments": sum(item.instrument_type == InstrumentType.ADDENDUM for item in instruments),
        "value": value,
        "committed": money["committed"],
        "settled": money["settled"],
        "paid": money["paid"],
        "adjustments": money["adjustments"],
        # Not shown in the report (financial reports cover it); feeds the warnings, the execution chart and the CSV.
        "balance": balance,
        "paid_share": paid_share,
        "paid_share_label": format_share(paid_share),
        "managers": [item.name for item in current if item.role == ContractAssignmentRole.MANAGER],
        "reviewers": [item.name for item in current if item.role != ContractAssignmentRole.MANAGER],
        "procurement_process": contract.procurement_process,
        "payment_process": contract.payment_process,
        "issues": contract.quality_issues(profile),
        "finance_warnings": financial_warnings(money["committed"], money["settled"], money["paid"], balance),
    }


def _slices(groups, measure) -> list[dict]:
    """Legend and pie geometry of ``groups`` (key, label, color, rows); empty groups are left out."""
    slices = [
        {
            "key": key,
            "label": str(label),
            "color": color,
            "count": len(rows),
            "value": sum((row["value"] or ZERO for row in rows), ZERO),
        }
        for key, label, color, rows in groups
        if rows
    ]
    total = sum((item[measure] for item in slices), 0)
    _finish_slices(slices, measure, total)
    return slices


def _finish_slices(slices, measure, total) -> None:
    has_pie = total > 0 and all(item[measure] >= 0 for item in slices)
    for item in slices:
        item["share"] = percent(item[measure], total) if has_pie else None
        item["share_label"] = format_share(item["share"])
        item["value_short"] = compact_money(item["value"])
    _pie_paths(slices, measure, total if has_pie else 0)


def _pie_paths(slices, measure, total, radius=60) -> None:
    start = 0.0
    for item in slices:
        amount = float(item[measure])
        if amount <= 0 or not total:
            item["path"] = ""
            continue
        sweep = amount / float(total) * 2 * math.pi
        if sweep >= 2 * math.pi - 1e-9:
            item["path"] = (
                f"M{radius},0 A{radius},{radius} 0 1 1 {radius},{2 * radius} "
                f"A{radius},{radius} 0 1 1 {radius},0 Z"
            )
        else:
            end = start + sweep

            def point(angle):
                return f"{radius + radius * math.sin(angle):.2f},{radius - radius * math.cos(angle):.2f}"

            large = 1 if sweep > math.pi else 0
            item["path"] = f"M{radius},{radius} L{point(start)} A{radius},{radius} 0 {large} 1 {point(end)} Z"
        start += sweep


def _breakdown(key, title, groups, *, measure="count", facet=None, note="") -> dict:
    slices = _slices(groups, measure)
    if facet:
        members = {key: sorted({row[facet] for row in rows}) for key, _, _, rows in groups}
        for item in slices:
            item["members"] = members[item["key"]]
    total = sum((item[measure] for item in slices), 0)
    if any(item[measure] < 0 for item in slices):
        note = gettext("Negative values cannot be shown in a pie chart. See the amounts in the table.")
    return {
        "key": key,
        "title": str(title),
        "measure": measure,
        "facet": facet,
        "note": str(note),
        "slices": slices,
        "has_pie": any(item["path"] for item in slices),
        "total": total,
        "total_label": format_money(total) if measure == "value" else str(total),
    }


def _grouped(rows, attribute, choices, colors) -> list:
    buckets = defaultdict(list)
    for row in rows:
        buckets[row[attribute]].append(row)
    return [(str(value), label, colors[value], buckets[str(value)]) for value, label in choices]


def _top_groups(rows, attribute, other_label) -> list:
    """The largest groups by value, the rest folded into one gray slice."""
    buckets = defaultdict(list)
    for row in rows:
        buckets[row[attribute]].append(row)
    ordered = sorted(
        buckets.items(), key=lambda item: (-sum(row["value"] or ZERO for row in item[1]), item[0])
    )
    groups = [(name, name, SERIES[index], items) for index, (name, items) in enumerate(ordered[:TOP_GROUPS])]
    rest = [row for _, items in ordered[TOP_GROUPS:] for row in items]
    other_key = "__other__"
    while other_key in buckets:
        other_key = "_" + other_key
    return [*groups, (other_key, other_label, NEUTRAL, rest)]


def _execution(rows) -> dict:
    """How the value of the valued contracts splits between paid, recognized, committed and free.

    An inconsistent ledger cannot be partitioned into these slices. Keep its exact figures in the
    detail tables and explain its exclusion instead of inventing value by clamping negative parts.
    """
    parts = dict.fromkeys((key for key, _, _ in EXECUTION_PARTS), ZERO)
    valued = [row for row in rows if row["value"] is not None]
    consistent = [row for row in valued if not row["finance_warnings"]]
    for row in consistent:
        parts["paid"] += row["paid"]
        parts["unpaid"] += row["settled"] - row["paid"]
        parts["unrecognized"] += row["committed"] - row["settled"]
        parts["uncommitted"] += row["balance"]
    slices = [
        {"key": key, "label": str(label), "color": color, "value": parts[key], "count": None}
        for key, label, color in EXECUTION_PARTS
        if parts[key] > 0
    ]
    total = sum((item["value"] for item in slices), ZERO)
    _finish_slices(slices, "value", total)
    unvalued = len(rows) - len(valued)
    inconsistent = len(valued) - len(consistent)
    notes = []
    if unvalued:
        notes.append(
            ngettext(
                "{count} contract without a value is not included.",
                "{count} contracts without a value are not included.",
                unvalued,
            ).format(count=unvalued)
        )
    if inconsistent:
        notes.append(
            ngettext(
                "{count} contract with financial inconsistencies is not included.",
                "{count} contracts with financial inconsistencies are not included.",
                inconsistent,
            ).format(count=inconsistent)
        )
    return {
        "key": "execution",
        "title": gettext("Execution of the contract value"),
        "measure": "value",
        "facet": None,
        "note": " ".join(notes),
        "slices": slices,
        "has_pie": bool(slices),
        "total": total,
        "total_label": format_money(total),
    }


def _nice_step(maximum: float) -> float:
    rough = maximum / 4
    magnitude = 10 ** math.floor(math.log10(rough))
    return next(step * magnitude for step in (1, 2, 2.5, 5, 10) if step * magnitude >= rough)


def _bars(months, series, *, money: bool, width=560, height=210) -> dict:
    """Column chart geometry: one group per month, one bar per series, a shared zero baseline."""
    left, right, top, bottom = 52, 8, 10, 24
    plot_width, plot_height = width - left - right, height - top - bottom
    amounts = [float(month[key]) for month in months for key, _, _ in series]
    peak, trough = max([0, *amounts]), min([0, *amounts])
    extent = max(peak, -trough)
    step = _nice_step(extent) if extent else 1
    if not money:
        step = max(1, math.ceil(step))  # contract counts take whole steps
    ceiling = step * math.ceil(peak / step) if extent else 4
    floor = step * math.floor(trough / step)
    span = ceiling - floor
    baseline = top + ceiling / span * plot_height
    group_width = plot_width / len(months)
    bar_width = min(18.0, group_width * 0.72 / len(series))
    groups = []
    for index, month in enumerate(months):
        x0 = left + index * group_width + (group_width - bar_width * len(series)) / 2
        bars = []
        for position, (key, label, color) in enumerate(series):
            amount = month[key]
            bar_height = abs(float(amount)) / span * plot_height
            shown = format_money(amount) if money else str(amount)
            bars.append(
                {
                    "x": round(x0 + position * bar_width + 1, 2),
                    "y": round(baseline - bar_height if amount >= 0 else baseline, 2),
                    "width": round(bar_width - 2, 2),
                    "height": round(bar_height, 2),
                    "color": color,
                    "tip": f"{month['label']} · {label}: {shown}",
                }
            )
        groups.append(
            {"label": month["short"], "x": round(left + (index + 0.5) * group_width, 2), "bars": bars}
        )
    ticks = []
    for index in range(round(span / step) + 1):
        value = floor + index * step
        ticks.append(
            {
                "y": round(top + (ceiling - value) / span * plot_height, 2),
                "label": format_compact_decimal(value, locale=_locale(), fraction_digits=1)
                if money
                else f"{value:g}",
            }
        )
    return {
        "width": width,
        "height": height,
        "left": left,
        "right": width - right,
        "baseline": round(baseline, 2),
        "label_y": top + plot_height + 15,
        "groups": groups,
        "ticks": ticks,
        "series": [{"label": str(label), "color": color} for _, label, color in series],
    }


def _totals(rows) -> dict:
    return {
        "count": len(rows),
        # In force, as on the dashboard: suspended counts, expired pending closure does not.
        "active": sum(row["status"] in IN_FORCE_STATUSES for row in rows),
        "action": sum(row["action"] for row in rows),
        "value": sum((row["value"] or ZERO for row in rows), ZERO),
        "committed": sum((row["committed"] for row in rows), ZERO),
        "settled": sum((row["settled"] for row in rows), ZERO),
        "paid": sum((row["paid"] for row in rows), ZERO),
        "adjustments": sum((row["adjustments"] for row in rows), ZERO),
    }


def _summary_table(rows, key, name, detail) -> list[dict]:
    buckets = defaultdict(list)
    for row in rows:
        buckets[row[key]].append(row)
    table = [
        {"name": items[0][name], "detail": items[0][detail] or "", **_totals(items)}
        for items in buckets.values()
    ]
    return sorted(table, key=lambda item: (-item["value"], item["name"]))


def _by_end(row):
    return (row["end_date"] or date.max, row["number"])


def contract_rows(contracts, *, profile=None, today=None):
    """Rows of the open and the closed contracts, and the open ones' monthly movements."""
    today = today or timezone.localdate()
    profile = profile or organization_settings()
    contracts = list(contracts)
    closed = [contract for contract in contracts if contract.status == ContractStatus.CLOSED]
    contracts = [contract for contract in contracts if contract.status != ContractStatus.CLOSED]
    finance, movements = finance_totals(contract.pk for contract in contracts)
    rows = [_contract_row(contract, profile=profile, today=today, finance=finance) for contract in contracts]
    closed_finance, _ = finance_totals(contract.pk for contract in closed)
    closed_rows = [
        _contract_row(contract, profile=profile, today=today, finance=closed_finance) for contract in closed
    ]
    return rows, closed_rows, movements


def build_contract_report(contracts, *, scope_label="", today=None) -> dict:
    today = today or timezone.localdate()
    profile = organization_settings()
    rows, closed_rows, movements = contract_rows(contracts, profile=profile, today=today)
    closed_on = closing_dates(row["id"] for row in closed_rows)
    for row in closed_rows:
        row["closed_on"] = closed_on.get(row["id"])
    since = today - timedelta(days=RECENT_CLOSURE_DAYS)
    recently_closed = sorted(
        (row for row in closed_rows if row["closed_on"] and row["closed_on"] >= since),
        key=lambda row: (row["closed_on"], row["number"]),
        reverse=True,
    )
    totals = _totals(rows)
    # Like each row's share, only valued contracts count: payments on an unvalued one have no base.
    valued = [row for row in rows if row["value"] is not None]
    totals["paid_share"] = percent(
        sum((row["paid"] for row in valued), ZERO),
        sum((row["value"] + row["adjustments"] for row in valued), ZERO),
    )
    totals["paid_share_label"] = format_share(totals["paid_share"])

    this_month = today.replace(day=1)
    ahead = [add_months(this_month, index) for index in range(12)]
    expiring = [
        row for row in rows if row["end_date"] and today <= row["end_date"] < add_months(this_month, 12)
    ]
    expiry_months = []
    for month in ahead:
        ending = [row for row in expiring if row["end_date"].replace(day=1) == month]
        expiry_months.append(
            {
                "month": month,
                "label": date_format(month, "YEAR_MONTH_FORMAT"),
                "short": month_label(month),
                "count": len(ending),
                "value": sum((row["value"] or ZERO for row in ending), ZERO),
            }
        )
    finance_months = [
        {
            "month": month,
            "label": date_format(month, "YEAR_MONTH_FORMAT"),
            "short": month_label(month),
            **movements.get(month, dict.fromkeys(("committed", "settled", "paid"), ZERO)),
        }
        for month in (add_months(this_month, index) for index in range(-11, 1))
    ]

    breakdowns = [
        _breakdown(
            "state",
            gettext("Term and renewal status"),
            _grouped(rows, "state", [(state, state.label) for state in RENEWAL_COLORS], RENEWAL_COLORS),
            facet="state",
        ),
        _breakdown(
            "horizon",
            gettext("Expiry horizon (open contracts)"),
            [
                (key, label, color, [row for row in rows if row["horizon"] == key])
                for key, _, label, color in EXPIRY_HORIZONS
            ],
            facet="horizon",
        ),
        _execution(rows),
        _breakdown(
            "unit",
            gettext("Contract value by unit"),
            _top_groups(rows, "unit", gettext("Other units")),
            measure="value",
            facet="unit",
        ),
    ]
    attention = sorted((row for row in rows if row["action"]), key=_by_end)
    within_90 = [row for row in rows if row["horizon"] in {"30", "90"}]
    expired = sum(row["horizon"] == "expired" for row in rows)
    pending = [row for row in rows if row["issues"] or row["finance_warnings"]]
    suspended = sum(row["status"] == ContractStatus.SUSPENDED for row in rows)
    # Suspended contracts are in force, so they count among the active ones.
    active_note = (
        ngettext(
            "{count} active, including {suspended} suspended",
            "{count} active, including {suspended} suspended",
            suspended,
        )
        if suspended
        else gettext("{count} active")
    ).format(count=totals["active"], suspended=suspended)
    kpis = [
        {
            "key": "count",
            "label": gettext("Contracts"),
            "value": totals["count"],
            "kind": "count",
            "note": active_note,
        },
        {
            "key": "value",
            "label": gettext("Current value"),
            "value": totals["value"],
            "kind": "money",
            "note": "",
        },
        {
            "key": "paid",
            "label": gettext("Paid"),
            "value": totals["paid"],
            "kind": "money",
            "note": gettext("{share} of the value").format(share=totals["paid_share_label"]),
        },
        {
            "key": "action",
            "label": gettext("Contracts requiring action"),
            "value": totals["action"],
            "kind": "count",
            "tone": "critical" if totals["action"] else "",
            "note": format_money(sum((row["value"] or ZERO for row in attention), ZERO)),
        },
        {
            "key": "ending",
            "label": gettext("Ending within 90 days"),
            "value": len(within_90),
            "kind": "count",
            "tone": "warning" if within_90 else "",
            "note": format_money(sum((row["value"] or ZERO for row in within_90), ZERO)),
        },
        {
            "key": "expired",
            "label": gettext("Expired"),
            "value": expired,
            "kind": "count",
            "tone": "critical" if expired else "",
            "note": gettext("Past the end date and not closed"),
        },
        {
            "key": "pending",
            "label": gettext("Contracts with record pending items"),
            "value": len(pending),
            "kind": "count",
            "tone": "warning" if pending else "",
            "note": gettext("{count} with financial inconsistencies").format(
                count=sum(bool(row["finance_warnings"]) for row in rows)
            ),
        },
    ]
    by_unit = _summary_table(rows, "unit", "unit", "unit_name")
    unit_groups = [
        item
        for chart in breakdowns
        if chart["key"] == "unit"
        for item in chart["slices"]
        if item["key"] not in item["members"]
    ]
    # Suppliers group by record, not name: two suppliers may share a legal name.
    by_supplier = _summary_table(rows, "supplier_id", "supplier", "tax_id")
    for kpi in kpis:
        kpi["display"] = format_money(kpi["value"]) if kpi["kind"] == "money" else str(kpi["value"])
    return {
        "today": today,
        "generated_at": timezone.localtime(),
        "scope_label": scope_label or gettext("All authorized contracts"),
        "currency": profile.currency,
        "rows": rows,
        # Every closed contract feeds the CSV register only; the report lists the recent ones.
        "closed_rows": closed_rows,
        "recently_closed": recently_closed,
        "recently_closed_days": RECENT_CLOSURE_DAYS,
        "totals": totals,
        # Without ledger entries every financial figure is zero; the report says so once. Checked per
        # contract, since net amounts of different contracts can cancel out in the totals.
        "has_finance": any(row[key] for row in rows for key in FINANCE_KEYS.values())
        or any(month[key] for month in finance_months for key, _, _ in MONTH_SERIES),
        "kpis": kpis,
        "breakdowns": breakdowns,
        "expiry_months": expiry_months,
        "finance_months": finance_months,
        "expiry_chart": _bars(expiry_months, [("count", gettext_lazy("Contracts"), SERIES[0])], money=False),
        "finance_chart": _bars(finance_months, MONTH_SERIES, money=True),
        "attention": attention,
        "expiring": sorted(expiring, key=_by_end),
        "pending": pending,
        "by_unit": by_unit,
        "unit_groups": unit_groups,
        "by_supplier": by_supplier,
        # A single unit's row would only repeat the report totals.
        "group_tables": [
            *(
                [{"title": gettext("By unit"), "label": gettext("Unit"), "rows": by_unit}]
                if len(by_unit) > 1
                else []
            ),
            {"title": gettext("By supplier"), "label": gettext("Supplier"), "rows": by_supplier},
        ],
    }


def report_facets(report) -> dict:
    """What the interactive file needs to filter its detail lists, as plain JSON values."""
    digits = get_currency_precision(report["currency"])

    def money_units(value):
        # JSON numbers would lose cents above JavaScript's exact-integer limit.
        return (
            None
            if value is None
            else str(int(value.scaleb(digits).to_integral_value(rounding=ROUND_HALF_UP)))
        )

    return {
        "currency": report["currency"],
        "currency_digits": digits,
        "unit_groups": {item["key"]: item["members"] for item in report["unit_groups"]},
        "contracts": [
            {
                "id": row["id"],
                "unit": row["unit"],
                "state": row["state"],
                "horizon": row["horizon"] or "",
                "value": money_units(row["value"]),
                **{key: money_units(row[key]) for key in ("adjustments", "committed", "settled", "paid")},
                "text": " ".join(
                    [
                        row["number"],
                        row["supplier"],
                        row["tax_id"],
                        row["object"],
                        row["unit"],
                        *row["managers"],
                    ]
                ).lower(),
            }
            for row in report["rows"]
        ],
    }


def render_report(report, *, interactive: bool) -> str:
    context = {"report": report, "interactive": interactive}
    if interactive:
        context["facets"] = report_facets(report)
    return render_to_string("exports/contract_report.html", context)


SHARE_FORMAT, DATE_FORMAT = "0.0%", "mm-dd-yy"  # mm-dd-yy: the locale's short date


def _sheet_title(title) -> str:
    return "".join(" " if character in "[]:*?/\\" else character for character in str(title))[:31]


def _share(value):
    return None if value is None else value / 100


def report_xlsx(report) -> bytes:
    """Overview with pie charts, monthly follow-up with column charts, then one sheet per detail list."""
    import xlsxwriter

    from core.spreadsheets import xlsx_cell

    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(
        output,
        {
            "in_memory": True,
            "constant_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "default_date_format": DATE_FORMAT,
        },
    )
    digits = get_currency_precision(report["currency"])
    money_format = "#,##0" + ("." + "0" * digits if digits else "")
    formats: dict[tuple, object] = {}

    def fmt(*, number_format=None, bold=False, size=None, color=None, fill=None, wrap=False):
        key = (number_format, bold, size, color, fill, wrap)
        cached = formats.get(key)
        if cached is not None:
            return cached
        props: dict[str, object] = {}
        if number_format:
            props["num_format"] = number_format
        if bold:
            props["bold"] = True
        if size:
            props["font_size"] = size
        if color:
            props["font_color"] = f"#{color.lstrip('#')}"
        if fill:
            props["bg_color"] = f"#{fill.lstrip('#')}"
        if wrap:
            props["text_wrap"] = True
            props["valign"] = "top"
        created = workbook.add_format(props) if props else None
        formats[key] = created
        return created

    def write(sheet, row, column, value, *, number_format=None, bold=False, size=None, color=None, fill=None):
        cell_format = fmt(number_format=number_format, bold=bold, size=size, color=color, fill=fill)
        sheet.write(row - 1, column - 1, xlsx_cell(value), cell_format)

    header_format = fmt(bold=True, color="FFFFFF", fill="176B61", wrap=True)

    def table(sheet, start, columns, rows, *, totals=None, filters=True):
        """``columns``: (header, width, getter, number format). Returns the last 1-based written row."""
        for index, (header, width, _, _) in enumerate(columns):
            if width:
                sheet.set_column(index, index, width)
            sheet.write(start - 1, index, xlsx_cell(str(header)), header_format)
        col_formats = [fmt(number_format=number_format) for _, _, _, number_format in columns]
        line = start
        for row in rows:
            line += 1
            for index, (_, _, getter, _) in enumerate(columns):
                sheet.write(line - 1, index, xlsx_cell(getter(row)), col_formats[index])
        if filters and rows:
            sheet.autofilter(start - 1, 0, line - 1, len(columns) - 1)
        if totals is not None:
            line += 1
            for index, (_, _, getter, number_format) in enumerate(columns):
                if index == 0 or number_format:
                    write(
                        sheet,
                        line,
                        index + 1,
                        gettext("Total") if index == 0 else getter(totals),
                        number_format=number_format,
                        bold=True,
                    )
        return line

    def detail_sheet(title, columns, rows, *, totals=None, empty=""):
        sheet = workbook.add_worksheet(_sheet_title(title))
        last = table(sheet, 1, columns, rows, totals=totals)
        if not rows and empty:
            write(sheet, last + 1, 1, empty, color="6B6A65")
        sheet.freeze_panes(1, 1)
        sheet.repeat_rows(0, 0)
        return sheet

    def joined(key):
        return lambda row: "; ".join(row[key])

    contract = (gettext("Contract"), 14, lambda row: row["number"], None)
    supplier = (gettext("Supplier"), 30, lambda row: row["supplier"], None)
    unit = (gettext("Unit"), 10, lambda row: row["unit"], None)
    end = (gettext("End date"), 12, lambda row: row["end_date"], DATE_FORMAT)
    days = (gettext("Days to end"), 10, lambda row: row["days_to_end"], "0")
    value = (gettext("Current value"), 16, lambda row: row["value"], money_format)
    state = (gettext("Term and renewal"), 26, lambda row: row["state_label"], None)
    decision = (gettext("Renewal decision"), 34, lambda row: row["decision_label"], None)

    # Overview ------------------------------------------------------------------------------------
    overview_name = _sheet_title(gettext("Overview"))
    sheet = workbook.add_worksheet(overview_name)
    sheet.hide_gridlines(2)
    for index, width in enumerate((40, 12, 18, 30)):
        sheet.set_column(index, index, width)
    write(sheet, 1, 1, gettext("Contract management report"), bold=True, size=16, color="176B61")
    write(sheet, 2, 1, gettext("Analysis scope"), bold=True)
    write(sheet, 2, 2, report["scope_label"])
    write(sheet, 3, 1, gettext("Reference date"), bold=True)
    write(sheet, 3, 2, report["today"], number_format=DATE_FORMAT)
    write(sheet, 5, 1, gettext("Key figures"), bold=True, size=13, color="176B61")
    line = 5
    for kpi in report["kpis"]:
        line += 1
        write(sheet, line, 1, kpi["label"])
        write(
            sheet,
            line,
            2 if kpi["kind"] == "count" else 3,
            kpi["value"],
            number_format=money_format if kpi["kind"] == "money" else None,
            bold=True,
        )
        write(sheet, line, 4, kpi["note"], color="6B6A65")
    line += 1
    for position, chart_data in enumerate(report["breakdowns"]):
        line += 2
        write(sheet, line, 1, chart_data["title"], bold=True, size=12, color="176B61")
        execution = chart_data["key"] == "execution"
        header = line + 1
        last = table(
            sheet,
            header,
            [
                ("", None, lambda item: item["label"], None),
                (gettext("Contracts"), None, lambda item: item["count"], None),
                (
                    gettext("Amount") if execution else gettext("Current value"),
                    None,
                    lambda item: item["value"],
                    money_format,
                ),
                ("%", None, lambda item: _share(item["share"]), SHARE_FORMAT),
            ],
            chart_data["slices"],
            filters=False,
        )
        if chart_data["note"]:
            write(sheet, last + 1, 1, chart_data["note"], color="6B6A65")
        line = last + (1 if chart_data["note"] else 0)
        if not chart_data["has_pie"]:
            continue
        pie = workbook.add_chart({"type": "pie"})
        pie.set_title({"name": str(chart_data["title"])})
        pie.set_size({"width": 586, "height": 302})
        measure_col = 2 if chart_data["measure"] == "value" else 1
        pie.add_series(
            {
                "categories": [overview_name, header, 0, last - 1, 0],
                "values": [overview_name, header, measure_col, last - 1, measure_col],
                "points": [
                    {"fill": {"color": item["color"]}, "border": {"color": "#FFFFFF"}}
                    for item in chart_data["slices"]
                ],
                "data_labels": {"percentage": True},
            }
        )
        pie.set_legend({"position": "right"})
        sheet.insert_chart(f"{'F' if position % 2 == 0 else 'O'}{2 + (position // 2) * 17}", pie)

    # Monthly follow-up -------------------------------------------------------------------------------
    monthly_name = _sheet_title(gettext("Monthly follow-up"))
    sheet = workbook.add_worksheet(monthly_name)
    sheet.hide_gridlines(2)
    write(
        sheet,
        1,
        1,
        gettext("Contract ends by month (open contracts, next 12 months)"),
        bold=True,
        size=12,
        color="176B61",
    )
    last = table(
        sheet,
        2,
        [
            (gettext("Month"), 22, lambda month: month["label"], None),
            (gettext("Contracts"), 12, lambda month: month["count"], None),
            (gettext("Current value"), 18, lambda month: month["value"], money_format),
        ],
        report["expiry_months"],
        filters=False,
    )
    chart = workbook.add_chart({"type": "column"})
    chart.set_title({"name": str(gettext("Contract ends by month"))})
    chart.set_legend({"none": True})
    chart.set_size({"width": 604, "height": 284})
    chart.add_series(
        {
            "name": [monthly_name, 1, 1],
            "categories": [monthly_name, 2, 0, last - 1, 0],
            "values": [monthly_name, 2, 1, last - 1, 1],
            "fill": {"color": SERIES[0]},
        }
    )
    sheet.insert_chart("F2", chart)
    start = last + 3
    write(
        sheet,
        start,
        1,
        gettext("Financial movements by month (last 12 months, net of reversals)"),
        bold=True,
        size=12,
        color="176B61",
    )
    last = table(
        sheet,
        start + 1,
        [
            (gettext("Month"), 22, lambda month: month["label"], None),
            *[(label, 18, lambda month, key=key: month[key], money_format) for key, label, _ in MONTH_SERIES],
        ],
        report["finance_months"],
        filters=False,
    )
    chart = workbook.add_chart({"type": "column"})
    chart.set_title({"name": str(gettext("Financial movements by month"))})
    chart.set_size({"width": 604, "height": 284})
    for col_offset, (_, _, color) in enumerate(MONTH_SERIES, start=1):
        chart.add_series(
            {
                "name": [monthly_name, start, col_offset],
                "categories": [monthly_name, start + 1, 0, last - 1, 0],
                "values": [monthly_name, start + 1, col_offset, last - 1, col_offset],
                "fill": {"color": color},
            }
        )
    chart.set_legend({"position": "bottom"})
    sheet.insert_chart(f"F{start}", chart)

    # Detail sheets ---------------------------------------------------------------------------------------
    detail_sheet(
        gettext("Requiring action"),
        [
            contract,
            supplier,
            unit,
            state,
            end,
            days,
            value,
            decision,
            (gettext("Manager"), 28, joined("managers"), None),
        ],
        report["attention"],
        empty=gettext("No contract requires action."),
    )
    detail_sheet(
        gettext("Ending in 12 months"),
        [
            contract,
            supplier,
            (gettext("Subject matter"), 40, lambda row: row["object"], None),
            unit,
            end,
            days,
            value,
            state,
            decision,
        ],
        report["expiring"],
        empty=gettext("No open contract ends in the next 12 months."),
    )
    money_columns = [
        (gettext("Current value"), 16, lambda row: row["value"], money_format),
        (gettext("Adjustments"), 14, lambda row: row["adjustments"], money_format),
        (gettext("Committed"), 16, lambda row: row["committed"], money_format),
        (gettext("Recognized obligations"), 16, lambda row: row["settled"], money_format),
        (gettext("Paid"), 16, lambda row: row["paid"], money_format),
    ]
    detail_sheet(
        gettext("Financial execution"),
        [
            contract,
            supplier,
            unit,
            *money_columns,
            (gettext("Paid (%)"), 9, lambda row: _share(row["paid_share"]), SHARE_FORMAT),
            (
                gettext("Financial inconsistencies"),
                40,
                joined("finance_warnings"),
                None,
            ),
        ],
        report["rows"],
        totals=report["totals"],
    )
    group_columns = [
        (gettext("Contracts"), 11, lambda group: group["count"], "0"),
        (gettext("Active"), 9, lambda group: group["active"], "0"),
        (gettext("Requiring action"), 11, lambda group: group["action"], "0"),
        *[column for column in money_columns if column[0] != gettext("Adjustments")],
    ]
    detail_sheet(
        gettext("By unit"),
        [unit, (gettext("Name"), 30, lambda group: group["detail"], None), *group_columns],
        [{**group, "unit": group["name"]} for group in report["by_unit"]],
        totals=report["totals"],
    )
    detail_sheet(
        gettext("By supplier"),
        [
            (gettext("Supplier"), 36, lambda group: group["name"], None),
            (gettext("Tax identifier"), 18, lambda group: group["detail"], None),
            *group_columns,
        ],
        report["by_supplier"],
        totals=report["totals"],
    )
    detail_sheet(
        gettext("Pending items"),
        [
            contract,
            unit,
            supplier,
            (gettext("Outstanding items"), 50, joined("issues"), None),
            (gettext("Financial inconsistencies"), 50, joined("finance_warnings"), None),
        ],
        report["pending"],
        empty=gettext("No pending items in the records."),
    )
    detail_sheet(
        gettext("Contracts"),
        [
            contract,
            supplier,
            (gettext("Tax identifier"), 18, lambda row: row["tax_id"], None),
            (gettext("Issuing country"), 8, lambda row: row["tax_country"], None),
            (gettext("Subject matter"), 40, lambda row: row["object"], None),
            unit,
            (gettext("Status"), 12, lambda row: row["status_label"], None),
            decision,
            state,
            (gettext("Start date"), 12, lambda row: row["start_date"], DATE_FORMAT),
            end,
            days,
            (gettext("Addenda"), 10, lambda row: row["amendments"], None),
            *money_columns,
            (gettext("Paid (%)"), 9, lambda row: _share(row["paid_share"]), SHARE_FORMAT),
            (gettext("Manager"), 28, joined("managers"), None),
            (gettext("Procurement process"), 22, lambda row: row["procurement_process"], None),
            (gettext("Payment procedure"), 22, lambda row: row["payment_process"], None),
            (gettext("Outstanding items"), 40, joined("issues"), None),
            (gettext("Financial inconsistencies"), 40, joined("finance_warnings"), None),
        ],
        report["rows"],
    )
    detail_sheet(
        gettext("Recently closed"),
        [
            contract,
            supplier,
            (gettext("Subject matter"), 40, lambda row: row["object"], None),
            unit,
            end,
            (gettext("Closed on"), 12, lambda row: row["closed_on"], DATE_FORMAT),
            value,
            (gettext("Paid"), 16, lambda row: row["paid"], money_format),
        ],
        report["recently_closed"],
        empty=gettext("No contract closed in the last %(days)s days.")
        % {"days": report["recently_closed_days"]},
    )
    for sheet in workbook.worksheets():
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)

    workbook.close()
    return output.getvalue()
