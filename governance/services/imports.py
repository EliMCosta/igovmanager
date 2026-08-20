from __future__ import annotations

import hashlib
import io
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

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
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None


def _decimal(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        return str(Decimal(str(value)).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return None


def _instrument(data: dict[str, Any], instrument_type: str, sequence: int, labels: tuple[str, str, str]):
    start = _date(data.get(labels[0]))
    end = _date(data.get(labels[1]))
    value = _decimal(data.get(labels[2]))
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
    unit = _text(raw.get("ÁREA DO GESTOR")) or "SEM-AREA"
    if unit == "SEM-AREA":
        messages.append("Unidade pendente")
    object_text = _text(raw.get("OBJETO"))
    if not object_text:
        messages.append("Objeto ausente")
        fatal = True

    instruments = [
        _instrument(raw, InstrumentType.ORIGINAL, 0, ("INICIAL", "FINAL", "VALOR ORIGINAL")),
    ]
    for sequence in range(1, 5):
        ordinal = f"{sequence}º"
        instruments.append(
            _instrument(
                raw,
                InstrumentType.ADDENDUM,
                sequence,
                (f"INICIAL {ordinal}", f"FINAL {ordinal}", f"VALOR {ordinal}"),
            )
        )
    for sequence in range(1, 3):
        ordinal = f"{sequence}ºA"
        instruments.append(
            _instrument(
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


def _populate_staging(batch: ImportBatch, content: bytes) -> ImportBatch:
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValidationError("O arquivo não é uma planilha XLSX válida.") from exc
    if "DADOS" not in workbook.sheetnames:
        raise ValidationError("A planilha deve conter a aba DADOS.")
    worksheet = workbook["DADOS"]
    headers = [_text(cell.value) for cell in worksheet[4]]
    if not {"Nº CONTRATO", "ANO", "EMPRESA", "CNPJ", "OBJETO"}.issubset(headers):
        raise ValidationError("A linha 4 da aba DADOS não contém as colunas contratuais esperadas.")
    parameters: dict[str, Any] = {}
    if "PARÂMETROS" in workbook.sheetnames:
        for row in workbook["PARÂMETROS"].iter_rows(min_row=3, max_col=3, values_only=True):
            if row[0] and row[1] is not None:
                parameters[_text(row[0])] = _json_value(row[1])
    batch.parameters = parameters
    counts = {ImportRowStatus.VALID: 0, ImportRowStatus.WARNING: 0, ImportRowStatus.INVALID: 0}
    for row_number, values in enumerate(worksheet.iter_rows(min_row=5, values_only=True), start=5):
        if not any(value is not None for value in values):
            continue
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
def stage_workbook(content: bytes, filename: str, user) -> ImportBatch:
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
        unit, _ = OrganizationUnit.objects.get_or_create(
            code=data["unit"][:32], defaults={"name": data["unit"]}
        )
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
