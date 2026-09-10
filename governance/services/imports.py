from __future__ import annotations

import csv
import hashlib
import io
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import OrganizationUnit
from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractPhase,
    ContractStatus,
    ImportBatch,
    ImportRow,
    ImportRowStatus,
    ImportStatus,
    InstrumentType,
    Supplier,
    normalize_cnpj,
    validate_cnpj,
)

STATUS_MAP = {
    "ANDAMENTO NORMAL": ContractStatus.NORMAL,
    "EM RENOVAÇÃO": ContractStatus.RENEWING,
    "NOVA CONTRATAÇÃO": ContractStatus.NEW_PROCUREMENT,
    "NÃO IRÁ RENOVAR": ContractStatus.WILL_NOT_RENEW,
    "NÃO RENOVAR": ContractStatus.WILL_NOT_RENEW,
    "ENCERRADO": ContractStatus.CLOSED,
}
PHASE_MAP = {
    "PLANEJAMENTO": ContractPhase.PLANNING,
    "CONTRATAÇÃO": ContractPhase.PROCUREMENT,
    "EXECUÇÃO": ContractPhase.EXECUTION,
    "CONCLUÍDO": ContractPhase.CLOSED,
}
REQUIRED_HEADERS = {"Nº CONTRATO", "ANO", "EMPRESA", "CNPJ", "OBJETO"}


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
    for date_format in (None, "%d/%m/%Y"):
        try:
            parsed = (
                date.fromisoformat(value)
                if date_format is None
                else datetime.strptime(value, date_format).date()
            )
        except ValueError:
            continue
        return parsed.isoformat()
    raise ValidationError("Data inválida; use DD/MM/AAAA ou AAAA-MM-DD.")


def _decimal(value: Any) -> str | None:
    if value in (None, ""):
        return None
    value = str(value).strip().replace(" ", "")
    if "," in value:
        if "." in value and value.rfind(".") > value.rfind(","):
            value = value.replace(",", "")
        else:
            value = value.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(value).quantize(Decimal("0.01"))
        if not amount.is_finite() or amount < 0 or amount >= Decimal("10000000000000000"):
            raise ValueError
        return str(amount)
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError("Valor monetário inválido.") from exc


def _instrument(data: dict[str, Any], instrument_type: str, sequence: int, labels: tuple[str, str, str]):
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
    cnpj = normalize_cnpj(_text(raw.get("CNPJ")))
    fatal = False
    try:
        validate_cnpj(cnpj)
    except ValidationError:
        messages.append("CNPJ inválido")
        fatal = True
    number = _text(raw.get("Nº CONTRATO")) or "SEM"
    if number.upper() == "SEM":
        number = "SEM"
        messages.append("Número do contrato pendente")
    try:
        year = int(raw.get("ANO"))
    except (TypeError, ValueError):
        year = 0
        messages.append("Ano inválido")
        fatal = True
    company = _text(raw.get("EMPRESA"))
    if not company:
        messages.append("Empresa ausente")
        fatal = True
    unit = _text(raw.get("ÁREA DO GESTOR")).upper() or "SEM-AREA"
    if unit == "SEM-AREA":
        messages.append("Unidade pendente")
    object_text = _text(raw.get("OBJETO"))
    if not object_text:
        messages.append("Objeto ausente")
        fatal = True

    def instrument(*args):
        nonlocal fatal
        try:
            return _instrument(*args)
        except ValidationError as exc:
            messages.extend(exc.messages)
            fatal = True
            return None

    for label, choices in (("STATUS", STATUS_MAP), ("FASE DO CONTRATO", PHASE_MAP)):
        value = _text(raw.get(label)).upper()
        if value and value not in choices:
            messages.append(f"{label}: opção inválida ({value}).")
            fatal = True

    instruments = [
        instrument(raw, InstrumentType.ORIGINAL, 0, ("INICIAL", "FINAL", "VALOR ORIGINAL")),
    ]
    for sequence in range(1, 5):
        ordinal = f"{sequence}º"
        instruments.append(
            instrument(
                raw,
                InstrumentType.ADDENDUM,
                sequence,
                (f"INICIAL {ordinal}", f"FINAL {ordinal}", f"VALOR {ordinal}"),
            )
        )
    for sequence in range(1, 3):
        ordinal = f"{sequence}ºA"
        instruments.append(
            instrument(
                raw,
                InstrumentType.APOSTILLE,
                sequence,
                (f"INICIAL {ordinal}", f"FINAL {ordinal}", f"VALOR {ordinal}"),
            )
        )
    instruments = [item for item in instruments if item]
    for item in instruments:
        if item["start_date"] and item["end_date"] and item["end_date"] < item["start_date"]:
            messages.append(f"Cronologia inválida no instrumento {item['sequence']}")
            fatal = True

    normalized = {
        "number": number,
        "year": year,
        "status": STATUS_MAP.get(_text(raw.get("STATUS")).upper(), ContractStatus.NORMAL),
        "phase": PHASE_MAP.get(_text(raw.get("FASE DO CONTRATO")).upper(), ContractPhase.EXECUTION),
        "company": company,
        "cnpj": cnpj,
        "procurement_process": _text(raw.get("PROCESSO SEI CONTRATAÇÃO")),
        "payment_process": _text(raw.get("PROCESSO SEI PAGAMENTO")),
        "object": object_text,
        "unit": unit,
        "manager": _text(raw.get("GESTOR")),
        "manager_registration": _text(raw.get("MATRÍCULA GESTOR")),
        "inspector": _text(raw.get("FISCAL")),
        "inspector_registration": _text(raw.get("MATRÍCULA DO FISCAL")),
        "renewal_started": _text(raw.get("INICIADO")).upper() == "SIM",
        "instruments": instruments,
    }
    for model, field_name, key, label in (
        (Contract, "number", "number", "Nº CONTRATO"),
        (Contract, "year", "year", "ANO"),
        (Contract, "procurement_process", "procurement_process", "PROCESSO SEI CONTRATAÇÃO"),
        (Contract, "payment_process", "payment_process", "PROCESSO SEI PAGAMENTO"),
        (Supplier, "legal_name", "company", "EMPRESA"),
        (OrganizationUnit, "code", "unit", "ÁREA DO GESTOR"),
        (ContractAssignment, "name", "manager", "GESTOR"),
        (ContractAssignment, "registration", "manager_registration", "MATRÍCULA GESTOR"),
        (ContractAssignment, "name", "inspector", "FISCAL"),
        (ContractAssignment, "registration", "inspector_registration", "MATRÍCULA DO FISCAL"),
    ):
        if normalized[key] == "":
            continue
        try:
            model._meta.get_field(field_name).clean(normalized[key], None)
        except ValidationError as exc:
            messages.extend(f"{label}: {message}" for message in exc.messages)
            fatal = True
    if not normalized["manager"]:
        messages.append("Gestor pendente")
    if not normalized["inspector"]:
        messages.append("Fiscal pendente")
    if not instruments:
        messages.append("Vigência e valor pendentes")
    return normalized, messages, fatal


@transaction.atomic
def create_import_upload(content: bytes, filename: str, user) -> ImportBatch:
    digest = hashlib.sha256(content).hexdigest()
    if ImportBatch.objects.filter(source_hash=digest).exists():
        raise ValidationError("Este arquivo já foi enviado anteriormente.")
    return ImportBatch.objects.create(
        original_name=filename[:255],
        source_hash=digest,
        source_content=content,
        uploaded_by=user,
    )


def _csv_rows(content: bytes) -> tuple[list[str], list[tuple[int, list[str]]]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("O CSV deve usar codificação UTF-8.") from exc
    if "\x00" in text:
        raise ValidationError("O CSV contém bytes NUL inválidos para texto UTF-8.")
    if not text.strip():
        raise ValidationError("O arquivo não contém um cabeçalho CSV válido.")

    for delimiter in (";", ","):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            headers = [_text(value) for value in next(reader)]
        except (StopIteration, csv.Error):
            continue
        if not REQUIRED_HEADERS.issubset(headers):
            continue
        if len(headers) != len(set(headers)):
            raise ValidationError("O cabeçalho CSV contém colunas duplicadas.")
        rows: list[tuple[int, list[str]]] = []
        try:
            for row_number, values in enumerate(reader, start=2):
                if not any(_text(value) for value in values):
                    continue
                if len(values) != len(headers):
                    raise ValidationError(
                        f"A linha {row_number} possui {len(values)} campos; eram esperados {len(headers)}."
                    )
                rows.append((row_number, values))
        except csv.Error as exc:
            raise ValidationError(f"CSV estruturalmente inválido próximo à linha {reader.line_num}.") from exc
        return headers, rows

    raise ValidationError("O cabeçalho CSV não contém as colunas contratuais esperadas.")


def _populate_staging(batch: ImportBatch, content: bytes) -> ImportBatch:
    headers, rows = _csv_rows(content)
    batch.parameters = {}
    counts = {ImportRowStatus.VALID: 0, ImportRowStatus.WARNING: 0, ImportRowStatus.INVALID: 0}
    for row_number, values in rows:
        raw = dict(zip(headers, values, strict=False))
        normalized, messages, fatal = _normalize_row(raw)
        status = (
            ImportRowStatus.INVALID
            if fatal
            else (ImportRowStatus.WARNING if messages else ImportRowStatus.VALID)
        )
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


@transaction.atomic
def stage_import_batch(batch: ImportBatch) -> ImportBatch:
    batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == ImportStatus.VALIDATED:
        return batch
    if batch.status != ImportStatus.UPLOADED or not batch.source_content:
        raise ValidationError("O lote não possui conteúdo pendente para validação.")
    content = bytes(batch.source_content)
    batch.status = ImportStatus.PROCESSING
    batch.save(update_fields=["status", "updated_at"])
    try:
        return _populate_staging(batch, content)
    except ValidationError as exc:
        batch.status = ImportStatus.FAILED
        batch.error = "; ".join(exc.messages)
        batch.source_content = None
        batch.save(update_fields=["status", "error", "source_content", "updated_at"])
        return batch


@transaction.atomic
def stage_csv(content: bytes, filename: str, user) -> ImportBatch:
    """Synchronous helper used by tests and trusted command-line imports."""
    batch = create_import_upload(content, filename, user)
    return _populate_staging(batch, content)


@transaction.atomic
def confirm_import(batch: ImportBatch) -> ImportBatch:
    batch = ImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == ImportStatus.COMPLETED:
        return batch
    if batch.status != ImportStatus.VALIDATED:
        raise ValidationError("O lote não está pronto para confirmação.")
    if batch.rows.filter(status=ImportRowStatus.INVALID).exists():
        raise ValidationError("Corrija ou remova as linhas inválidas antes de confirmar.")
    batch.status = ImportStatus.PROCESSING
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_at", "updated_at"])
    imported = 0
    for row in batch.rows.select_for_update().order_by("row_number"):
        data = row.normalized_data
        unit, _ = OrganizationUnit.objects.get_or_create(code=data["unit"], defaults={"name": data["unit"]})
        supplier, _ = Supplier.objects.update_or_create(
            cnpj=data["cnpj"],
            defaults={"legal_name": data["company"]},
        )
        lookup = {"number": data["number"], "year": data["year"]}
        if data["number"].upper() == "SEM":
            lookup["supplier"] = supplier
        contract, _ = Contract.objects.update_or_create(
            **lookup,
            defaults={
                "object": data["object"],
                "supplier": supplier,
                "unit": unit,
                "status": data["status"],
                "phase": data["phase"],
                "procurement_process": data["procurement_process"],
                "payment_process": data["payment_process"],
                "renewal_started_at": timezone.localdate() if data["renewal_started"] else None,
            },
        )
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
                    "start_date": instrument["start_date"] or None,
                    "end_date": instrument["end_date"] or None,
                    "value": instrument["value"],
                },
            )
        contract.recalculate()
        row.contract = contract
        row.status = ImportRowStatus.IMPORTED
        row.save(update_fields=["contract", "status"])
        imported += 1
    batch.status = ImportStatus.COMPLETED
    batch.completed_at = timezone.now()
    batch.summary = {**batch.summary, "imported": imported}
    batch.save(update_fields=["status", "completed_at", "summary", "updated_at"])
    return batch
