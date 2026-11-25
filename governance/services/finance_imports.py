"""CSV import of financial entries from the organization's accounting system.

Each row is saved through ``FinancialEntry.save()``, so imported entries obey the same rules and
per-type unit permissions as the form. A preview runs the whole file and rolls it back; a
confirmation keeps it only when every row is accepted. Where financial execution and payments are
segregated, obligations and the payments that follow them are imported in separate files.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, transaction
from django.utils.translation import gettext, gettext_lazy

from core.models import CapabilityCode
from core.module_access import current_availability
from core.permissions import has_action_capability
from governance import models as m
from governance.services.finance import (
    blank_fiscal_year,
    contracts_for,
    entries_for,
    in_force_items,
    items_within,
    ledger_appropriations_for,
    suppliers_for,
)
from governance.services.imports import ImportLimitExceeded, _check_import_time, bounded_import

MAX_BYTES = 5 * 1024 * 1024
REQUIRED = ("entry_type", "reference", "occurred_on", "amount")
COLUMNS = (
    ("entry_type", gettext_lazy("COMMITMENT, SETTLEMENT, PAYMENT or REVERSAL.")),
    ("reference", gettext_lazy("Document number in the accounting system.")),
    ("occurred_on", gettext_lazy("Date as YYYY-MM-DD.")),
    ("amount", gettext_lazy("Positive amount with a dot as decimal separator.")),
    (
        "fiscal_year",
        gettext_lazy(
            "Optional; defaults to the year of the date or, for a recognized obligation or payment, the year of the commitment it executes."
        ),
    ),
    (
        "contract",
        gettext_lazy("Contract number as NUMBER/YEAR; leave blank for an expense without a contract."),
    ),
    ("supplier_tax_id", gettext_lazy("Without a contract: tax identifier of a registered supplier.")),
    ("description", gettext_lazy("Without a contract: what was bought.")),
    ("appropriation", gettext_lazy("Appropriation code; required without a contract.")),
    ("budget_action", gettext_lazy("Optional: plan action code of the budget item.")),
    ("budget_category", gettext_lazy("Optional: budget line detail of the budget item.")),
    ("accrual_month", gettext_lazy("Recognized obligations: month as YYYY-MM.")),
    ("reversal_of", gettext_lazy("Reversals: reference of the original entry.")),
    ("process_reference", gettext_lazy("Optional case reference.")),
    ("notes", gettext_lazy("Optional notes.")),
    ("budget_exception_reason", gettext_lazy("Required without a plan budget item or appropriation.")),
)
WRITE_ROLES = (CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)


def parse(content: bytes) -> list[tuple[int, dict[str, str]]]:
    if len(content) > MAX_BYTES:
        raise ValidationError(gettext("The file is too large. Split it into smaller files."))
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(gettext("CSV should use UTF-8 encoding.")) from exc
    for delimiter in (";", ","):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            headers = [value.strip().lower() for value in next(reader)]
        except (StopIteration, csv.Error):
            continue
        if not set(REQUIRED).issubset(headers):
            continue
        if len(set(headers)) != len(headers):
            raise ValidationError(gettext("The CSV header contains duplicate columns."))
        rows = []
        try:
            for number, values in enumerate(reader, start=2):
                if not any(value.strip() for value in values):
                    continue
                if len(values) != len(headers):
                    raise ValidationError(
                        gettext("Line {value0} has {value1} fields; {value2} were expected.").format(
                            value0=number, value1=len(values), value2=len(headers)
                        )
                    )
                if len(rows) >= settings.LEDGER_IMPORT_MAX_ROWS:
                    raise ValidationError(
                        gettext("Import at most {value0} entries at a time.").format(
                            value0=settings.LEDGER_IMPORT_MAX_ROWS
                        )
                    )
                rows.append((number, dict(zip(headers, (value.strip() for value in values), strict=True))))
        except csv.Error as exc:
            raise ValidationError(
                gettext("Structurally invalid CSV near line {value0}.").format(value0=reader.line_num)
            ) from exc
        if not rows:
            raise ValidationError(gettext("The file has no entries to import."))
        return rows
    raise ValidationError(
        gettext("The CSV header must contain the columns: {value0}.").format(value0=", ".join(REQUIRED))
    )


def _date(value: str, invalid: str, *, month=False) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(f"{value}-01" if month else value)
    except ValueError as exc:
        raise ValidationError(invalid.format(value0=value)) from exc


def _build(user, data: dict[str, str], hidden_actions: set) -> m.FinancialEntry:
    if missing := [name for name in REQUIRED if not data.get(name)]:
        raise ValidationError(gettext("Fill in: {value0}.").format(value0=", ".join(missing)))
    entry_type = data.get("entry_type", "").upper()
    if entry_type not in {"COMMITMENT", "SETTLEMENT", "PAYMENT", "REVERSAL"}:
        raise ValidationError(
            gettext("Invalid entry type: {value0}.").format(value0=data.get("entry_type", ""))
        )
    try:
        amount = Decimal(data["amount"])
    except InvalidOperation as exc:
        raise ValidationError(gettext("Invalid amount: {value0}.").format(value0=data["amount"])) from exc
    if not amount.is_finite():
        raise ValidationError(gettext("Invalid amount: {value0}.").format(value0=data["amount"]))
    occurred_on = _date(data["occurred_on"], gettext("Invalid date: {value0}."))
    if data.get("fiscal_year", "") and not (
        data["fiscal_year"].isascii() and data["fiscal_year"].isdigit() and len(data["fiscal_year"]) <= 4
    ):
        raise ValidationError(gettext("Invalid fiscal year: {value0}.").format(value0=data["fiscal_year"]))
    entry = m.FinancialEntry(
        entry_type=entry_type,
        reference=data["reference"],
        occurred_on=occurred_on,
        amount=amount,
        process_reference=data.get("process_reference", ""),
        notes=data.get("notes", ""),
        description=data.get("description", ""),
        accrual_period=_date(
            data.get("accrual_month", ""), gettext("Invalid accrual month: {value0}."), month=True
        ),
    )
    if number := data.get("contract", ""):
        if not current_availability().enabled("contracts-register"):
            raise ValidationError(
                gettext("The contracts module is disabled; import expenses without a contract.")
            )
        # "number/year" as displayed; the number itself may contain slashes, or be the whole text.
        code, _, year = number.rpartition("/")
        contracts = contracts_for(user)
        contract = None
        if code and year.isascii() and year.isdigit() and len(year) <= 4:
            contract = contracts.filter(number=code, year=int(year)).first()
        if contract is None:
            contract = contracts.filter(number=number, year__isnull=True).first()
        if contract is None:
            raise ValidationError(gettext("Contract not found: {value0}.").format(value0=number))
        if not any(
            has_action_capability(user, role, "create", unit_id=str(contract.unit_id)) for role in WRITE_ROLES
        ):
            raise PermissionDenied(gettext("The contract is outside the scope of your unit."))
        entry.contract = contract
    elif tax_id := data.get("supplier_tax_id", ""):
        suppliers = list(suppliers_for(user).filter(tax_id=tax_id)[:2])
        if not suppliers:
            raise ValidationError(gettext("Supplier not found: {value0}.").format(value0=tax_id))
        if len(suppliers) > 1:
            raise ValidationError(
                gettext("Several suppliers share the tax ID {value0}; record this expense on screen.").format(
                    value0=tax_id
                )
            )
        entry.supplier = suppliers[0]
    if fiscal_year := int(data.get("fiscal_year") or 0):
        years = [fiscal_year]
    else:
        # Blank or 0 is chosen as in the entry forms. A code names what the row charges in one of the payee's
        # open earlier years or in the date's year: the first one where it is found decides the fiscal year.
        fields = {
            "entry_type": entry_type,
            "occurred_on": occurred_on,
            "amount": amount,
            "supplier": entry.supplier,
        }
        years = list(dict.fromkeys([blank_fiscal_year(fields, entry.contract), occurred_on.year]))
    fiscal_year = years[0]
    # A reversal charges what its original charged: no code of its row decides that.
    reversing = bool(data.get("reversal_of", ""))
    if (code := data.get("appropriation", "")) and not reversing:
        found = ledger_appropriations_for(user, "create").filter(code=code, fiscal_year__in=years)
        entry.appropriation = min(
            found, key=lambda appropriation: years.index(appropriation.fiscal_year), default=None
        )
        if entry.appropriation is None:
            raise ValidationError(gettext("Appropriation not found: {value0}.").format(value0=code))
        fiscal_year = entry.appropriation.fiscal_year
        years = [fiscal_year]
    if (action := data.get("budget_action", "")) and not reversing:
        # A foreign item, or one of a restricted action the user may not read, is "not found":
        # validating it would state its appropriation's credit.
        candidates = (
            items_within(in_force_items(), ledger_appropriations_for(user, "create"))
            .filter(action__code=action)
            .exclude(action_id__in=hidden_actions)
        )
        if category := data.get("budget_category", ""):
            candidates = candidates.filter(category=category)
        items = next(
            (found for year in years if (found := list(candidates.filter(fiscal_year=year)[:2]))), []
        )
        if len(items) > 1:
            raise ValidationError(
                (
                    gettext("Several budget items match {value0}; record this expense on screen.")
                    if category
                    else gettext(
                        "Several budget items match {value0}; fill in the budget category or record this expense on screen."
                    )
                ).format(value0=action)
            )
        if not items:
            raise ValidationError(gettext("Budget item not found: {value0}.").format(value0=action))
        fiscal_year = items[0].fiscal_year
        entry.budget_item = items[0]
    entry.fiscal_year = fiscal_year
    if original := data.get("reversal_of", ""):
        # Only entries the user may write to: another unit's reference answers "not found", nothing more.
        sources = entries_for(user, "create").filter(reference=original).exclude(entry_type="REVERSAL")
        sources = (
            sources.filter(contract=entry.contract)
            if entry.contract_id
            else sources.filter(contract__isnull=True, supplier=entry.supplier)
        )
        sources = list(sources[:2])
        if not sources:
            raise ValidationError(gettext("Original entry not found: {value0}.").format(value0=original))
        if len(sources) > 1:
            raise ValidationError(
                gettext("Several entries share the reference {value0}; reverse it on screen.").format(
                    value0=original
                )
            )
        entry.reversal_of = sources[0]
        entry.supplier, entry.appropriation = entry.reversal_of.supplier, entry.reversal_of.appropriation
    from governance.services.financial_access import require_entry_permission

    entry.budget_exception_reason = data.get("budget_exception_reason", "")
    require_entry_permission(user, entry, "create")
    return entry


def _ensure_appropriation_scope(user, entry) -> None:
    from governance.services.financial_access import require_entry_permission

    require_entry_permission(user, entry, "create")


def import_entries(user, content: bytes, *, commit: bool) -> list[dict]:
    """Rows with their saved entry or error; nothing is kept unless ``commit`` and every row passes.

    It holds the global locks while it runs in the request, so it is bounded: at most
    ``LEDGER_IMPORT_MAX_ROWS`` rows, within ``LEDGER_IMPORT_MAX_SECONDS``; past either, nothing is kept.
    """
    from psycopg import errors

    try:
        return _import_entries(user, content, commit=commit)
    except (ImportLimitExceeded, OperationalError) as exc:
        # Past the deadline, or a statement or lock wait cut short by its limits; other database errors propagate.
        if isinstance(exc, OperationalError) and not isinstance(
            exc.__cause__, (errors.QueryCanceled, errors.LockNotAvailable)
        ):
            raise
        raise ValidationError(gettext("The file is too large. Split it into smaller files.")) from exc


@bounded_import(seconds="LEDGER_IMPORT_MAX_SECONDS")
def _import_entries(user, content: bytes, *, commit: bool) -> list[dict]:
    from governance.services.planning_access import hidden_action_ids

    rows = parse(content)
    results = []
    # Read once per file: restricted actions the user may not read are "not found" on every row.
    hidden_actions = (
        hidden_action_ids(user) if any(data.get("budget_action") for _line, data in rows) else set()
    )
    with transaction.atomic():
        for line, data in rows:
            _check_import_time()
            try:
                with transaction.atomic():
                    entry = _build(user, data, hidden_actions)
                    entry.save()
                    _ensure_appropriation_scope(user, entry)
            except ImportLimitExceeded:
                raise  # the deadline stops the whole file; it is not this row's error
            except (ValidationError, PermissionDenied) as exc:
                messages = exc.messages if isinstance(exc, ValidationError) else [str(exc)]
                results.append({"line": line, "data": data, "entry": None, "error": "; ".join(messages)})
            else:
                results.append({"line": line, "data": data, "entry": entry, "error": ""})
        if not commit or any(result["error"] for result in results):
            transaction.set_rollback(True)
    return results
