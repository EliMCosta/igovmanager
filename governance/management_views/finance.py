"""Budget and finance: appropriations, the ledger, accrual and cash projections, carried-over commitments."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max, Min
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme, urlencode
from django.utils.translation import gettext, ngettext, pgettext
from django.views.decorators.http import require_POST

from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import format_money
from core.models import AuditEvent, CapabilityCode
from core.module_access import availability_for_request
from core.navigation import navigation_read_required
from core.permissions import has_action_capability, scope_queryset
from governance.finance_models import month_start
from governance.forms import (
    BudgetAppropriationForm,
    BudgetMovementForm,
    DirectFinancialEntryForm,
    FinancialForecastForm,
    FinancialImportForm,
)
from governance.management_views.common import _check_action_unit, _limit_form_units, _page
from governance.models import (
    BudgetAppropriation,
    Contract,
    FinancialEntry,
    FinancialEntryType,
    FinancialForecast,
    MovementKind,
    PlanningProcurement,
    net_financial_amount,
)
from governance.services import finance
from governance.services.contracts import scoped_suppliers
from governance.services.exports import _xlsx
from governance.services.finance_imports import COLUMNS, import_entries
from governance.services.financial_access import (
    WRITE_ROLES,
    can_write_entry,
    has_entry_target,
    require_entry_permission,
)
from governance.services.planning_access import hidden_action_ids

BUDGET = CapabilityCode.BUDGET_MANAGE
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _parse_fiscal_year(value: str) -> int | None:
    if len(value) == 4 and value.isascii() and value.isdigit():
        parsed = int(value)
        if 2000 <= parsed <= 2100:
            return parsed
    return None


def finance_year(params) -> int:
    """The fiscal year a finance page reads: ?year= from 2000 to 2100, otherwise the current one."""
    parsed = _parse_fiscal_year(params.get("year", ""))
    return parsed if parsed is not None else timezone.localdate().year


def _year_choices(user, selected: int):
    """Years around today, every year the user's appropriations and entries cover, and the selected one."""
    years = {*range(timezone.localdate().year - 3, timezone.localdate().year + 3), selected}
    for rows in (finance.appropriations_for(user), finance.entries_for(user)):
        bounds = rows.aggregate(low=Min("fiscal_year"), high=Max("fiscal_year"))
        if bounds["low"] is not None:
            years.update(range(max(bounds["low"], 2000), min(bounds["high"], 2100) + 1))
    return [(value, value) for value in sorted(years)]


def _can(user, action: str, unit_id=None) -> bool:
    return has_action_capability(user, BUDGET, action, unit_id=None if unit_id is None else str(unit_id))


def _can_record(user) -> bool:
    return any(has_action_capability(user, role, "create") for role in WRITE_ROLES)


def _context(request, year: int, tab: str, **extra) -> dict:
    return {"year": year, "finance_tab": tab, "year_choices": _year_choices(request.user, year), **extra}


def readable_contracts(user) -> set:
    """Contracts the user can open: finance readers see more entries than contract_detail lets them open."""
    return set(scope_queryset(Contract.objects.all(), user).values_list("pk", flat=True))


def _safe_next(request, fallback: str) -> str:
    target = request.POST.get("next") or request.GET.get("next") or ""
    allowed = url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()})
    return target if allowed and target.startswith("/") else fallback


# Overview and appropriations ---------------------------------------------------------------------------


@navigation_read_required("finance")
def overview(request: HttpRequest) -> HttpResponse:
    year = finance_year(request.GET)
    rows = finance.appropriation_rows(finance.appropriations_for(request.user).filter(fiscal_year=year))
    # Contract entries recorded without an appropriation stay out of the rows above.
    unassigned = finance.entries_for(request.user).filter(fiscal_year=year, appropriation__isnull=True)
    without_appropriation = {
        key: net_financial_amount(unassigned, entry_type)
        for key, entry_type in (
            ("committed", FinancialEntryType.COMMITMENT),
            ("settled", FinancialEntryType.SETTLEMENT),
            ("paid", FinancialEntryType.PAYMENT),
        )
    }
    return render(
        request,
        "management/finance_overview.html",
        _context(
            request,
            year,
            "overview",
            totals=finance.position_totals(rows),
            alerts=finance.alerts(request.user, year),
            readable_contract_ids=readable_contracts(request.user),
            has_appropriations=bool(rows),
            appropriation_create_url=(
                reverse("management:finance-appropriation-create") + "?" + urlencode({"year": year})
                if _can(request.user, "create")
                else ""
            ),
            without_appropriation=without_appropriation if any(without_appropriation.values()) else None,
        ),
    )


APPROPRIATION_SORT_FIELDS = {"code": "code", "name": "name", "unit": "unit__code"}


@navigation_read_required("finance")
def appropriation_list(request: HttpRequest) -> HttpResponse:
    year = finance_year(request.GET)
    query = request.GET.get("q", "").strip()
    appropriations = finance.appropriations_for(request.user).filter(fiscal_year=year)
    if query:
        appropriations = appropriations.filter(code__icontains=query) | appropriations.filter(
            name__icontains=query
        )
    rows = finance.appropriation_rows(
        apply_sort(appropriations, request, APPROPRIATION_SORT_FIELDS, ("code",))
    )
    filters = list_filter_context(
        clear_url=reverse("management:finance-appropriation-list"),
        total=len(rows),
        filter_id="finance-appropriation-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Code or name")),
            choice_filter(
                "year",
                gettext("Fiscal year"),
                str(year),
                _year_choices(request.user, year),
                empty_label=gettext("Current year"),
                multiple=False,
            ),
        ],
        active_labels=[gettext("search: “{value0}”").format(value0=query) if query else None],
    )
    return render(
        request,
        "management/finance_appropriation_list.html",
        _context(
            request,
            year,
            "appropriations",
            rows=rows,
            totals=finance.position_totals(rows),
            can_create=_can(request.user, "create"),
            can_export=_can(request.user, "export"),
            **filters,
        ),
    )


@navigation_read_required("finance")
def appropriation_detail(request: HttpRequest, pk) -> HttpResponse:
    appropriation = get_object_or_404(finance.appropriations_for(request.user), pk=pk)
    row = finance.appropriation_rows([appropriation])[0]
    movements = (
        appropriation.movements.select_related("appropriation", "target")
        | appropriation.incoming_transfers.select_related("appropriation", "target")
    ).distinct()
    return render(
        request,
        "management/finance_appropriation_detail.html",
        _context(
            request,
            appropriation.fiscal_year,
            "appropriations",
            appropriation=appropriation,
            row=row,
            movements=[
                (movement, movement.signed_amount(appropriation), _movement_evidence(movement.reference))
                for movement in movements
            ],
            budget_items=_plan_links(
                _with_totals(
                    finance.in_force_items()
                    .filter(appropriation=appropriation)
                    .select_related("action", "plan_revision__plan__cycle"),
                    request.user,
                ),
                request.user,
            ),
            entries=finance.entries_for(request.user)
            .filter(appropriation=appropriation)
            .select_related("contract__supplier", "supplier", "reversal_of")
            .order_by("-occurred_on", "-created_at")[:50],
            forecasts=appropriation.forecasts.select_related("supplier"),
            can_edit=_can(request.user, "update", appropriation.unit_id),
        ),
    )


@navigation_read_required("finance")
def appropriation_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    appropriation = get_object_or_404(finance.appropriations_for(request.user, action), pk=pk) if pk else None
    if not _can(request.user, action):
        raise PermissionDenied
    form = BudgetAppropriationForm(
        request.POST or None, instance=appropriation, initial={"fiscal_year": finance_year(request.GET)}
    )
    _limit_form_units(form, request.user, BUDGET, action=action)
    if request.method == "POST" and form.is_valid():
        _check_action_unit(request.user, form.instance.unit_id, action, BUDGET)
        try:
            appropriation = form.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, gettext("Record saved.") if pk else gettext("Appropriation created."))
            return redirect("management:finance-appropriation-detail", pk=appropriation.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Edit appropriation") if pk else gettext("New appropriation"),
            "cancel_url": reverse("management:finance-appropriation-list"),
        },
    )


@navigation_read_required("finance")
def movement_create(request: HttpRequest, pk) -> HttpResponse:
    appropriation = get_object_or_404(finance.appropriations_for(request.user, "update"), pk=pk)
    _check_action_unit(request.user, appropriation.unit_id, "update", BUDGET)
    form = BudgetMovementForm(request.POST or None, initial={"occurred_on": timezone.localdate()})
    form.instance.appropriation = appropriation
    form.fields["target"].queryset = (
        finance.appropriations_for(request.user, "update")
        .filter(fiscal_year=appropriation.fiscal_year)
        .exclude(pk=appropriation.pk)
    )
    if request.method == "POST" and form.is_valid():
        if form.instance.kind == MovementKind.TRANSFER and form.instance.target_id:
            _check_action_unit(request.user, form.instance.target.unit_id, "update", BUDGET)
        try:
            movement = form.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            effect = movement.signed_amount(appropriation)
            messages.success(
                request,
                format_html(
                    '{} · {} {}{} · <a href="#movement-{}">{}</a>',
                    gettext("Supplement recorded.")
                    if movement.kind == MovementKind.SUPPLEMENT
                    else gettext("Budget movement recorded."),
                    gettext("Change in authorized credit"),
                    "+" if effect > 0 else "",
                    format_money(effect),
                    movement.pk,
                    movement.reference,
                ),
            )
            return redirect("management:finance-appropriation-detail", pk=appropriation.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("New budget movement"),
            "submit_label": gettext("Record budget movement"),
            "cancel_url": reverse("management:finance-appropriation-detail", args=[appropriation.pk]),
        },
    )


def _movement_evidence(reference):
    try:
        url = urlsplit(reference)
        if url.scheme in {"https", "http"} and url.hostname and not url.username:
            return reference
    except ValueError:
        pass
    return ""


@navigation_read_required("finance")
def export_appropriations(request: HttpRequest) -> HttpResponse:
    if not _can(request.user, "export"):
        raise PermissionDenied
    year = finance_year(request.GET)
    rows = finance.appropriation_rows(
        finance.appropriations_for(request.user, "export").filter(fiscal_year=year)
    )
    headers = [
        gettext("Code"),
        gettext("Name"),
        gettext("Unit"),
        gettext("Source of resources"),
        gettext("Expense nature"),
        gettext("Initial"),
        gettext("Movements"),
        gettext("Authorized"),
        pgettext("planned value", "Planned"),
        gettext("Committed"),
        gettext("Recognized"),
        gettext("Paid"),
        gettext("Available"),
    ]
    data = [
        [
            row["appropriation"].code,
            row["appropriation"].name,
            row["appropriation"].unit.code,
            row["appropriation"].funding_source,
            row["appropriation"].expense_nature,
            *(row[key] for key in ("initial", "movements", "authorized", "planned")),
            *(row[key] for key in ("committed", "settled", "paid", "available")),
        ]
        for row in rows
    ]
    return _workbook(request, data, headers, gettext("Appropriations"), f"appropriations-{year}")


def _plan_links(items, user) -> list:
    """Link each budget item to its plan for its readers; restricted actions stay hidden from the rest."""
    from governance.services.planning_access import scoped_planning_cycles
    from governance.services.planning_workspace import cycle_url

    readable = set(scoped_planning_cycles(user).values_list("pk", flat=True))
    hidden = hidden_action_ids(user)
    for item in items:
        cycle = item.plan_revision.plan.cycle
        visible = cycle.pk in readable
        item.plan_url = (
            cycle_url(cycle, "plan", revision=item.plan_revision, section="resources") + f"#item-{item.pk}"
            if visible
            else None
        )
        item.action_visible = bool(item.action_id and item.action_id not in hidden)
    return items


def _with_totals(items, user) -> list:
    from governance.services.contracts import item_totals

    items = list(items)
    for item in items:
        item.totals = item_totals(item, user=user)
    return items


def _workbook(
    request, rows, headers, title, basename, object_type="governance.budgetappropriation", metadata=None
) -> HttpResponse:
    AuditEvent.append(
        action="EXPORT",
        object_type=object_type,
        object_id="",
        actor=request.user,
        metadata={"spreadsheet": basename, **(metadata or {})},
    )
    response = HttpResponse(_xlsx(rows, str(title), headers=headers, title=title), content_type=XLSX)
    response["Content-Disposition"] = content_disposition_header(True, f"govtic-{basename}.xlsx")
    return response


# Ledger ------------------------------------------------------------------------------------------------


ENTRY_SORT_FIELDS = {
    "date": "occurred_on",
    "reference": "reference",
    "appropriation": "appropriation__code",
    "amount": "signed",
}


@navigation_read_required("finance")
def entry_list(request: HttpRequest) -> HttpResponse:
    year = request.GET.get("year", "").strip()
    entry_type = request.GET.get("type", "").strip()
    scope = request.GET.get("scope", "").strip()
    query = request.GET.get("q", "").strip()
    entry_type = entry_type if entry_type in FinancialEntryType.values else ""
    scope = scope if scope in {"contract", "direct"} else ""
    item = request.GET.get("item", "").strip()
    supplier = request.GET.get("supplier", "").strip()
    process_reference = request.GET.get("process_reference", "").strip()
    appropriation_id = request.GET.get("appropriation", "").strip()
    focused_entry = request.GET.get("entry", "").strip()
    appropriation = (
        finance.appropriations_for(request.user).filter(pk=appropriation_id).first()
        if finance._is_uuid(appropriation_id)
        else None
    )
    entries = finance.filter_entries(
        finance.entries_for(request.user),
        year=filter_values(request.GET, "year"),
        entry_type=filter_values(request.GET, "type", allowed=FinancialEntryType.values),
        query=query,
        scope=filter_values(request.GET, "scope", allowed=("contract", "direct")),
        item=item,
        supplier=supplier,
        process_reference=process_reference,
        appropriation=appropriation_id,
        entry=focused_entry,
    ).select_related(
        "contract__supplier",
        "supplier",
        "appropriation",
        "budget_item__action",
        "reversal_of__appropriation",
        "reversal_of__budget_item",
    )
    # Sort by the amount as the list shows it: a reversal reads negative.
    entries = entries.annotate(signed=finance.signed_amount())
    entries = apply_sort(entries, request, ENTRY_SORT_FIELDS, ("-occurred_on", "-created_at", "pk"))
    grouped_by_process = (
        request.GET.get("group", "process" if appropriation or process_reference else "") == "process"
    )
    if grouped_by_process:
        entries = entries.order_by("process_reference", *entries.query.order_by)
    page = _page(request, entries)
    finance.mark_fully_reversed(page.object_list)
    for entry in page:
        entry.can_edit_direct = not entry.contract_id and can_write_entry(request.user, entry, "update")
        entry.can_reverse_direct = (
            not entry.contract_id
            and not entry.fully_reversed
            and entry.entry_type
            in {FinancialEntryType.COMMITMENT, FinancialEntryType.SETTLEMENT, FinancialEntryType.PAYMENT}
            and can_write_entry(request.user, entry)
        )
    # The filter's label names only a supplier the user may read.
    supplier_name = (
        scoped_suppliers(request.user).filter(pk=supplier).values_list("legal_name", flat=True).first()
        if finance._is_uuid(supplier)
        else None
    )
    current = timezone.localdate().year
    scopes = [("contract", gettext("Contracts")), ("direct", gettext("Without a contract"))]
    filters = list_filter_context(
        clear_url=reverse("management:finance-entry-list"),
        total=page.paginator.count,
        filter_id="finance-entry-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, contract, supplier or appropriation"),
            ),
            choice_filter(
                "year",
                gettext("Fiscal year"),
                year if _parse_fiscal_year(year) is not None else "",
                _year_choices(request.user, _parse_fiscal_year(year) or current),
                empty_label=gettext("All years"),
            ),
            choice_filter("type", gettext("Type"), entry_type, FinancialEntryType.choices),
            choice_filter("scope", gettext("Origin"), scope, scopes),
            search_filter("process_reference", gettext("Case reference"), process_reference),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=query) if query else None,
            year or None,
            dict(FinancialEntryType.choices).get(entry_type),
            dict(scopes).get(scope),
            gettext("plan budget item") if item else None,
            supplier_name,
            process_reference,
            str(appropriation) if appropriation else None,
            gettext("Selected financial entry") if focused_entry else None,
        ],
        hidden={
            "item": item,
            "supplier": supplier,
            "appropriation": appropriation_id,
            "entry": focused_entry,
            "group": request.GET.get("group", "") if request.GET.get("group") in {"process", "none"} else "",
        },
    )
    from governance.services.export_registry import can_export

    return render(
        request,
        "management/finance_entry_list.html",
        _context(
            request,
            _parse_fiscal_year(year) or current,
            "entries",
            page=page,
            appropriation=appropriation,
            grouped_by_process=grouped_by_process,
            readable_contract_ids=readable_contracts(request.user),
            hidden_action_ids=hidden_action_ids(request.user),
            can_create=_can_record(request.user),
            # The import saves each row through the ledger rules, so it needs the same write access.
            can_import=_can_record(request.user),
            can_export=can_export(request.user, "FINANCIAL_ENTRIES"),
            **filters,
        ),
    )


@navigation_read_required("finance")
def entry_edit(request: HttpRequest, pk=None) -> HttpResponse:
    """Expenses without a contract; contract entries are recorded on the contract."""
    action = "update" if pk else "create"
    entry = (
        get_object_or_404(finance.entries_for(request.user, action).filter(contract__isnull=True), pk=pk)
        if pk
        else FinancialEntry()
    )
    if not any(has_action_capability(request.user, role, action) for role in WRITE_ROLES):
        raise PermissionDenied
    if pk:
        require_entry_permission(request.user, entry, action)
    appropriations = finance.ledger_appropriations_for(request.user, action)
    initial = None if pk else {"occurred_on": timezone.localdate()}
    if not pk and (original := request.GET.get("reversal_of", "").strip()):
        # "Reverse" on a ledger row: the form only offers the entries of the user's appropriations.
        initial.update(entry_type=FinancialEntryType.REVERSAL, reversal_of=original)
    form = DirectFinancialEntryForm(
        request.POST or None,
        instance=entry,
        appropriations=appropriations,
        user=request.user,
        initial=initial,
    )
    stage = request.POST.get("financial_stage")
    if request.method == "POST" and stage != "edit" and form.is_valid():
        entry = form.save(commit=False)
        if (
            not pk
            and stage == "review"
            and entry.entry_type
            in {
                FinancialEntryType.SETTLEMENT,
                FinancialEntryType.PAYMENT,
            }
        ):
            return _review_direct_entry(request, entry, form)
        try:
            with transaction.atomic():
                if has_entry_target(entry):
                    require_entry_permission(request.user, entry, action)
                entry.full_clean()
                if entry.appropriation_id:
                    require_entry_permission(request.user, entry, action)
                entry.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            if pk:
                messages.success(request, gettext("Record saved."))
            else:
                label = {
                    FinancialEntryType.COMMITMENT: gettext("Commitment recorded."),
                    FinancialEntryType.SETTLEMENT: gettext("Settlement recorded."),
                    FinancialEntryType.PAYMENT: gettext("Payment recorded."),
                }.get(entry.entry_type, gettext("Financial entry recorded."))
                url = reverse(
                    "management:finance-entry-list", query={"entry": entry.pk}, fragment=f"entry-{entry.pk}"
                )
                messages.success(
                    request,
                    format_html(
                        '{} · <a href="{}">{}</a> · {}',
                        label,
                        url,
                        entry.reference,
                        format_money(
                            -entry.amount if entry.entry_type == FinancialEntryType.REVERSAL else entry.amount
                        ),
                    ),
                )
                if entry.process_reference:
                    messages.info(
                        request,
                        format_html(
                            '{} · <a href="{}">{}</a>',
                            gettext("Case reference"),
                            reverse(
                                "management:finance-entry-list",
                                query={"process_reference": entry.process_reference, "group": "process"},
                            ),
                            entry.process_reference,
                        ),
                    )
            if warning := finance.early_execution_warning(entry):
                messages.warning(request, warning)
            return redirect("management:finance-entry-list")
    return render(
        request,
        "management/form.html" if pk else "management/direct_financial_form.html",
        {
            "form": form,
            "title": gettext("Edit expense without a contract")
            if pk
            else gettext("New expense without a contract"),
            "cancel_url": reverse("management:finance-entry-list"),
        },
    )


def _review_direct_entry(request, entry, form) -> HttpResponse:
    settlement = entry.entry_type == FinancialEntryType.SETTLEMENT
    preceding = FinancialEntryType.COMMITMENT if settlement else FinancialEntryType.SETTLEMENT
    peers = entry.execution_peers(entry.budget_item)
    balance = net_financial_amount(peers, preceding) - net_financial_amount(peers, entry.entry_type)
    net_references = finance.net_by(peers, preceding, "reference")
    references = list(
        peers.filter(
            pk__in=finance.entries_for(request.user).values("pk"),
            entry_type=preceding,
            reference__in=[reference for reference, amount in net_references.items() if amount > 0],
        ).order_by("-occurred_on", "reference")[:6]
    )
    return render(
        request,
        "management/direct_financial_review.html",
        {
            "entry": entry,
            "settlement": settlement,
            "balance": balance,
            "remaining": balance - entry.amount,
            "references": references[:5],
            "more_references": len(references) > 5,
            "fields": [(name, value) for name in form.fields for value in request.POST.getlist(name)],
        },
    )


@navigation_read_required("finance")
def entry_import(request: HttpRequest) -> HttpResponse:
    if not _can_record(request.user):
        raise PermissionDenied
    form = FinancialImportForm(request.POST or None, request.FILES or None)
    results = None
    if request.method == "POST" and form.is_valid():
        commit = request.POST.get("confirm") == "1"
        try:
            from governance.services.finance_imports import MAX_BYTES

            results = import_entries(
                request.user, form.cleaned_data["file"].read(MAX_BYTES + 1), commit=commit
            )
        except ValidationError as exc:
            form.add_error("file", "; ".join(exc.messages))
        else:
            if commit and not any(result["error"] for result in results):
                messages.success(
                    request,
                    ngettext("{value0} entry imported.", "{value0} entries imported.", len(results)).format(
                        value0=len(results)
                    ),
                )
                return redirect("management:finance-entry-list")
    return render(
        request,
        "management/finance_import.html",
        _context(
            request,
            timezone.localdate().year,
            "entries",
            form=form,
            results=results,
            columns=COLUMNS,
            failed=results is not None and any(result["error"] for result in results),
        ),
    )


# Projections -------------------------------------------------------------------------------------------


@navigation_read_required("finance")
def projection(request: HttpRequest, basis: str) -> HttpResponse:
    year = finance_year(request.GET)
    return render(
        request,
        "management/finance_projection.html",
        _context(
            request,
            year,
            basis,
            basis=basis,
            data=finance.projection(request.user, year, basis),
            current_month=finance.current_month(),
            readable_contract_ids=readable_contracts(request.user),
            payment_term=finance.organization_settings().payment_term_days,
            # Adjusting a month creates its forecast.
            can_adjust=_can(request.user, "create"),
            can_export=_can(request.user, "export"),
        ),
    )


@navigation_read_required("finance")
def export_projection(request: HttpRequest) -> HttpResponse:
    if not _can(request.user, "export"):
        raise PermissionDenied
    year = finance_year(request.GET)
    basis = finance.CASH if request.GET.get("basis") == finance.CASH else finance.ACCRUAL
    # The rows the user may export, not only read, as the other finance exports do.
    data = finance.projection(request.user, year, basis, "export")
    groups = {
        "contract": gettext("Contract"),
        "direct": gettext("Without a contract"),
        "pipeline": gettext("Procurement"),
    }
    rows = [
        [
            groups[row["group"]],
            row["label"],
            *(cell["value"] for cell in row["cells"]),
            row["total"],
        ]
        for row in data["rows"]
    ]
    rows.append([gettext("Total"), "", *data["totals"], data["total"]])
    headers = [
        gettext("Origin"),
        gettext("Item"),
        *(month.strftime("%Y-%m") for month in data["months"]),
        gettext("Total"),
    ]
    title = (
        gettext("Projected accrual budget") if basis == finance.ACCRUAL else gettext("Projected cash flow")
    )
    # Like the registered exports, the trail says which units' rows left and how many.
    return _workbook(
        request,
        rows,
        headers,
        title,
        f"{basis}-{year}",
        "governance.financialentry",
        {"unit_ids": _projection_units(data["rows"]), "rows": len(data["rows"])},
    )


def _projection_units(rows) -> list[str]:
    """Units of the exported rows: the contract's, the appropriation's, or the procurement demand's."""
    keys = [row["key"] for row in rows]
    unit_ids = {
        *Contract.objects.filter(pk__in=[key[1] for key in keys if key[0] == "contract"]).values_list(
            "unit_id", flat=True
        ),
        *BudgetAppropriation.objects.filter(
            pk__in=[key[2] for key in keys if key[0] == "direct"]
        ).values_list("unit_id", flat=True),
        *PlanningProcurement.objects.filter(
            pk__in=[key[1] for key in keys if key[0] == "pipeline"]
        ).values_list("demand__unit_id", flat=True),
    }
    return sorted(str(unit_id or "") for unit_id in unit_ids)


@navigation_read_required("finance")
def carryover(request: HttpRequest) -> HttpResponse:
    year = finance_year(request.GET)
    rows = finance.carried_over(request.user, year)
    return render(
        request,
        "management/finance_carryover.html",
        _context(
            request,
            year,
            "carryover",
            rows=rows,
            readable_contract_ids=readable_contracts(request.user),
            totals=finance.carried_over_totals(rows),
        ),
    )


# Forecasts ---------------------------------------------------------------------------------------------


def _forecast_unit(forecast):
    return forecast.contract.unit_id if forecast.contract_id else forecast.appropriation.unit_id


@navigation_read_required("finance")
def forecast_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if pk:
        forecast = get_object_or_404(finance.forecasts_for(request.user, action), pk=pk)
        _check_action_unit(request.user, _forecast_unit(forecast), action, BUDGET)
    else:
        forecast = FinancialForecast()
        if contract_pk := request.GET.get("contract") or request.POST.get("contract"):
            try:
                forecast.contract = get_object_or_404(finance.contracts_for(request.user), pk=contract_pk)
            except ValidationError as exc:
                raise PermissionDenied from exc
            _check_action_unit(request.user, forecast.contract.unit_id, action, BUDGET)
    if not _can(request.user, action):
        raise PermissionDenied
    initial = {}
    if period := request.GET.get("period", ""):
        try:
            initial["period"] = month_start(date.fromisoformat(period))
        except ValueError:
            pass
    if forecast.contract_id and initial.get("period") and not pk:
        existing = (
            finance.forecasts_for(request.user, "update")
            .filter(contract=forecast.contract, period=initial["period"])
            .first()
        )
        if existing is not None:
            return redirect(
                reverse("management:finance-forecast-edit", args=[existing.pk])
                + "?"
                + urlencode({"next": _safe_next(request, "")})
            )
    form = FinancialForecastForm(
        request.POST or None,
        instance=forecast,
        initial=initial,
        appropriations=finance.appropriations_for(request.user, action),
        user=request.user,
    )
    fallback = reverse("management:finance-accrual")
    if request.method == "POST" and form.is_valid():
        forecast = form.save(commit=False)
        try:
            forecast.full_clean()
            _check_action_unit(request.user, _forecast_unit(forecast), action, BUDGET)
            forecast.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, gettext("Record saved."))
            return redirect(_safe_next(request, fallback))
    title = (
        gettext("Adjust month of {value0}").format(value0=forecast.contract.display_number)
        if forecast.contract_id
        else gettext("Expected expense without a contract")
    )
    return render(
        request,
        "management/finance_forecast_form.html",
        {
            "form": form,
            "title": title,
            "forecast": forecast,
            "next": _safe_next(request, fallback),
            "cancel_url": _safe_next(request, fallback),
            "can_delete": bool(pk) and _can(request.user, "delete", _forecast_unit(forecast)),
        },
    )


@navigation_read_required("finance")
@require_POST
def forecast_delete(request: HttpRequest, pk) -> HttpResponse:
    forecast = get_object_or_404(finance.forecasts_for(request.user, "delete"), pk=pk)
    _check_action_unit(request.user, _forecast_unit(forecast), "delete", BUDGET)
    # Only a contract's adjusted month had a generated amount that comes back.
    message = (
        gettext("Adjustment removed; the generated amount applies again.")
        if forecast.contract_id
        else gettext("Forecast removed.")
    )
    forecast.delete()
    messages.success(request, message)
    return redirect(_safe_next(request, reverse("management:finance-accrual")))


def contract_schedule_context(request: HttpRequest, contract: Contract) -> dict | None:
    """The contract detail's monthly schedule, for readers of budget and finance while the module is on."""
    if not availability_for_request(request).enabled("finance"):
        return None
    year = finance_year(request.GET)
    schedule = finance.contract_finance(contract, request.user, year)
    if schedule is None:
        return None
    schedule["can_adjust"] = _can(request.user, "create", contract.unit_id)
    return schedule
