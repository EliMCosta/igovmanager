"""IT budget and finance: appropriations, the ledger, and monthly accrual and cash projections.

Accrual (competence) places an expense in the month the service or goods were delivered: the
recognized obligation's accrual month. Cash places it in the month the money leaves: the
payment date. Actual amounts replace forecasts month by month.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from django.db.models import Case, DecimalField, F, Q, Sum, When
from django.db.models.functions import TruncMonth
from django.utils import timezone
from django.utils.translation import gettext

from core.list_filters import filter_values
from core.localization import format_date, format_money, money_quantum, organization_settings
from core.models import CapabilityCode
from core.permissions import action_capability_candidates, scope_queryset
from governance import models as m

ZERO = Decimal(0)
BUDGET = CapabilityCode.BUDGET_MANAGE
CONTRACT_READERS = (
    CapabilityCode.CONTRACTS_MANAGE,
    CapabilityCode.CONTRACTS_INSPECT,
    BUDGET,
    CapabilityCode.FINANCIAL_EXECUTE,
    CapabilityCode.FINANCIAL_PAY,
)
ACCRUAL, CASH = "accrual", "cash"
MONEY = DecimalField(max_digits=20, decimal_places=4)
T = m.FinancialEntryType


def roles(action: str, *capabilities: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            candidate for cap in capabilities for candidate in action_capability_candidates(cap, action)
        )
    )


# Months ------------------------------------------------------------------------------------------------


def add_months(value: date, count: int) -> date:
    years, month = divmod(value.month - 1 + count, 12)
    return date(value.year + years, month + 1, 1)


def month_span(start: date, end: date) -> int:
    """Months from ``start`` to ``end``, both included."""
    return (end.year - start.year) * 12 + end.month - start.month + 1


def year_months(year: int) -> list[date]:
    return [date(year, month, 1) for month in range(1, 13)]


def payment_month(accrual_month: date, term_days: int) -> date:
    """Month in which an accrual is expected to be paid: the payment term in whole 30-day months later.

    Calendar days would skip February and double March (31 January + 30 days is in March).
    """
    return add_months(accrual_month, -(-term_days // 30))


def current_month() -> date:
    return timezone.localdate().replace(day=1)


# Scoped queries ----------------------------------------------------------------------------------------


def _scoped(user, key, build):
    """Resolve a scope once per request: the user object lives as long as the request."""
    cache = user.__dict__.setdefault("_finance_scopes", {})
    if key not in cache:
        cache[key] = build()
    return cache[key]


def appropriations_for(user, action: str = "read"):
    return _scoped(
        user,
        ("appropriations", action),
        lambda: scope_queryset(
            m.BudgetAppropriation.objects.select_related("unit"), user, "unit_id", roles=roles(action, BUDGET)
        ),
    )


def ledger_appropriations_for(user, action="create"):
    from governance.services.financial_access import WRITE_ROLES

    return scope_queryset(
        m.BudgetAppropriation.objects.select_related("unit"),
        user,
        "unit_id",
        roles=roles(action, *WRITE_ROLES),
    )


def suppliers_for(user, *, include=None):
    """Suppliers selectable on direct financial entries and forecasts, plus ``include`` (the record's
    current supplier, kept even when out of the editor's scope)."""
    suppliers = _scoped_suppliers_for(user)
    if include:
        return m.Supplier.objects.filter(Q(pk__in=suppliers.values("pk")) | Q(pk=include))
    return suppliers


def _scoped_suppliers_for(user):
    from core.permissions import globally_scoped, has_action_capability, permitted_unit_ids
    from core.unit_scope import authorization_only
    from governance.services.contracts import scoped_suppliers

    if user is None or not user.is_authenticated:
        return m.Supplier.objects.none()
    finance_caps = (BUDGET, CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)
    with authorization_only(user):
        if has_action_capability(user, CapabilityCode.SUPPLIERS_MANAGE, "read") or any(
            globally_scoped(user, capability=cap) for cap in (CapabilityCode.CONTRACTS_INSPECT, *finance_caps)
        ):
            return scoped_suppliers(user, *finance_caps)
        finance_units = set().union(*(permitted_unit_ids(user, capability=cap) for cap in finance_caps))
        if not finance_units:
            return scoped_suppliers(user)
        contracted = scoped_suppliers(user, *finance_caps)
        return m.Supplier.objects.filter(
            Q(pk__in=contracted.values("pk")) | Q(contracts__isnull=True)
        ).distinct()


def entries_for(user, action: str = "read"):
    """The ledger: contract entries by the contract's unit, direct expenses by the appropriation's unit."""

    from governance.services.financial_access import WRITE_ROLES

    write = action not in ("read", "export")

    def build():
        base = m.FinancialEntry.objects.all()
        contract = scope_queryset(
            base.filter(contract__isnull=False),
            user,
            "contract__unit_id",
            roles=roles(action, *(WRITE_ROLES if write else CONTRACT_READERS)),
        )
        direct = scope_queryset(
            base.filter(contract__isnull=True),
            user,
            "appropriation__unit_id",
            roles=roles(action, *(WRITE_ROLES if write else (BUDGET, *WRITE_ROLES))),
        )
        return base.filter(Q(pk__in=contract.values("pk")) | Q(pk__in=direct.values("pk")))

    return _scoped(user, ("entries", action), build)


def filter_entries(
    entries,
    *,
    year="",
    entry_type="",
    query="",
    scope="",
    item="",
    supplier="",
    process_reference="",
    appropriation="",
    entry="",
):
    """The ledger filters shared by the list and its export."""
    for field, value in (("appropriation_id", appropriation), ("pk", entry)):
        if value:
            entries = entries.filter(**{field: value}) if _is_uuid(value) else entries.none()
    if process_reference := process_reference.strip():
        entries = entries.filter(process_reference__icontains=process_reference)
    if supplier:
        # The supplier page's link: that supplier's contract and direct entries; an unknown one lists nothing.
        entries = (
            entries.filter(Q(contract__supplier_id=supplier) | Q(supplier_id=supplier))
            if _is_uuid(supplier)
            else entries.none()
        )
    if item:
        # A plan budget item and its earlier revisions; an unknown item lists nothing.
        found = m.PlanningBudgetItem.objects.filter(pk=item).first() if _is_uuid(item) else None
        entries = entries.filter(budget_item__in=m.budget_item_lineage(found)) if found else entries.none()
    years = filter_values({"year": year}, "year")
    years = [
        int(value)
        for value in years
        if len(value) == 4 and value.isascii() and value.isdigit() and 2000 <= int(value) <= 2100
    ]
    if years:
        entries = entries.filter(fiscal_year__in=years)
    if entry_type:
        entries = entries.filter(entry_type__in=filter_values({"type": entry_type}, "type"))
    scopes = filter_values({"scope": scope}, "scope")
    if scopes == ["contract"]:
        entries = entries.filter(contract__isnull=False)
    elif scopes == ["direct"]:
        entries = entries.filter(contract__isnull=True)
    if query := query.strip():
        entries = entries.filter(
            Q(reference__icontains=query)
            | Q(description__icontains=query)
            | Q(contract__number__icontains=query)
            | Q(contract__supplier__legal_name__icontains=query)
            | Q(supplier__legal_name__icontains=query)
            | Q(appropriation__code__icontains=query)
        )
    return entries


def _is_uuid(value) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False
    return True


def forecasts_for(user, action: str = "read"):
    # Contract forecasts are read like the contract ledger (entries_for); the budget office changes them.
    contract_roles = CONTRACT_READERS if action in {"read", "export"} else (BUDGET,)

    def build():
        base = m.FinancialForecast.objects.all()
        contract = scope_queryset(
            base.filter(contract__isnull=False),
            user,
            "contract__unit_id",
            roles=roles(action, *contract_roles),
        )
        direct = scope_queryset(
            base.filter(contract__isnull=True), user, "appropriation__unit_id", roles=roles(action, BUDGET)
        )
        return base.filter(Q(pk__in=contract.values("pk")) | Q(pk__in=direct.values("pk")))

    return _scoped(user, ("forecasts", action), build)


def contracts_for(user, action: str = "read"):
    return _scoped(
        user,
        ("contracts", action),
        lambda: scope_queryset(
            m.Contract.objects.all(), user, "unit_id", roles=roles(action, *CONTRACT_READERS)
        ),
    )


def in_force_items():
    """Budget items of the approved, current revision of each tactical or consolidated plan."""
    return m.PlanningBudgetItem.objects.filter(m.in_force_q()).exclude(
        plan_revision__plan__kind=m.ICTPlanKind.STRATEGIC
    )


def items_within(items, appropriations):
    """Plan budget items that name no appropriation, or one of ``appropriations``."""
    return items.filter(Q(appropriation__isnull=True) | Q(appropriation__in=appropriations))


def signed_amount():
    """An entry's effect on its type: reversals subtract."""
    return Case(When(entry_type=T.REVERSAL, then=-F("amount")), default=F("amount"), output_field=MONEY)


def of_type(entries, entry_type):
    """Entries of ``entry_type`` and the reversals of such entries."""
    return entries.filter(
        Q(entry_type=entry_type) | Q(entry_type=T.REVERSAL, reversal_of__entry_type=entry_type)
    )


def net_by(entries, entry_type, *fields) -> dict:
    """Net amount of ``entry_type`` grouped by ``fields`` (a single field gives plain keys)."""
    rows = of_type(entries, entry_type).values(*fields).annotate(total=Sum(signed_amount())).order_by()
    if len(fields) == 1:
        return {row[fields[0]]: row["total"] or ZERO for row in rows}
    return {tuple(row[field] for field in fields): row["total"] or ZERO for row in rows}


def mark_fully_reversed(entries) -> None:
    """Set ``fully_reversed`` on each entry: nothing of it is left to reverse."""
    reversed_by = dict(
        m.FinancialEntry.objects.filter(reversal_of__in=[entry.pk for entry in entries])
        .values("reversal_of")
        .annotate(total=Sum("amount"))
        .values_list("reversal_of", "total")
        .order_by()
    )
    for entry in entries:
        entry.fully_reversed = reversed_by.get(entry.pk, ZERO) >= entry.amount


def payee_key(contract_id, supplier_id, appropriation_id):
    return ("contract", contract_id) if contract_id else ("direct", supplier_id, appropriation_id)


PAYEE_FIELDS = ("contract_id", "supplier_id", "appropriation_id")


def default_fiscal_year(payee, occurred_on: date, entry_type, *, amount=None, charged=None) -> int:
    """The fiscal year of an entry left blank: the year of its date, except for an execution.

    A recognized obligation or payment takes the year of the appropriation or budget item it charges, else the
    oldest earlier year of the payee with enough left to execute (committed and not recognized, or recognized
    and not paid): January pays what December committed.
    """
    year = occurred_on.year
    if entry_type not in (T.SETTLEMENT, T.PAYMENT):
        return year
    if charged is not None:
        return charged.fiscal_year
    entries = m.FinancialEntry.objects.filter(fiscal_year__lt=year)
    entries = (
        entries.filter(contract_id=payee[1])
        if payee[0] == "contract"
        else entries.filter(contract__isnull=True, supplier_id=payee[1], appropriation_id=payee[2])
    )
    source, executed = (
        (T.COMMITMENT, T.SETTLEMENT) if entry_type == T.SETTLEMENT else (T.SETTLEMENT, T.PAYMENT)
    )
    done = net_by(entries, executed, "fiscal_year")
    return min(
        (
            fiscal_year
            for fiscal_year, total in net_by(entries, source, "fiscal_year").items()
            if (left := total - done.get(fiscal_year, ZERO)) > 0 and left >= (amount or ZERO)
        ),
        default=year,
    )


def blank_fiscal_year(fields, contract=None) -> int:
    """``default_fiscal_year`` of an entry from its submitted fields (form, API or import row)."""
    contract = fields.get("contract") or contract
    supplier, appropriation = fields.get("supplier"), fields.get("appropriation")
    return default_fiscal_year(
        payee_key(contract and contract.pk, supplier and supplier.pk, appropriation and appropriation.pk),
        fields["occurred_on"],
        fields.get("entry_type"),
        amount=fields.get("amount"),
        charged=appropriation or fields.get("budget_item"),
    )


# Appropriations ----------------------------------------------------------------------------------------


def appropriation_rows(appropriations) -> list[dict]:
    """Initial, movements, authorized, planned, committed, recognized, paid and available per appropriation."""
    appropriations = list(appropriations)
    ids = [appropriation.pk for appropriation in appropriations]
    own = dict(
        m.BudgetMovement.objects.filter(appropriation_id__in=ids)
        .values("appropriation_id")
        .annotate(
            total=Sum(
                Case(
                    When(kind=m.MovementKind.SUPPLEMENT, then=F("amount")),
                    default=-F("amount"),
                    output_field=MONEY,
                )
            )
        )
        .values_list("appropriation_id", "total")
    )
    incoming = dict(
        m.BudgetMovement.objects.filter(target_id__in=ids)
        .values("target_id")
        .annotate(total=Sum("amount"))
        .values_list("target_id", "total")
    )
    planned = dict(
        in_force_items()
        .filter(appropriation_id__in=ids)
        .values("appropriation_id")
        .annotate(total=Sum("planned_amount"))
        .values_list("appropriation_id", "total")
    )
    entries = m.FinancialEntry.objects.filter(appropriation_id__in=ids)
    committed = net_by(entries, T.COMMITMENT, "appropriation_id")
    settled = net_by(entries, T.SETTLEMENT, "appropriation_id")
    paid = net_by(entries, T.PAYMENT, "appropriation_id")
    rows = []
    for appropriation in appropriations:
        key = appropriation.pk
        movements = (own.get(key) or ZERO) + (incoming.get(key) or ZERO)
        authorized = appropriation.initial_amount + movements
        rows.append(
            {
                "appropriation": appropriation,
                "initial": appropriation.initial_amount,
                "movements": movements,
                "authorized": authorized,
                "planned": planned.get(key) or ZERO,
                "committed": committed.get(key, ZERO),
                "settled": settled.get(key, ZERO),
                "paid": paid.get(key, ZERO),
                "available": authorized - committed.get(key, ZERO),
            }
        )
    return rows


def position_totals(rows) -> dict:
    keys = ("initial", "movements", "authorized", "planned", "committed", "settled", "paid", "available")
    return {key: sum((row[key] for row in rows), ZERO) for key in keys}


def appropriation_issues(revision) -> list[str]:
    """A plan revision cannot plan more on an appropriation than it authorizes, with the other plans in force."""
    items = list(
        revision.planningbudgetitems.filter(appropriation__isnull=False).select_related("appropriation")
    )
    issues = []
    for appropriation in {item.appropriation for item in items}:
        others = (
            in_force_items()
            .filter(appropriation=appropriation)
            .exclude(plan_revision__plan_id=revision.plan_id)
            .aggregate(total=Sum("planned_amount"))["total"]
            or ZERO
        )
        own = sum((item.planned_amount for item in items if item.appropriation_id == appropriation.pk), ZERO)
        authorized = appropriation.authorized()
        if others + own > authorized:
            issues.append(
                gettext(
                    "Planned amounts exceed appropriation {value0}: authorized {value1}, planned {value2}."
                ).format(
                    value0=appropriation.code,
                    value1=format_money(authorized),
                    value2=format_money(others + own),
                )
            )
    return issues


# Contract schedule -------------------------------------------------------------------------------------


def contract_term(contract, instruments) -> tuple[Decimal | None, date | None, date | None]:
    """Global value and term months of a contract, from its latest valued instrument.

    An instrument's value is the contract's global value after it, so the schedule spreads it over the
    whole term (first start to current end), not over the instrument's own period (R5-FIN-01).
    """
    valued = [item for item in instruments if item.value is not None]
    latest = (m.instruments_in_value_order(valued) or [None])[-1]
    starts = [item.start_date for item in instruments if item.start_date]
    start, end = (min(starts) if starts else None), contract.current_end_date
    if latest is None or not start or not end or end < start:
        return None, None, None
    # ponytail: a flat rate over the whole term — a renewal at a new price averages both periods;
    # month adjustments and recognized actuals correct it. Per-instrument segments if that matters.
    return latest.value, start.replace(day=1), end.replace(day=1)


def contract_schedule(contract, year: int, *, actual=None, overrides=None, today_month=None) -> list[dict]:
    """Twelve accrual cells: actual recognized obligations, else the adjusted month, else the generated rate."""
    today_month = today_month or current_month()
    if actual is None:
        actual = {
            month: total
            for (contract_id, month), total in net_by(
                m.FinancialEntry.objects.filter(contract=contract, accrual_period__year=year),
                T.SETTLEMENT,
                "contract_id",
                "accrual_period",
            ).items()
        }
    if overrides is None:
        overrides = dict(
            contract.financial_forecasts.filter(period__year=year).values_list("period", "amount")
        )
    value, start, end = contract_term(contract, list(contract.instruments.all()))
    if value is not None:
        quantum, months = money_quantum(), month_span(start, end)

        def through(month):
            # Round the running total, not each month, so the term adds up to the value.
            return (value * month_span(start, month) / months).quantize(quantum)

    cells = []
    for month in year_months(year):
        if month in actual:
            cell = {"value": actual[month], "kind": "actual"}
        elif month in overrides:
            cell = {"value": overrides[month], "kind": "override"}
        elif value is not None and start <= month <= end and contract.status != m.ContractStatus.CLOSED:
            cell = {"value": through(month) - through(add_months(month, -1)), "kind": "generated"}
        else:
            cell = {"value": ZERO, "kind": ""}
        cell["month"] = month
        cell["pending"] = cell["kind"] in {"override", "generated"} and month < today_month
        cells.append(cell)
    return cells


# Projections -------------------------------------------------------------------------------------------


def _pipeline_rows(user, year: int, action: str = "read") -> list[dict]:
    """Procurements spread their projected disbursement from the expected start until contracted.

    The allocation less the schedules of the contracts already awarded stays in the pipeline until the
    procurement is contracted and every awarded contract has a schedule (a valued, dated instrument).
    """
    today_month = current_month()
    procurements = _scoped(
        user,
        ("pipeline", action),
        lambda: scope_queryset(
            m.PlanningProcurement.objects.exclude(state="CANCELLED").exclude(demand__visibility="RESTRICTED"),
            user,
            "demand__unit_id",
            roles=roles(action, BUDGET),
        ),
    )
    totals = dict(
        m.PlanningProcurementAllocation.objects.filter(procurement__in=procurements, fiscal_year=year)
        .values("procurement_id")
        .annotate(total=Sum("amount"))
        .values_list("procurement_id", "total")
    )
    awarded = defaultdict(set)
    for procurement_id, contract_id in m.ProcurementLot.objects.filter(
        procurement__in=procurements.filter(pk__in=totals), contract__isnull=False
    ).values_list("procurement_id", "contract_id"):
        awarded[procurement_id].add(contract_id)
    contracts = m.Contract.objects.filter(pk__in=set().union(*awarded.values())).prefetch_related(
        "instruments"
    )
    with_term = {
        contract.pk: contract
        for contract in contracts
        if contract_term(contract, contract.instruments.all())[0] is not None
    }
    scheduled = {}

    def schedule_total(contract_id):
        # A contract without a schedule yet projects nothing: the allocation keeps its share.
        if contract_id not in with_term:
            return ZERO
        if contract_id not in scheduled:
            cells = contract_schedule(with_term[contract_id], year)
            scheduled[contract_id] = sum((cell["value"] for cell in cells), ZERO)
        return scheduled[contract_id]

    rows = []
    for procurement in procurements.filter(pk__in=totals).select_related("demand"):
        contract_ids = awarded.get(procurement.pk, set())
        if procurement.state == "CONTRACTED" and contract_ids <= set(with_term):
            continue
        # ponytail: a contract awarded lots of several procurements counts in full against each of them;
        # split its schedule by lot value if that case matters.
        remainder = totals[procurement.pk] - sum((schedule_total(pk) for pk in contract_ids), ZERO)
        if remainder <= 0:
            continue
        first = date(year, 1, 1)
        if procurement.expected_start:
            if procurement.expected_start.year > year:
                continue
            first = max(first, procurement.expected_start.replace(day=1))
        # Divide whole currency units and spread the remainder without changing the annual total.
        quantum = money_quantum()
        monthly_units, extra_months = divmod(remainder / quantum, 13 - first.month)
        share = monthly_units * quantum
        rows.append(
            {
                "group": "pipeline",
                "key": ("pipeline", procurement.pk),
                "label": procurement.title,
                "object": procurement,
                "cells": [
                    {
                        "month": month,
                        "value": (
                            share + (quantum if month.month - first.month < extra_months else ZERO)
                            if month >= first
                            else ZERO
                        ),
                        "kind": "generated" if month >= first else "",
                        "pending": month >= first and month < today_month,
                    }
                    for month in year_months(year)
                ],
            }
        )
    return rows


def accrual_rows(user, year: int, action: str = "read") -> list[dict]:
    """Rows of expected accrual per month: contracts, expenses without a contract, and the pipeline.

    ``action`` is the capability action the rows are read for: "export" for the projection workbook.
    """
    today_month = current_month()
    entries = entries_for(user, action)
    actual = net_by(entries.filter(accrual_period__year=year), T.SETTLEMENT, *PAYEE_FIELDS, "accrual_period")
    by_payee = defaultdict(dict)
    for (contract_id, supplier_id, appropriation_id, month), total in actual.items():
        # A contract charged to several appropriations has one row per appropriation: add them up.
        cells = by_payee[payee_key(contract_id, supplier_id, appropriation_id)]
        cells[month] = cells.get(month, ZERO) + total
    forecasts = forecasts_for(user, action).filter(period__year=year)
    overrides = defaultdict(dict)
    direct_forecasts = defaultdict(lambda: defaultdict(lambda: ZERO))
    for forecast in forecasts:
        if forecast.contract_id:
            overrides[forecast.contract_id][forecast.period] = forecast.amount
        else:
            key = payee_key(None, forecast.supplier_id, forecast.appropriation_id)
            direct_forecasts[key][forecast.period] += forecast.amount
    start, end = date(year, 1, 1), date(year, 12, 31)
    contracts = (
        contracts_for(user, action)
        .filter(
            Q(pk__in=[key[1] for key in by_payee if key[0] == "contract"])
            # An adjusted month counts even outside the dated term, as the contract page shows it.
            | Q(pk__in=list(overrides))
            | Q(current_end_date__gte=start, instruments__start_date__lte=end)
        )
        .distinct()
        .select_related("supplier", "unit")
        .prefetch_related("instruments")
        .order_by("number", "pk")
    )
    rows = []
    for contract in contracts:
        cells = contract_schedule(
            contract,
            year,
            actual=by_payee.get(("contract", contract.pk), {}),
            overrides=overrides.get(contract.pk, {}),
            today_month=today_month,
        )
        if any(cell["value"] for cell in cells):
            rows.append(
                {
                    "group": "contract",
                    "key": ("contract", contract.pk),
                    "label": str(contract),
                    "object": contract,
                    "cells": cells,
                }
            )
    direct_keys = {key for key in by_payee if key[0] == "direct"} | set(direct_forecasts)
    suppliers = m.Supplier.objects.in_bulk({key[1] for key in direct_keys})
    appropriations = m.BudgetAppropriation.objects.in_bulk({key[2] for key in direct_keys})

    def direct_order(key):
        supplier, appropriation = suppliers.get(key[1]), appropriations.get(key[2])
        return (
            supplier.legal_name if supplier else "",
            appropriation.code if appropriation else "",
            str(key),
        )

    for key in sorted(direct_keys, key=direct_order):
        cells = []
        for month in year_months(year):
            if month in by_payee.get(key, {}):
                cell = {"value": by_payee[key][month], "kind": "actual"}
            elif month in direct_forecasts.get(key, {}):
                cell = {"value": direct_forecasts[key][month], "kind": "override"}
            else:
                cell = {"value": ZERO, "kind": ""}
            cell["month"] = month
            cell["pending"] = cell["kind"] == "override" and month < today_month
            cells.append(cell)
        supplier, appropriation = suppliers.get(key[1]), appropriations.get(key[2])
        rows.append(
            {
                "group": "direct",
                "key": key,
                "label": f"{supplier.legal_name if supplier else '—'} · {appropriation.code if appropriation else '—'}",
                "object": appropriation,
                "cells": cells,
            }
        )
    return rows + _pipeline_rows(user, year, action)


def _outstanding_due(entries, term_days: int) -> dict:
    """Recognized obligations not yet paid, per payee and due month; payments clear the oldest first."""
    settlements = defaultdict(list)
    reversed_amounts = dict(
        entries.filter(entry_type=T.REVERSAL, reversal_of__entry_type=T.SETTLEMENT)
        .values("reversal_of_id")
        .annotate(total=Sum("amount"))
        .values_list("reversal_of_id", "total")
    )
    # The whole history decides what payments cleared: read plain tuples, not model instances.
    rows = (
        entries.filter(entry_type=T.SETTLEMENT)
        .order_by("occurred_on", "created_at")
        .values_list("pk", *PAYEE_FIELDS, "occurred_on", "amount")
    )
    for pk, contract_id, supplier_id, appropriation_id, occurred_on, amount in rows:
        amount -= reversed_amounts.get(pk) or ZERO
        if amount > 0:
            settlements[payee_key(contract_id, supplier_id, appropriation_id)].append((occurred_on, amount))
    # A contract paid from several appropriations has one row per appropriation: add them up.
    paid = defaultdict(lambda: ZERO)
    for key, total in net_by(entries, T.PAYMENT, *PAYEE_FIELDS).items():
        paid[payee_key(*key)] += total
    due = defaultdict(lambda: defaultdict(lambda: ZERO))
    for key, rows in settlements.items():
        remaining_paid = paid.get(key, ZERO)
        for occurred_on, amount in rows:
            cleared = min(amount, max(remaining_paid, ZERO))
            remaining_paid -= cleared
            if amount - cleared > 0:
                # Entries recorded before dates were bounded may sit near date.max: they fall due on their own date.
                due_on = occurred_on + timedelta(days=term_days) if occurred_on.year <= 2200 else occurred_on
                due[key][due_on.replace(day=1)] += amount - cleared
    return due


def cash_rows(user, year: int, action: str = "read") -> list[dict]:
    """Rows of expected payments per month: actual payments in past months; dues and shifted accruals ahead."""
    term = organization_settings().payment_term_days
    today_month = current_month()
    entries = entries_for(user, action)
    payments = net_by(
        entries.filter(occurred_on__year=year).annotate(month=TruncMonth("occurred_on")),
        T.PAYMENT,
        *PAYEE_FIELDS,
        "month",
    )
    paid = defaultdict(dict)
    for (contract_id, supplier_id, appropriation_id, month), total in payments.items():
        # A contract charged to several appropriations has one row per appropriation: add them up.
        cells = paid[payee_key(contract_id, supplier_id, appropriation_id)]
        cells[month] = cells.get(month, ZERO) + total
    due = _outstanding_due(entries, term)
    expected = defaultdict(lambda: defaultdict(lambda: ZERO))
    for key, months in due.items():
        for month, amount in months.items():
            expected[key][max(month, today_month)] += amount
    # Forecast accruals of this year and the end of the previous one fall due after the payment term.
    labels, objects = {}, {}
    for source_year in (year - 1, year):
        for row in accrual_rows(user, source_year, action):
            key = row["key"]
            labels[key], objects[key] = (row["group"], row["label"]), row["object"]
            for cell in row["cells"]:
                if cell["kind"] not in {"override", "generated"}:
                    continue
                # Unrecognized months of past years are carried-over matters, not cash forecasts.
                if cell["pending"] and cell["month"].year != today_month.year:
                    continue
                expected[key][max(payment_month(cell["month"], term), today_month)] += cell["value"]
    rows = []
    keys = list(dict.fromkeys([*labels, *paid, *expected]))
    payees = _payees(key for key in keys if key not in labels)
    for key in keys:
        cells = []
        for month in year_months(year):
            if month < today_month:
                value, kind = paid.get(key, {}).get(month, ZERO), "actual"
            else:
                value = paid.get(key, {}).get(month, ZERO) + expected.get(key, {}).get(month, ZERO)
                kind = "generated" if expected.get(key, {}).get(month) else "actual"
            cells.append({"month": month, "value": value, "kind": kind if value else "", "pending": False})
        if not any(cell["value"] for cell in cells):
            continue
        group, label = labels.get(key) or (key[0], payees[key][0])
        obj = objects.get(key) or (payees[key][1] if key in payees else None)
        rows.append({"group": group, "key": key, "label": label, "object": obj, "cells": cells})
    return rows


def _payees(keys) -> dict:
    """Label and contract (None without one) of each payee key, in at most three queries."""
    keys = set(keys)
    contracts = m.Contract.objects.select_related("supplier", "unit").in_bulk(
        {key[1] for key in keys if key[0] == "contract"}
    )
    direct = [key for key in keys if key[0] == "direct"]
    suppliers = m.Supplier.objects.in_bulk({key[1] for key in direct})
    appropriations = m.BudgetAppropriation.objects.in_bulk({key[2] for key in direct})
    payees = {}
    for key in keys:
        if key[0] == "contract":
            contract = contracts.get(key[1])
            payees[key] = (str(contract) if contract else "—", contract)
        else:
            supplier, appropriation = suppliers.get(key[1]), appropriations.get(key[2])
            label = (
                f"{supplier.legal_name if supplier else '—'} · {appropriation.code if appropriation else '—'}"
            )
            payees[key] = (label, None)
    return payees


def projection(user, year: int, basis: str, action: str = "read") -> dict:
    rows = accrual_rows(user, year, action) if basis == ACCRUAL else cash_rows(user, year, action)
    for row in rows:
        row["total"] = sum((cell["value"] for cell in row["cells"]), ZERO)
    totals = [sum((row["cells"][index]["value"] for row in rows), ZERO) for index in range(12)]
    cumulative, running = [], ZERO
    for total in totals:
        running += total
        cumulative.append(running)
    groups = [
        (group, label, [row for row in rows if row["group"] == group])
        for group, label in (
            ("contract", gettext("Contracts")),
            ("direct", gettext("Expenses without a contract")),
            ("pipeline", gettext("Procurements in progress")),
        )
    ]
    return {
        "months": year_months(year),
        "groups": [group for group in groups if group[2]],
        "totals": totals,
        "cumulative": cumulative,
        "total": running,
        "rows": rows,
        # Month-labelled pairs let the footer rows read as cards on small screens.
        "monthly_totals": list(zip(year_months(year), totals, strict=True)),
        "monthly_cumulative": list(zip(year_months(year), cumulative, strict=True)),
    }


# Carried-over commitments ------------------------------------------------------------------------------


def carried_over(user, year: int) -> list[dict]:
    """Commitments of earlier fiscal years still unpaid on 1 January, and what happened to them this year."""
    start, end = date(year, 1, 1), date(year, 12, 31)
    entries = entries_for(user).filter(fiscal_year__lt=year)
    before = entries.filter(occurred_on__lt=start)
    during = entries.filter(occurred_on__range=(start, end))

    def by_payee(entries, entry_type):
        # Executions match the commitment by payee, as in the projections, whatever appropriation they name.
        totals = defaultdict(lambda: ZERO)
        for (*payee, fiscal_year), total in net_by(entries, entry_type, *PAYEE_FIELDS, "fiscal_year").items():
            totals[payee_key(*payee), fiscal_year] += total
        return totals

    committed = by_payee(before, T.COMMITMENT)
    settled_before = by_payee(before, T.SETTLEMENT)
    paid_before = by_payee(before, T.PAYMENT)
    settled = by_payee(during, T.SETTLEMENT)
    paid = by_payee(during, T.PAYMENT)
    cancelled = {
        key: -total for key, total in by_payee(during.filter(entry_type=T.REVERSAL), T.COMMITMENT).items()
    }
    rows = []
    keys = set(committed) | set(settled_before)
    payees = _payees(payee for payee, _fiscal_year in keys)
    for payee, fiscal_year in sorted(keys, key=lambda key: (key[1], payees[key[0]][0], str(key[0]))):
        key = (payee, fiscal_year)
        opening = committed.get(key, ZERO) - paid_before.get(key, ZERO)
        if opening <= 0:
            continue
        recognized = settled_before.get(key, ZERO) - paid_before.get(key, ZERO)
        row = {
            "fiscal_year": fiscal_year,
            "label": payees[payee][0],
            "contract_id": payee[1] if payee[0] == "contract" else None,
            "opening": opening,
            "recognized": recognized,
            "unrecognized": opening - recognized,
            "settled": settled.get(key, ZERO),
            "paid": paid.get(key, ZERO),
            "cancelled": cancelled.get(key, ZERO),
        }
        row["closing"] = opening - row["paid"] - row["cancelled"]
        rows.append(row)
    return rows


CARRIED_OVER_AMOUNTS = ("opening", "recognized", "unrecognized", "settled", "paid", "cancelled", "closing")


def carried_over_totals(rows) -> dict:
    """The footer of the carried-over commitments: each amount column added up."""
    return {key: sum((row[key] for row in rows), ZERO) for key in CARRIED_OVER_AMOUNTS}


def early_execution_warning(entry) -> str | None:
    """A recognized obligation or payment dated before every commitment of its fiscal year for the same payee is
    recorded (a regularization), but the monthly views then show it before what it executes."""
    if entry.entry_type not in {T.SETTLEMENT, T.PAYMENT}:
        return None
    payee = (
        {"contract_id": entry.contract_id}
        if entry.contract_id
        else {
            "contract__isnull": True,
            "supplier_id": entry.supplier_id,
            "appropriation_id": entry.appropriation_id,
        }
    )
    first = (
        m.FinancialEntry.objects.filter(entry_type=T.COMMITMENT, fiscal_year=entry.fiscal_year, **payee)
        .order_by("occurred_on")
        .values_list("occurred_on", flat=True)
        .first()
    )
    if first is None or first <= entry.occurred_on:
        return None
    return gettext(
        "This entry is dated {value0}, before the first commitment of fiscal year {value1} for the same payee "
        "({value2}). It is recorded as entered; check the date."
    ).format(value0=format_date(entry.occurred_on), value1=entry.fiscal_year, value2=format_date(first))


# Alerts ------------------------------------------------------------------------------------------------


def commitment_cover(entries, year: int) -> dict:
    """What covers each contract's forecast for ``year``: the year's own commitments, plus what open commitments
    of earlier fiscal years had not recognized by 1 January, less cancellations within the reporting
    year. Reversing a prior-year recognition releases its commitment again. Later years never rewrite
    the historical coverage."""
    start, end = date(year, 1, 1), date(year + 1, 1, 1)
    contract_entries = entries.filter(contract__isnull=False, occurred_on__lt=end)
    cover = defaultdict(
        lambda: ZERO, net_by(contract_entries.filter(fiscal_year=year), T.COMMITMENT, "contract_id")
    )
    earlier = contract_entries.filter(fiscal_year__lt=year)
    recognized = net_by(
        earlier.filter(
            Q(occurred_on__lt=start) | Q(entry_type=T.REVERSAL, reversal_of__occurred_on__lt=start)
        ),
        T.SETTLEMENT,
        "contract_id",
        "fiscal_year",
    )
    for (contract_id, fiscal_year), committed in net_by(
        earlier, T.COMMITMENT, "contract_id", "fiscal_year"
    ).items():
        cover[contract_id] += max(committed - recognized.get((contract_id, fiscal_year), ZERO), ZERO)
    return cover


def alerts(user, year: int) -> list[dict]:
    """Planned beyond authorized, commitments short of the year's projection, and overdue payments."""
    found = []
    for row in appropriation_rows(appropriations_for(user).filter(fiscal_year=year)):
        if row["planned"] > row["authorized"]:
            found.append(
                {
                    "kind": "appropriation",
                    "object": row["appropriation"],
                    "unit_id": row["appropriation"].unit_id,
                    "message": gettext(
                        "Appropriation {value0} plans {value1} against {value2} authorized."
                    ).format(
                        value0=row["appropriation"].code,
                        value1=format_money(row["planned"]),
                        value2=format_money(row["authorized"]),
                    ),
                }
            )
    entries = entries_for(user)
    committed = commitment_cover(entries, year)
    for row in accrual_rows(user, year):
        # A closed contract takes no new commitment: asking to reinforce it cannot be acted on.
        if row["group"] != "contract" or row["object"].status == m.ContractStatus.CLOSED:
            continue
        expected = sum((cell["value"] for cell in row["cells"]), ZERO)
        shortfall = expected - committed[row["object"].pk]
        if shortfall > 0:
            found.append(
                {
                    "kind": "commitment",
                    "object": row["object"],
                    "unit_id": row["object"].unit_id,
                    "message": gettext(
                        "Contract {value0} expects {value1} this year but committed {value2}; reinforce the commitment."
                    ).format(
                        value0=row["object"].display_number,
                        value1=format_money(expected),
                        value2=format_money(committed[row["object"].pk]),
                    ),
                }
            )
    today = timezone.localdate()
    term = organization_settings().payment_term_days
    overdue = {}
    for key, months in _outstanding_due(entries, term).items():
        total = sum((amount for month, amount in months.items() if month < today.replace(day=1)), ZERO)
        if total > 0:
            overdue[key] = total
    payees = _payees(overdue)
    # Expenses without a contract belong to their appropriation's unit.
    direct_units = dict(
        m.BudgetAppropriation.objects.filter(
            pk__in={key[2] for key in overdue if key[0] == "direct"}
        ).values_list("pk", "unit_id")
    )
    for key, total in overdue.items():
        label, contract = payees[key]
        found.append(
            {
                "kind": "overdue",
                "object": contract,
                "unit_id": contract.unit_id if contract else direct_units.get(key[2]),
                "message": gettext("{value0}: {value1} recognized and overdue for payment.").format(
                    value0=label, value1=format_money(total)
                ),
            }
        )
    return found


def contract_finance(contract, user, year: int) -> dict | None:
    """Monthly schedule of a contract for its detail page, when the user reads budget and finance."""
    from core.navigation import can_read_navigation

    if not can_read_navigation(user, "finance"):
        return None
    cells = contract_schedule(contract, year)
    return {"year": year, "cells": cells, "total": sum((cell["value"] for cell in cells), ZERO)}
