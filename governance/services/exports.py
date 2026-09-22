from __future__ import annotations

import io
from datetime import timedelta

from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy
from openpyxl import Workbook
from weasyprint import HTML

from core.localization import format_date, format_money
from core.models import CapabilityCode
from core.permissions import action_capability_candidates, has_action_capability, scope_queryset
from core.spreadsheets import neutralize_spreadsheet_row, safe_csv_writer
from governance.models import Contract, ExportFormat, ExportRequest, ExportStatus

HEADERS = [
    gettext_lazy("Contract"),
    gettext_lazy("Supplier"),
    gettext_lazy("Tax identifier"),
    gettext_lazy("Issuing country"),
    gettext_lazy("Subject matter"),
    gettext_lazy("Unit"),
    gettext_lazy("Status"),
    gettext_lazy("Phase"),
    gettext_lazy("End date"),
    gettext_lazy("Current value"),
    gettext_lazy("Renewal"),
    gettext_lazy("Managers"),
    gettext_lazy("Reviewers"),
    gettext_lazy("Procedures"),
    gettext_lazy("Payment procedure"),
    gettext_lazy("Outstanding items"),
]


def _contract_rows(user, *, unit_id=""):
    # Rows need both contract read and the exact export action in their unit.
    queryset = scope_queryset(
        scope_queryset(
            Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"),
            user,
        ),
        user,
        roles=action_capability_candidates(CapabilityCode.CONTRACTS_MANAGE, "export"),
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
            contract.supplier.tax_id,
            contract.supplier.tax_country,
            contract.object,
            contract.unit.code,
            contract.get_status_display(),
            contract.get_phase_display(),
            format_date(contract.current_end_date),
            format_money(contract.current_value),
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
    writer.writerow([str(header) for header in HEADERS])
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")


def _xlsx(rows: list[list]) -> bytes:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(str(gettext("Contracts")))
    sheet.append(neutralize_spreadsheet_row(str(header) for header in HEADERS))
    for row in rows:
        sheet.append(neutralize_spreadsheet_row(row))
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _pdf(rows: list[list]) -> bytes:
    html = render_to_string("exports/contracts_pdf.html", {"headers": HEADERS, "rows": rows})
    return HTML(string=html).write_pdf()


def generate_export(export: ExportRequest) -> ExportRequest:
    from core.localization import locale_snapshot, snapshot_locale

    with snapshot_locale(export.parameters.get("locale") or locale_snapshot()):
        return _generate_export(export)


def _generate_export(export: ExportRequest) -> ExportRequest:
    if not has_action_capability(
        export.requested_by,
        CapabilityCode.CONTRACTS_MANAGE,
        "export",
        unit_id=export.parameters.get("unit_id") or None,
    ):
        raise PermissionError(gettext("The user does not have permission to export contracts."))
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
        export.filename = f"govtic-contracts-{stamp}.{extension}"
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


@transaction.atomic
def request_export(*, actor, format, unit_id=""):
    from django.contrib.auth import get_user_model
    from django.core.exceptions import PermissionDenied, ValidationError

    from core.admission import AdmissionLimited
    from core.models import BackgroundJob

    if not has_action_capability(actor, CapabilityCode.CONTRACTS_MANAGE, "export", unit_id=unit_id or None):
        raise PermissionDenied
    if format not in ExportFormat.values:
        raise ValidationError("Unsupported export format.")
    get_user_model().objects.select_for_update().get(pk=actor.pk)
    exports = ExportRequest.objects.filter(requested_by=actor)
    active = BackgroundJob.objects.filter(
        job_type="export.generate",
        status__in=["PENDING", "RUNNING", "RETRY"],
        actor_id=actor.pk,
    )
    if active.count() >= 2:
        raise AdmissionLimited(wait=60)
    recent = exports.filter(created_at__gt=timezone.now() - timedelta(minutes=10)).order_by("created_at")
    if recent.count() >= 5:
        raise AdmissionLimited(
            wait=(recent.first().created_at + timedelta(minutes=10) - timezone.now()).total_seconds()
        )
    export = ExportRequest.objects.create(requested_by=actor, format=format, parameters={"unit_id": unit_id})
    job, _ = BackgroundJob.enqueue(
        "export.generate", {"export_id": str(export.pk)}, unique_key=f"export:{export.pk}", priority=60
    )
    job.actor_id = actor.pk
    job.save(update_fields=["actor_id"])
    return export, job
