from __future__ import annotations

import csv
import hashlib
import io
import time
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.localization import validate_money, validate_tax_identity
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import has_action_capability
from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    ImportBatch,
    ImportRow,
    ImportRowStatus,
    ImportStatus,
    InstrumentType,
    Supplier,
)
from governance.models.contracts import renewal_window_message, renewal_window_open, tax_id_key

_import_deadline = ContextVar("import_deadline", default=None)


class ImportLimitExceeded(ValidationError):
    pass


def _check_import_time():
    deadline = _import_deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise ImportLimitExceeded(gettext("Import processing deadline exceeded."))


# The statement and lock limits are set this much shorter than what remains and set again once this old, so no
# statement outlives the deadline while most statements of an import skip the extra round trip.
_LIMITS_REFRESH_SECONDS = 0.05


def _execute_with_import_deadline(execute, sql, params, many, context):
    db = context["connection"]
    head = sql.lstrip().upper()
    if head.startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
        if head.startswith("ROLLBACK TO SAVEPOINT"):
            db._import_limits = None  # the rollback also undoes limits set after its savepoint
        return execute(sql, params, many, context)
    _check_import_time()
    if db.vendor == "postgresql" and db.in_atomic_block:
        from psycopg.pq import TransactionStatus

        deadline, now = _import_deadline.get(), time.monotonic()
        limits = getattr(db, "_import_limits", None)
        if (
            limits is None
            or limits[0] != deadline
            or now - limits[1] >= _LIMITS_REFRESH_SECONDS
            # Outside a transaction this statement opens a new one, without the limits.
            or db.connection.info.transaction_status == TransactionStatus.IDLE
        ):
            remaining_ms = max(1, int((deadline - now - _LIMITS_REFRESH_SECONDS) * 1000))
            execute(
                "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
                [str(remaining_ms), str(min(2000, remaining_ms))],
                False,
                context,
            )
            db._import_limits = (deadline, now)
    return execute(sql, params, many, context)


def bounded_import(fn=None, *, seconds="IMPORT_MAX_SECONDS"):
    """Run an import within the time limit the ``seconds`` setting names; see run() for what it covers."""
    if fn is None:
        return lambda fn: bounded_import(fn, seconds=seconds)

    @wraps(fn)
    def run(batch, *args, **kwargs):
        try:
            # The deadline bounds the import's own work. The commit and the on-commit hooks (task sync and its
            # retry) run once the deadline and its limits are lifted, so a kept import is never reported refused.
            with transaction.atomic():
                token = _import_deadline.set(time.monotonic() + getattr(settings, seconds))
                try:
                    with connection.execute_wrapper(_execute_with_import_deadline):
                        result = fn(batch, *args, **kwargs)
                finally:
                    _import_deadline.reset(token)
                if connection.vendor == "postgresql":
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT set_config(name, reset_val, true) FROM pg_settings "
                            "WHERE name IN ('statement_timeout', 'lock_timeout')"
                        )
                    connection._import_limits = None
                return result
        except (ImportLimitExceeded, DatabaseError):
            # The wrapped atomic block has already rolled back all business writes.
            if isinstance(batch, ImportBatch):
                with transaction.atomic():
                    if connection.vendor == "postgresql":
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT set_config('statement_timeout', '2000', true)")
                            cursor.execute("SELECT set_config('lock_timeout', '2000', true)")
                    current = ImportBatch.objects.get(pk=batch.pk)
                    if current.status != ImportStatus.COMPLETED:
                        current.status = ImportStatus.FAILED
                        current.error = gettext("Import exceeded its processing or database limits.")
                        current.source_content = None
                        current.save(update_fields=["status", "error", "source_content", "updated_at"])
            raise

    return run


# Legacy status codes mixed lifecycle and renewal decision; they now import as an
# active contract carrying that decision.
LEGACY_STATUS_DECISIONS = {
    "RENEWING": ContractRenewalDecision.RENEW,
    "NEW_PROCUREMENT": ContractRenewalDecision.NEW_PROCUREMENT,
    "WILL_NOT_RENEW": ContractRenewalDecision.WILL_NOT_RENEW,
}
STATUS_MAP = {code: code for code in ContractStatus.values} | dict.fromkeys(
    LEGACY_STATUS_DECISIONS, ContractStatus.NORMAL
)
DECISION_MAP = {code: code for code in ContractRenewalDecision.values}
# A contract reaches the closed phase only through its close action.
PHASE_MAP = {code: code for code in ContractPhase.values if code != ContractPhase.CLOSED}
REQUIRED_HEADERS = {"number", "supplier_name", "object"}
# Spreadsheet placeholders meaning "no contract number yet"; "SEM" and "SEM NÚMERO" are
# Portuguese legacy input kept so old spreadsheets still import.
UNNUMBERED_ALIASES = {"SEM", "S/N", "SEM NÚMERO", "N/A", "TBD"}
UNASSIGNED_UNIT = "UNASSIGNED"

# Column order for the CSV template and upload guidance table; keep in sync
# with _normalize_row's raw.get(...) calls above.
TEMPLATE_HEADERS = (
    "number",
    "year",
    "supplier_name",
    "tax_id",
    "tax_country",
    "object",
    "unit",
    "manager",
    "manager_registration",
    "technical_reviewer",
    "technical_reviewer_registration",
    "status",
    "renewal_decision",
    "phase",
    "procurement_process",
    "payment_process",
    "renewal_started",
    "start_date",
    "end_date",
    "value",
)

TEMPLATE_EXAMPLE_ROW = {
    "number": "123",
    "year": "2026",
    "supplier_name": "Example Supplier Ltd",
    "tax_id": "",
    "tax_country": "",
    "object": "Technical support services",
    "unit": "TIC",
    "manager": "Manager Name",
    "manager_registration": "1001",
    "technical_reviewer": "Technical Reviewer Name",
    "technical_reviewer_registration": "2001",
    "status": ContractStatus.NORMAL,
    "renewal_decision": ContractRenewalDecision.UNDECIDED,
    "phase": ContractPhase.EXECUTION,
    "procurement_process": "PROC-0001",
    "payment_process": "PAY-0001",
    "renewal_started": "FALSE",
    "start_date": "2026-01-01",
    "end_date": "2026-12-31",
    "value": "100000.00",
}


def import_column_guidance() -> list[dict[str, Any]]:
    """Column metadata for the upload guidance table.

    Required flags and the status/phase codes are derived from
    REQUIRED_HEADERS/STATUS_MAP/PHASE_MAP so this cannot drift from what the
    importer actually accepts.
    """
    hints = {
        "tax_country": gettext(
            "2-letter code of the country that issued the tax identifier; required with it."
        ),
        "unit": gettext(
            "Unit code; left blank, a new contract goes to the unassigned pool and an existing one keeps its unit."
        ),
        "status": ", ".join(sorted(ContractStatus.values)),
        "renewal_decision": ", ".join(sorted(DECISION_MAP)),
        "phase": ", ".join(sorted(PHASE_MAP)),
        "renewal_started": gettext("TRUE or FALSE."),
        "start_date": gettext("Original instrument start date (YYYY-MM-DD)."),
        "end_date": gettext("Original instrument end date (YYYY-MM-DD)."),
        "value": gettext("Original instrument value."),
    }
    return [
        {"name": name, "required": name in REQUIRED_HEADERS, "hint": hints.get(name, "")}
        for name in TEMPLATE_HEADERS
    ]


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        return str(Decimal(str(value)))
    return value


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not value:
        return None
    value = str(value).strip()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValidationError(gettext("Invalid date; use YYYY-MM-DD.")) from exc


def _decimal(value: Any) -> str | None:
    if value in (None, ""):
        return None
    value = str(value).strip()
    try:
        amount = Decimal(value)
        if not amount.is_finite() or amount < 0 or amount >= Decimal("10000000000000000"):
            raise ValueError
        validate_money(amount)
        return str(amount)
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(
            gettext("Invalid monetary amount; use a decimal point without grouping separators.")
        ) from exc


def _instrument(
    data: dict[str, Any], instrument_type: str, sequence: int, labels: tuple[str, str | None, str]
):
    values = []
    errors = []
    for label, convert in zip(labels, (_date, _date, _decimal), strict=True):
        try:
            values.append(convert(data.get(label)))
        except ValidationError as exc:
            errors.extend(f"{label}: {message}" for message in exc.messages)
    if errors:
        raise ValidationError(errors)
    start, end, value = values
    if not any([start, end, value]):
        return None
    return {
        "instrument_type": instrument_type,
        "sequence": sequence,
        "start_date": start,
        "end_date": end,
        "value": value,
    }


def _normalize_row(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str], bool]:
    messages: list[str] = []
    tax_id = _text(raw.get("tax_id"))
    tax_country = _text(raw.get("tax_country")).upper()
    fatal = False
    try:
        validate_tax_identity(tax_id, tax_country)
        Supplier._meta.get_field("tax_id").clean(tax_id, None)
    except ValidationError as exc:
        messages.extend(exc.messages)
        fatal = True
    number = _text(raw.get("number"))
    if number.upper() in UNNUMBERED_ALIASES:
        number = ""
    if not number:
        messages.append(gettext("Contract number pending"))
    year = None
    if _text(raw.get("year")):
        try:
            year = int(raw.get("year"))
        except (TypeError, ValueError):
            messages.append(gettext("Invalid year"))
            fatal = True
    company = _text(raw.get("supplier_name"))
    if not company:
        messages.append(gettext("Absent company"))
        fatal = True
    unit = _text(raw.get("unit")).upper() or None
    if unit == "SEM-AREA":  # Portuguese legacy spreadsheet token for "no unit"
        unit = UNASSIGNED_UNIT
    object_text = _text(raw.get("object"))
    if not object_text:
        messages.append(gettext("Absent object"))
        fatal = True

    def instrument(*args):
        nonlocal fatal
        try:
            return _instrument(*args)
        except ValidationError as exc:
            messages.extend(exc.messages)
            fatal = True
            return None

    for label, choices in (("status", STATUS_MAP), ("renewal_decision", DECISION_MAP), ("phase", PHASE_MAP)):
        value = _text(raw.get(label)).upper()
        if value and value not in choices:
            messages.append(
                gettext("{value0}: invalid option ({value1}).").format(value0=f"{label}", value1=f"{value}")
            )
            fatal = True

    instruments = [
        instrument(raw, InstrumentType.ORIGINAL, 0, ("start_date", "end_date", "value")),
    ]
    for sequence in range(1, 5):
        ordinal = f"addendum_{sequence}"
        instruments.append(
            instrument(
                raw,
                InstrumentType.ADDENDUM,
                sequence,
                (f"{ordinal}_start_date", f"{ordinal}_end_date", f"{ordinal}_value"),
            )
        )
    for sequence in range(1, 3):
        ordinal = f"amendment_{sequence}"
        instruments.append(
            instrument(
                raw,
                InstrumentType.APOSTILLE,
                sequence,
                # An administrative change (e.g. price adjustment) takes effect from a date and has no end.
                (f"{ordinal}_start_date", None, f"{ordinal}_value"),
            )
        )
    instruments = [item for item in instruments if item]
    for item in instruments:
        if item["start_date"] and item["end_date"] and item["end_date"] < item["start_date"]:
            messages.append(
                gettext("Invalid chronology in instrument {value0}").format(value0=f"{item['sequence']}")
            )
            fatal = True

    raw_status = _text(raw.get("status")).upper()
    normalized = {
        "number": number,
        "year": year,
        # Blank cells (None) keep what an existing contract records.
        "status": STATUS_MAP.get(raw_status),
        "renewal_decision": DECISION_MAP.get(
            _text(raw.get("renewal_decision")).upper(), LEGACY_STATUS_DECISIONS.get(raw_status)
        ),
        "phase": PHASE_MAP.get(_text(raw.get("phase")).upper()),
        "company": company,
        "tax_id": tax_id,
        "tax_country": tax_country,
        "procurement_process": _text(raw.get("procurement_process")) or None,
        "payment_process": _text(raw.get("payment_process")) or None,
        "object": object_text,
        "unit": unit,
        "manager": _text(raw.get("manager")),
        "manager_registration": _text(raw.get("manager_registration")),
        "inspector": _text(raw.get("technical_reviewer")),
        "inspector_registration": _text(raw.get("technical_reviewer_registration")),
        "renewal_started": {"TRUE": True, "FALSE": False}.get(_text(raw.get("renewal_started")).upper()),
        "instruments": instruments,
    }
    for model, field_name, key, label in (
        (Contract, "number", "number", "number"),
        (Contract, "year", "year", "year"),
        (Contract, "procurement_process", "procurement_process", "procurement_process"),
        (Contract, "payment_process", "payment_process", "payment_process"),
        (Supplier, "legal_name", "company", "supplier_name"),
        (OrganizationUnit, "code", "unit", "unit"),
        (ContractAssignment, "name", "manager", "manager"),
        (ContractAssignment, "registration", "manager_registration", "manager_registration"),
        (ContractAssignment, "name", "inspector", "technical_reviewer"),
        (ContractAssignment, "registration", "inspector_registration", "technical_reviewer_registration"),
    ):
        if normalized[key] in ("", None):
            continue
        try:
            model._meta.get_field(field_name).clean(normalized[key], None)
        except ValidationError as exc:
            messages.extend(f"{label}: {message}" for message in exc.messages)
            fatal = True
    if not normalized["manager"]:
        messages.append(gettext("Pending manager"))
    if not instruments:
        messages.append(gettext("Duration and outstanding value"))
    return normalized, messages, fatal


@bounded_import
@transaction.atomic
def create_import_upload(content: bytes, filename: str, user) -> ImportBatch:
    _csv_rows(content)
    digest = hashlib.sha256(content).hexdigest()
    if ImportBatch.objects.filter(source_hash=digest).exclude(status=ImportStatus.FAILED).exists():
        raise ValidationError(gettext("This file has already been sent before."))
    return ImportBatch.objects.create(
        original_name=filename[:255],
        source_hash=digest,
        source_content=content,
        uploaded_by=user,
    )


def _csv_rows(content: bytes) -> tuple[list[str], list[tuple[int, list[str]]]]:
    # The same limit as the upload form and the API.
    if len(content) > 20 * 1024 * 1024:
        raise ImportLimitExceeded(gettext("The file must not exceed 20 MiB."))
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(gettext("CSV should use UTF-8 encoding.")) from exc
    if "\x00" in text:
        raise ValidationError(gettext("CSV contains invalid bytes NUL for UTF-8 text."))
    if not text.strip():
        raise ValidationError(gettext("The file does not contain a valid CSV header."))

    for delimiter in (";", ","):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            headers = [_text(value) for value in next(reader)]
        except (StopIteration, csv.Error):
            continue
        if not REQUIRED_HEADERS.issubset(headers):
            continue
        if len(headers) != len(set(headers)):
            raise ValidationError(gettext("The CSV header contains duplicate columns."))
        rows: list[tuple[int, list[str]]] = []
        try:
            for row_number, values in enumerate(reader, start=2):
                _check_import_time()
                if not any(_text(value) for value in values):
                    continue
                if len(values) != len(headers):
                    raise ValidationError(
                        gettext("Line {value0} has {value1} fields; {value2} were expected.").format(
                            value0=f"{row_number}", value1=f"{len(values)}", value2=f"{len(headers)}"
                        )
                    )
                if len(rows) >= settings.MAX_IMPORT_ROWS:
                    raise ImportLimitExceeded(gettext("CSV exceeds the maximum number of data rows."))
                rows.append((row_number, values))
        except csv.Error as exc:
            raise ValidationError(
                gettext("Structurally invalid CSV near line {value0}.").format(value0=f"{reader.line_num}")
            ) from exc
        return headers, rows

    raise ValidationError(gettext("The CSV header does not contain the expected contractual columns."))


def _row_match(data: dict[str, Any]) -> tuple[Supplier | None, list[Contract]]:
    """The stored supplier and contracts a row matches, read once per row for every check and for the write.

    The tax identifier matches however it is spelled; unnumbered rows find their contract by supplier."""
    lookup = {"tax_id": data["tax_id"], "tax_country": data["tax_country"]}
    if not data["tax_id"]:
        lookup["legal_name"] = data["company"]
    # The indexed exact spelling first; the regex scan only when it misses.
    supplier = Supplier.objects.filter(**lookup).first()
    if supplier is None and data["tax_id"]:
        supplier = Supplier.objects.same_tax_id(data["tax_id"], data["tax_country"]).first()
    lookup = {"number": data["number"], "year": data["year"]}
    if not data["number"]:
        if supplier is None:
            return None, []
        lookup["supplier"] = supplier
    contracts = (
        Contract.objects.filter(**lookup).select_related("supplier", "unit").prefetch_related("instruments")
    )
    return supplier, list(contracts[:2])


def _blocked_supplier_issue(supplier: Supplier | None, contract: Contract | None) -> str:
    """A row may not give a new contract to a blocked supplier, nor move one to it."""
    if not supplier or not supplier.is_blocked() or (contract and contract.supplier_id == supplier.pk):
        return ""
    try:
        supplier.ensure_can_contract()
    except ValidationError as exc:
        return " ".join(exc.messages)
    return ""


def _lifecycle_issue(data: dict[str, Any], contract: Contract | None) -> str:
    """Closing or reopening a contract goes through its action, which records the final report or reason;
    a closed contract is read-only, as on its page."""
    from governance.services.contracts import ensure_contract_open

    if not contract:
        return ""
    if data.get("status") and (data["status"] == ContractStatus.CLOSED) != contract.is_closed:
        return gettext("Close or reopen contract {value0} on its page, not by import.").format(
            value0=contract.display_number
        )
    try:
        ensure_contract_open(contract)
    except ValidationError as exc:
        return " ".join(exc.messages)
    return ""


def _renewal_window_issue(data: dict[str, Any], contract: Contract | None) -> str:
    """Renewal cells that change the contract wait for the renewal window and, once the term has ended,
    can no longer renew, like Contract.clean; cells repeating what the contract already records are not
    re-validated. An imported decision needs no approved evaluation: it was taken elsewhere."""
    # The term ends like Contract.recalculate picks it, over the stored instruments the row updates.
    ends = (
        {(item.instrument_type, item.sequence): item.end_date for item in contract.instruments.all()}
        if contract
        else {}
    )
    ends |= {
        (item["instrument_type"], item["sequence"]): date.fromisoformat(item["end_date"])
        for item in data["instruments"]
        if item["end_date"]
    }
    end_date = max(
        ((key, end) for key, end in ends.items() if end),
        key=lambda pair: (pair[0][0] == InstrumentType.ADDENDUM, pair[0][1]),
        default=(None, None),
    )[1]
    window = renewal_window_open(end_date)
    ended = end_date is not None and end_date < timezone.localdate()
    if window and not ended:
        return ""
    # An extended term resets the stored decision before the row's cells apply.
    kept = contract and not (contract.current_end_date and end_date > contract.current_end_date)
    decision = contract.renewal_decision if kept else ContractRenewalDecision.UNDECIDED
    started = contract.renewal_started_at if kept else None
    expired = gettext("The term has ended; an expired contract cannot be renewed.")
    issues = []
    if data["renewal_decision"] not in (None, ContractRenewalDecision.UNDECIDED, decision) and (
        not window or data["renewal_decision"] == ContractRenewalDecision.RENEW
    ):
        issues.append(renewal_window_message() if not window else expired)
    if data["renewal_started"] and not started:
        issues.append(renewal_window_message(start=True) if not window else expired)
    return " ".join(dict.fromkeys(issues))


INSTRUMENT_COLUMN_PREFIXES = {
    InstrumentType.ORIGINAL: "",
    InstrumentType.ADDENDUM: "addendum_{}_",
    InstrumentType.APOSTILLE: "amendment_{}_",
}


def _chronology_issue(data: dict[str, Any], contract: Contract | None) -> str:
    """Blank cells keep the stored instrument dates, so the merged instrument must still end after it starts;
    at confirmation this reads the instrument as stored then."""
    if not contract:
        return ""
    stored = {(item.instrument_type, item.sequence): item for item in contract.instruments.all()}
    for item in data["instruments"]:
        instrument = stored.get((item["instrument_type"], item["sequence"]))
        start = item["start_date"] or _json_value(getattr(instrument, "start_date", None))
        end = item["end_date"] or _json_value(getattr(instrument, "end_date", None))
        if start and end and end < start:
            return gettext("Invalid chronology in instrument {value0}").format(value0=f"{item['sequence']}")
    return ""


def _unit_move_issue(data: dict[str, Any], contract: Contract | None) -> str:
    """A filled unit cell cannot move a contract away from the records that depend on its unit."""
    if not contract or not data["unit"] or data["unit"] == contract.unit.code:
        return ""
    unit = OrganizationUnit.objects.filter(code=data["unit"]).first()
    return contract.unit_move_issue(unit.pk if unit else None)


def _unit_issue(data: dict[str, Any], can_create_units: bool) -> str:
    """An unknown unit code is created only for an uploader who maintains the unit structure."""
    if not data["unit"] or can_create_units or OrganizationUnit.objects.filter(code=data["unit"]).exists():
        return ""
    return gettext("Unit {value0} does not exist; ask a unit administrator to create it first.").format(
        value0=data["unit"]
    )


def _can_create_units(user) -> bool:
    return has_action_capability(user, CapabilityCode.SETTINGS_UNITS_MANAGE, "create", unit_id="")


def _supplier_history_issue(supplier: Supplier | None, contract: Contract | None) -> str:
    """Changing the supplier of a contract with history is refused at staging and confirmation."""
    if (
        contract
        and (supplier is None or contract.supplier_id != supplier.pk)
        and contract.has_supplier_history()
    ):
        return gettext(
            "The supplier cannot change once the contract has financial entries, "
            "evaluations, execution monitoring or an awarded lot."
        )
    return ""


def _row_issue(
    data: dict[str, Any], supplier: Supplier | None, contracts: list[Contract], can_create_units: bool
) -> str:
    """Why a row cannot be applied; staging and confirmation run the same checks."""
    if len(contracts) > 1:
        return gettext(
            "Several contracts without a number match this supplier and year; "
            "number them on their pages before importing this row."
        )
    contract = contracts[0] if contracts else None
    return (
        _blocked_supplier_issue(supplier, contract)
        or _supplier_history_issue(supplier, contract)
        or _lifecycle_issue(data, contract)
        or _renewal_window_issue(data, contract)
        or _chronology_issue(data, contract)
        or _unit_issue(data, can_create_units)
        or _unit_move_issue(data, contract)
    )


def _duplicate_issue(data: dict[str, Any], row_number: int, seen: dict[tuple, int]) -> str:
    """Two rows of one file matching one contract would silently merge into it."""
    if data["number"]:
        key = (data["number"], data["year"])
    else:
        key = ("", data["year"], data["tax_country"], tax_id_key(data["tax_id"]) or data["company"])
    first = seen.setdefault(key, row_number)
    if first == row_number:
        return ""
    return gettext(
        "Line {value0} of this file already matches the same contract; keep one row per contract."
    ).format(value0=first)


def _stored_changes(data: dict[str, Any], contract: Contract) -> str:
    """What the row's filled cells change on an existing contract (blank cells keep the stored value)."""
    supplier = contract.supplier
    started = {True: "TRUE", False: "FALSE", None: None}
    pairs = [
        ("object", contract.object, data["object"]),
        ("supplier_name", supplier.legal_name, data["company"]),
        (
            "tax_id",
            supplier.tax_id,
            supplier.tax_id if tax_id_key(supplier.tax_id) == tax_id_key(data["tax_id"]) else data["tax_id"],
        ),
        ("tax_country", supplier.tax_country, data["tax_country"]),
        ("unit", contract.unit.code, data["unit"]),
        ("status", contract.status, data["status"]),
        ("phase", contract.phase, data["phase"]),
        ("procurement_process", contract.procurement_process, data["procurement_process"]),
        ("payment_process", contract.payment_process, data["payment_process"]),
        ("renewal_decision", contract.renewal_decision, data["renewal_decision"]),
        ("renewal_started", started[bool(contract.renewal_started_at)], started[data["renewal_started"]]),
    ]
    stored = {(item.instrument_type, item.sequence): item for item in contract.instruments.all()}
    for item in data["instruments"]:
        instrument = stored.get((item["instrument_type"], item["sequence"]))
        prefix = INSTRUMENT_COLUMN_PREFIXES[item["instrument_type"]].format(item["sequence"])
        for field in ("start_date", "end_date", "value"):
            old = _json_value(getattr(instrument, field, None))
            new = item[field]
            if field == "value" and old is not None and new is not None and Decimal(old) == Decimal(new):
                new = old
            pairs.append((prefix + field, old, new))
    changes = "; ".join(
        f"{label}: {old or '—'} → {new or '—'}" for label, old, new in pairs if new is not None and new != old
    )
    return gettext("Changes the existing contract: {value0}").format(value0=changes) if changes else ""


def _populate_staging(batch: ImportBatch, content: bytes) -> ImportBatch:
    headers, rows = _csv_rows(content)
    counts = {ImportRowStatus.VALID: 0, ImportRowStatus.WARNING: 0, ImportRowStatus.INVALID: 0}
    can_create_units = _can_create_units(batch.uploaded_by)
    seen: dict[tuple, int] = {}
    for row_number, values in rows:
        _check_import_time()
        raw = dict(zip(headers, values, strict=False))
        normalized, messages, fatal = _normalize_row(raw)
        supplier, contracts = (None, []) if fatal else _row_match(normalized)
        contract = contracts[0] if len(contracts) == 1 else None
        if (normalized["unit"] or (contract.unit.code if contract else UNASSIGNED_UNIT)) == UNASSIGNED_UNIT:
            messages.append(gettext("Pending unit"))
        if supplier and supplier.tax_id != normalized["tax_id"]:
            messages.append(
                gettext("Matches supplier {value0}, whose tax identifier is recorded as {value1}.").format(
                    value0=supplier.legal_name, value1=supplier.tax_id
                )
            )
        changes = _stored_changes(normalized, contract) if contract else ""
        if not fatal and (
            blocked := _duplicate_issue(normalized, row_number, seen)
            or _row_issue(normalized, supplier, contracts, can_create_units)
        ):
            messages.append(blocked)
            fatal = True
        status = (
            ImportRowStatus.INVALID
            if fatal
            else (ImportRowStatus.WARNING if messages else ImportRowStatus.VALID)
        )
        if changes and not fatal:
            # A preview of the update, not a reservation: it leaves the row status alone.
            messages.append(changes)
        counts[status] += 1
        ImportRow.objects.create(
            batch=batch,
            row_number=row_number,
            raw_data={key: _json_value(value) for key, value in raw.items()},
            normalized_data=normalized,
            status=status,
            messages=messages,
        )
    batch.status = ImportStatus.VALIDATED
    batch.summary = {"rows": sum(counts.values()), **{str(key): value for key, value in counts.items()}}
    batch.source_content = None
    batch.error = ""
    batch.save(update_fields=["status", "summary", "parameters", "source_content", "error", "updated_at"])
    return batch


@bounded_import
@transaction.atomic
def stage_import_batch(batch: ImportBatch) -> ImportBatch:
    _check_import_time()
    batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == ImportStatus.VALIDATED:
        return batch
    if batch.status != ImportStatus.UPLOADED or not batch.source_content:
        raise ValidationError(gettext("The batch does not have pending content for validation."))
    content = bytes(batch.source_content)
    batch.status = ImportStatus.PROCESSING
    batch.save(update_fields=["status", "updated_at"])
    try:
        return _populate_staging(batch, content)
    except ImportLimitExceeded:
        raise
    except ValidationError as exc:
        batch.status = ImportStatus.FAILED
        batch.error = "; ".join(exc.messages)
        batch.source_content = None
        batch.save(update_fields=["status", "error", "source_content", "updated_at"])
        return batch


@bounded_import
@transaction.atomic
def stage_csv(content: bytes, filename: str, user) -> ImportBatch:
    """Synchronous helper used by tests and trusted command-line imports."""
    batch = create_import_upload(content, filename, user)
    return _populate_staging(batch, content)


def _apply_row_renewal(contract: Contract, data: dict[str, Any]) -> None:
    """The row's renewal cells describe the term its instruments end on, so they apply after them:
    each saved instrument that extends the term opens a new cycle and resets the decision."""
    contract.refresh_from_db(fields=["renewal_decision", "renewal_evaluation", "renewal_started_at"])
    fields = []
    if data["renewal_decision"] and data["renewal_decision"] != contract.renewal_decision:
        contract.renewal_decision = data["renewal_decision"]
        contract.renewal_evaluation = None
        fields += ["renewal_decision", "renewal_evaluation"]
    if data["renewal_started"] is False and contract.renewal_started_at:
        contract.renewal_started_at = None
        fields.append("renewal_started_at")
    elif data["renewal_started"] and not contract.renewal_started_at:
        contract.renewal_started_at = timezone.localdate()
        fields.append("renewal_started_at")
    if fields:
        contract.save(update_fields=[*fields, "updated_at"])


def queue_import(batch: ImportBatch, actor, request_id: str = ""):
    """Queue the confirmation of a validated batch. The batch is still validated, so a job that died is put
    back in line, as Jobs > Retry would."""
    from core.models import BackgroundJob, JobStatus

    with transaction.atomic():
        job, _ = BackgroundJob.enqueue(
            "contract.import_batch",
            {"batch_id": str(batch.pk)},
            unique_key=f"contract-import:{batch.pk}",
            priority=30,
        )
        job = BackgroundJob.objects.select_for_update().get(pk=job.pk)
        if job.status == JobStatus.DEAD:
            job.requeue(actor=actor, reason="Import confirmed again", request_id=request_id)
    return job


@bounded_import
@transaction.atomic
def confirm_import(batch: ImportBatch) -> ImportBatch:
    from work.project_services import lock_graph

    _check_import_time()
    lock_graph()
    batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == ImportStatus.COMPLETED:
        return batch
    if batch.status != ImportStatus.VALIDATED:
        raise ValidationError(gettext("The batch is not ready for confirmation."))
    if batch.rows.count() > settings.MAX_IMPORT_ROWS:
        raise ImportLimitExceeded(gettext("CSV exceeds the maximum number of data rows."))
    if batch.rows.filter(status=ImportRowStatus.INVALID).exists():
        raise ValidationError(gettext("Correct or remove invalid lines before confirming."))
    batch.status = ImportStatus.PROCESSING
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_at", "updated_at"])
    can_create_units = _can_create_units(batch.uploaded_by)
    line = None
    try:
        # A refused row rolls the whole batch back and fails it with the line, rather than retrying the job.
        with transaction.atomic():
            imported = 0
            for row in batch.rows.select_for_update().order_by("row_number").iterator(chunk_size=100):
                line = row.row_number
                _check_import_time()
                # Normalized again from the file's cells, so a batch staged under earlier rules applies today's.
                data, messages, fatal = _normalize_row(row.raw_data)
                if fatal:
                    raise ValidationError(messages)
                supplier, contracts = _row_match(data)
                if supplier is not None:
                    supplier = Supplier.objects.select_for_update().get(pk=supplier.pk)
                if contracts:
                    contracts = list(
                        Contract.objects.select_for_update(of=("self",))
                        .select_related("unit", "supplier")
                        .prefetch_related("instruments")
                        .filter(pk__in=[item.pk for item in contracts])
                        .order_by("pk")
                    )
                if blocked := _row_issue(data, supplier, contracts, can_create_units):
                    # Blocked after validation: refuse the whole confirmation rather than skip silently.
                    raise ValidationError(blocked)
                # Supplier.save runs clean, so an unchanged supplier (a legacy block without a basis) is not saved.
                if supplier is None:
                    supplier = Supplier.objects.create(
                        legal_name=data["company"], tax_id=data["tax_id"], tax_country=data["tax_country"]
                    )
                elif supplier.legal_name != data["company"]:
                    supplier.legal_name = data["company"]
                    supplier.save(update_fields=["legal_name", "updated_at"])
                existing = contracts[0] if contracts else None
                # Blank cells keep what an existing contract records; a new one takes the model defaults.
                defaults = {"object": data["object"], "supplier": supplier} | {
                    key: data[key]
                    for key in ("status", "phase", "procurement_process", "payment_process")
                    if data[key] is not None
                }
                if unit_code := data["unit"] or (None if existing else UNASSIGNED_UNIT):
                    defaults["unit"], _ = OrganizationUnit.objects.get_or_create(
                        code=unit_code, defaults={"name": unit_code}
                    )
                if existing:
                    contract, _ = Contract.objects.update_or_create(pk=existing.pk, defaults=defaults)
                else:
                    contract = Contract.objects.create(number=data["number"], year=data["year"], **defaults)
                if data["manager"]:
                    ContractAssignment.objects.update_or_create(
                        contract=contract,
                        role=ContractAssignmentRole.MANAGER,
                        name=data["manager"],
                        defaults={"registration": data["manager_registration"]},
                    )
                if data["inspector"]:
                    ContractAssignment.objects.update_or_create(
                        contract=contract,
                        role=ContractAssignmentRole.INSPECTOR,
                        name=data["inspector"],
                        defaults={"registration": data["inspector_registration"]},
                    )
                for instrument in data["instruments"]:
                    ContractInstrument.objects.update_or_create(
                        contract=contract,
                        instrument_type=instrument["instrument_type"],
                        sequence=instrument["sequence"],
                        defaults={
                            field: instrument[field]
                            for field in ("start_date", "end_date", "value")
                            if instrument[field] is not None
                        },
                    )
                contract.recalculate()
                _apply_row_renewal(contract, data)
                row.contract = contract
                row.normalized_data = data
                row.status = ImportRowStatus.IMPORTED
                row.save(update_fields=["contract", "normalized_data", "status"])
                imported += 1
    except ImportLimitExceeded:
        raise
    except ValidationError as exc:
        # Every refusal of a row, from the checks or any save, names its line.
        batch.status = ImportStatus.FAILED
        batch.error = gettext("Line {value0}: {value1}").format(value0=line, value1=" ".join(exc.messages))
        batch.save(update_fields=["status", "error", "updated_at"])
        return batch
    _check_import_time()
    batch.status = ImportStatus.COMPLETED
    batch.completed_at = timezone.now()
    batch.summary = {**batch.summary, "imported": imported}
    batch.save(update_fields=["status", "completed_at", "summary", "updated_at"])
    return batch
