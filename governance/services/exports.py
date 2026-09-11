from __future__ import annotations

import io
from datetime import timedelta

from django.template.loader import render_to_string
from django.utils import timezone
from openpyxl import Workbook
from weasyprint import HTML

from core.models import CapabilityCode
from core.permissions import has_action_capability, scope_queryset
from core.spreadsheets import neutralize_spreadsheet_row, safe_csv_writer
from governance.models import Contract, ExportFormat, ExportRequest, ExportStatus

HEADERS = [
    "Contrato",
    "Fornecedor",
    "CNPJ",
    "Objeto",
    "Unidade",
    "Situação",
    "Fase",
    "Vigência final",
    "Valor vigente",
    "Renovação",
    "Gestores",
    "Fiscais",
    "Processo contratação",
    "Processo pagamento",
    "Pendências",
]


def _contract_rows(user, *, unit_id=""):
    queryset = scope_queryset(
        Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"),
        user,
    )
    if unit_id:
        from core.models import OrganizationUnit
        from core.unit_scope import unit_scope_query

        unit = OrganizationUnit.objects.get(pk=unit_id)
        queryset = queryset.filter(unit_scope_query(unit))
    for contract in queryset:
        managers = [
            item.name for item in contract.assignments.all() if item.active and item.role == "MANAGER"
        ]
        inspectors = [
            item.name for item in contract.assignments.all() if item.active and item.role != "MANAGER"
        ]
        yield [
            contract.display_number,
            contract.supplier.legal_name,
            contract.supplier.formatted_cnpj,
            contract.object,
            contract.unit.code,
            contract.get_status_display(),
            contract.get_phase_display(),
            contract.current_end_date.isoformat() if contract.current_end_date else "",
            str(contract.current_value) if contract.current_value is not None else "",
            contract.renewal_state.label,
            "; ".join(managers),
            "; ".join(inspectors),
            contract.procurement_process,
            contract.payment_process,
            "; ".join(contract.quality_issues()),
        ]


def _csv(rows: list[list]) -> bytes:
    output = io.StringIO()
    writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(HEADERS)
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")


def _xlsx(rows: list[list]) -> bytes:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Contratos")
    sheet.append(neutralize_spreadsheet_row(HEADERS))
    for row in rows:
        sheet.append(neutralize_spreadsheet_row(row))
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _pdf(rows: list[list]) -> bytes:
    html = render_to_string("exports/contracts_pdf.html", {"headers": HEADERS, "rows": rows})
    return HTML(string=html).write_pdf()


def generate_export(export: ExportRequest) -> ExportRequest:
    if not has_action_capability(
        export.requested_by,
        CapabilityCode.CONTRACTS_MANAGE,
        "export",
        unit_id=None,
    ):
        raise PermissionError("O usuário não possui permissão para exportar contratos.")
    export.status = ExportStatus.PROCESSING
    export.save(update_fields=["status", "updated_at"])
    try:
        rows = list(_contract_rows(export.requested_by, unit_id=export.parameters.get("unit_id", "")))
        stamp = timezone.localdate().isoformat()
        if export.format == ExportFormat.CSV:
            content = _csv(rows)
            extension = "csv"
            content_type = "text/csv; charset=utf-8"
        elif export.format == ExportFormat.XLSX:
            content = _xlsx(rows)
            extension = "xlsx"
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            content = _pdf(rows)
            extension = "pdf"
            content_type = "application/pdf"
        export.content = content
        export.filename = f"contratos-govtic-{stamp}.{extension}"
        export.content_type = content_type
        export.status = ExportStatus.READY
        export.expires_at = timezone.now() + timedelta(days=1)
        export.error = ""
        export.save()
    except Exception as exc:
        export.status = ExportStatus.FAILED
        export.error = str(exc)[:8000]
        export.save(update_fields=["status", "error", "updated_at"])
        raise
    return export
