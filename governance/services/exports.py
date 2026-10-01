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
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
)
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
    gettext_lazy("Renewal decision"),
    gettext_lazy("End date"),
    gettext_lazy("Current value"),
    gettext_lazy("Term and renewal"),
    gettext_lazy("Managers"),
    gettext_lazy("Reviewers"),
    gettext_lazy("Procedures"),
    gettext_lazy("Payment procedure"),
    gettext_lazy("Outstanding items"),
    gettext_lazy("Committed"),
    gettext_lazy("Recognized obligations"),
    gettext_lazy("Paid"),
    gettext_lazy("Available balance"),
]


def export_contract_queryset(user, *, unit_id="", parameters=None):
    from django.db.models import Q

    from governance.services.contracts import filter_contracts

    parameters = parameters or {}
    queryset = authorized_queryset(
        Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"), user
    )
    snapshot = parameters.get("analysis_scope")
    if snapshot is not None:
        condition = Q(unit_id__in=snapshot["unit_ids"])
        if snapshot.get("include_unassigned"):
            condition |= Q(unit__isnull=True)
        queryset = queryset.filter(condition)
        queryset, _ = filter_contracts(queryset, user, parameters.get("filters", {}))
    elif unit_id:
        from core.unit_scope import parse_scope

        scope, _ = parse_scope(user, {"scope_unit": unit_id})
        queryset = queryset.filter(scope.query())
    readable = queryset.count()
    queryset = authorized_queryset(
        queryset, user, roles=action_capability_candidates(CapabilityCode.CONTRACTS_MANAGE, "export")
    )
    return queryset, readable - queryset.count()


def can_download_export(export, user):
    """Authorize both the stored rows' original units and their current records."""
    if export.resource != "CONTRACTS":
        from governance.services.export_registry import can_download

        # No audit bypass here: the downloader must be able to export every row themselves.
        return can_download(export, user)
    if has_action_capability(user, CapabilityCode.AUDIT_VIEW, "export", unit_id=""):
        return True
    grants = CapabilityGrants(user)
    snapshot = export.parameters.get("exported_scope")
    if snapshot is None:
        # Legacy files have no row manifest; only global access can cover their contents.
        return grants.allows(CapabilityCode.CONTRACTS_MANAGE, "export", global_only=True)
    allowed_units = grants.units(CapabilityCode.CONTRACTS_MANAGE, "export")
    if allowed_units is not None and not set(snapshot["unit_ids"]) <= allowed_units:
        return False
    contract_ids = set(snapshot["contract_ids"])
    return Contract.objects.filter(pk__in=contract_ids).filter(
        grants.scope_q(CapabilityCode.CONTRACTS_MANAGE, "export")
    ).count() == len(contract_ids)


def _contract_rows(contracts):
    for contract in contracts:
        managers = [
            item.name for item in contract.assignments.all() if item.is_current() and item.role == "MANAGER"
        ]
        inspectors = [
            item.name for item in contract.assignments.all() if item.is_current() and item.role != "MANAGER"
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
            contract.get_renewal_decision_display(),
            format_date(contract.current_end_date),
            format_money(contract.current_value),
            contract.renewal_state.label,
            "; ".join(managers),
            "; ".join(inspectors),
            contract.procurement_process,
            contract.payment_process,
            "; ".join(contract.quality_issues()),
            format_money(contract.committed_amount),
            format_money(contract.settled_amount),
            format_money(contract.paid_amount),
            format_money(contract.available_balance),
        ]


def _csv(rows: list[list], headers=HEADERS) -> bytes:
    output = io.StringIO()
    writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
    writer.writerow([str(header) for header in headers])
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")


EXPIRY_HORIZONS = [
    (None, gettext_lazy("No end date")),
    (-1, gettext_lazy("Expired")),
    (30, gettext_lazy("Ends within 30 days")),
    (90, gettext_lazy("Ends in 31 to 90 days")),
    (180, gettext_lazy("Ends in 91 to 180 days")),
    (float("inf"), gettext_lazy("Ends in more than 180 days")),
]


def _expiry_horizon(contract, today):
    if contract.current_end_date is None:
        return EXPIRY_HORIZONS[0][1]
    days = (contract.current_end_date - today).days
    return next(label for limit, label in EXPIRY_HORIZONS[1:] if days <= limit)


def _contract_dashboard(workbook, contracts, scope_label) -> None:
    """First sheet of the contract XLSX: headline figures, breakdowns and their charts."""
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Font

    from governance.models import ContractRenewalDecision, ContractStatus, RenewalState
    from governance.services.contracts import dashboard_summary

    summary = dashboard_summary(contracts)
    states = summary["renewal_states"]
    today = timezone.localdate()
    sheet = workbook.create_sheet(gettext("Dashboard")[:31])
    for column, width in zip("ABC", (44, 14, 20), strict=True):
        sheet.column_dimensions[column].width = width
    rows = 0

    def append(*values, bold=False, money_column=None):
        nonlocal rows
        cells = []
        for index, value in enumerate(neutralize_spreadsheet_row(values)):
            cell = WriteOnlyCell(sheet, value)
            cell.font = Font(bold=bool(bold), size=14 if bold == "title" else 11)
            if index == money_column:
                cell.number_format = "#,##0.00"
            cells.append(cell)
        sheet.append(cells)
        rows += 1
        return rows

    append(gettext("Contract dashboard"), bold="title")
    append(gettext("Scope"), scope_label or gettext("All authorized contracts"))
    append(gettext("Reference date"), format_date(today))
    append()
    append(gettext("Summary"), bold=True)
    append(gettext("Contracts"), summary["count"])
    append(gettext("Current value"), summary["current_value"], money_column=1)
    append(gettext("Contracts requiring action"), summary["action_required"])
    append(gettext("Value of contracts requiring action"), summary["value_at_risk"], money_column=1)
    append(gettext("Expired"), summary["expired"])
    append(gettext("Contracts with record pending items"), summary["quality_issues"])

    sections = [
        (gettext("Term and renewal"), RenewalState.choices, lambda item: RenewalState(states[item.pk]).label),
        (gettext("Status"), ContractStatus.choices, lambda item: item.get_status_display()),
        (
            gettext("Renewal decision"),
            ContractRenewalDecision.choices,
            lambda item: item.get_renewal_decision_display(),
        ),
        (
            gettext("Expiry horizon (open contracts)"),
            [(None, label) for _, label in EXPIRY_HORIZONS],
            lambda item: None if item.status == ContractStatus.CLOSED else _expiry_horizon(item, today),
        ),
    ]
    chart_row = 1
    for title, choices, label_of in sections:
        totals = {str(label): [0, 0] for _, label in choices}
        for contract in contracts:
            label = label_of(contract)
            if label is not None:
                totals[str(label)][0] += 1
                totals[str(label)][1] += contract.current_value or 0
        append()
        header = append(title, gettext("Contracts"), gettext("Current value"), bold=True)
        for label, (count, value) in totals.items():
            append(label, count, value, money_column=2)
        chart = BarChart()
        chart.type, chart.title, chart.legend = "bar", title, None
        chart.height, chart.width = 7, 16
        chart.add_data(Reference(sheet, min_col=2, min_row=header, max_row=rows), titles_from_data=True)
        chart.set_categories(Reference(sheet, min_col=1, min_row=header + 1, max_row=rows))
        sheet.add_chart(chart, f"E{chart_row}")
        chart_row += 15


def _xlsx(rows: list[list], scope_label="", headers=HEADERS, title=None, dashboard=None) -> bytes:
    workbook = Workbook(write_only=True)
    workbook.properties.description = scope_label
    if dashboard is not None:
        _contract_dashboard(workbook, dashboard, scope_label)
    sheet = workbook.create_sheet(str(title or gettext("Contracts"))[:31])
    sheet.append(neutralize_spreadsheet_row(str(header) for header in headers))
    for row in rows:
        sheet.append(neutralize_spreadsheet_row(row))
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _pdf(rows: list[list], scope_label="", headers=HEADERS, title=None) -> bytes:
    html = render_to_string(
        "exports/contracts_pdf.html",
        {"headers": headers, "rows": rows, "scope_label": scope_label, "title": title},
    )
    return HTML(string=html).write_pdf()


def generate_export(export: ExportRequest) -> ExportRequest:
    from core.localization import locale_snapshot, snapshot_locale

    with snapshot_locale(export.parameters.get("locale") or locale_snapshot()):
        return _generate_export(export)


def _encode(export, rows, *, headers=HEADERS, title=None, basename="contracts", dashboard=None):
    stamp = timezone.localdate().isoformat()
    label = export.parameters.get("analysis_scope", {}).get("label", "")
    # Contract files keep the original call shape; other resources pass their own columns.
    layout = {} if headers is HEADERS else {"headers": headers, "title": title}
    if export.format == ExportFormat.CSV:
        content = _csv(rows, **({"headers": headers} if layout else {}))
        extension, content_type = "csv", "text/csv; charset=utf-8"
    elif export.format == ExportFormat.XLSX:
        content = _xlsx(rows, label, dashboard=dashboard, **layout)
        extension = "xlsx"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        content, extension, content_type = _pdf(rows, label, **layout), "pdf", "application/pdf"
    export.content = content
    export.filename = f"govtic-{basename}-{stamp}.{extension}"
    export.content_type = content_type
    export.status = ExportStatus.READY
    export.expires_at = timezone.now() + timedelta(days=1)
    export.error = ""
    export.save()


def _generate_registered_export(export: ExportRequest) -> ExportRequest:
    from governance.services.export_registry import RESOURCES

    resource = RESOURCES[export.resource]
    if not resource.can_export(export.requested_by):
        raise PermissionError(gettext("The user does not have permission to export these records."))
    export.status = ExportStatus.PROCESSING
    export.save(update_fields=["status", "updated_at"])
    try:
        records = list(resource.records(export.requested_by, export.parameters))
        export.parameters["exported_ids"] = [str(record.pk) for record in records]
        _encode(
            export,
            list(resource.rows(records)),
            headers=resource.headers,
            title=resource.label,
            basename=resource.filename,
        )
    except Exception as exc:
        export.status = ExportStatus.FAILED
        export.error = str(exc)[:8000]
        export.save(update_fields=["status", "error", "updated_at"])
        raise
    return export


def _generate_export(export: ExportRequest) -> ExportRequest:
    if export.resource != "CONTRACTS":
        return _generate_registered_export(export)
    if not has_action_capability(
        export.requested_by,
        CapabilityCode.CONTRACTS_MANAGE,
        "export",
        unit_id=None if export.parameters.get("analysis_scope") else export.parameters.get("unit_id") or None,
    ):
        raise PermissionError(gettext("The user does not have permission to export contracts."))
    export.status = ExportStatus.PROCESSING
    export.save(update_fields=["status", "updated_at"])
    try:
        queryset, excluded = export_contract_queryset(
            export.requested_by, unit_id=export.parameters.get("unit_id", ""), parameters=export.parameters
        )
        export.parameters["excluded_count"] = excluded
        contracts = list(queryset)
        export.parameters["exported_scope"] = {
            "contract_ids": [str(contract.pk) for contract in contracts],
            "unit_ids": sorted({str(contract.unit_id or "") for contract in contracts}),
        }
        _encode(export, list(_contract_rows(contracts)), dashboard=contracts)
    except Exception as exc:
        export.status = ExportStatus.FAILED
        export.error = str(exc)[:8000]
        export.save(update_fields=["status", "error", "updated_at"])
        raise
    return export


@transaction.atomic
def request_export(*, actor, format, unit_id="", scope=None, filters=None, resource="CONTRACTS"):
    from django.contrib.auth import get_user_model
    from django.core.exceptions import PermissionDenied, ValidationError

    from core.admission import AdmissionLimited
    from core.models import BackgroundJob
    from governance.services.export_registry import RESOURCES

    if resource != "CONTRACTS":
        if resource not in RESOURCES or not RESOURCES[resource].can_export(actor):
            raise PermissionDenied
    elif not has_action_capability(
        actor, CapabilityCode.CONTRACTS_MANAGE, "export", unit_id=None if scope else unit_id or None
    ):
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
    if resource != "CONTRACTS":
        keys = RESOURCES[resource].filter_keys
        parameters = {"filters": {key: value for key, value in (filters or {}).items() if key in keys}}
        export = ExportRequest.objects.create(
            requested_by=actor, format=format, resource=resource, parameters=parameters
        )
        return export, _enqueue(export, actor)
    parameters = {"unit_id": unit_id}
    if scope is not None:
        from core.models import OrganizationUnit
        from core.unit_scope import available_management_units

        ids = scope.unit_ids
        if ids is None:
            ids = {str(pk) for pk in available_management_units(actor).values_list("pk", flat=True)}
        parameters["analysis_scope"] = {
            "unit_id": scope.unit_id,
            "mode": scope.mode,
            "content": scope.content,
            "unit_ids": sorted(ids),
            "include_unassigned": scope.unit_id == "all",
        }
        unit = OrganizationUnit.objects.filter(pk=scope.unit_id).first() if scope.unit_id != "all" else None
        parameters["analysis_scope"]["label"] = (
            gettext("All units in my scope")
            if unit is None
            else (
                gettext("{unit} only") if scope.mode == "own" else gettext("{unit} and subordinate units")
            ).format(unit=unit.code)
        )
        parameters["filters"] = {
            key: value
            for key, value in (filters or {}).items()
            if key in {"q", "state", "horizon", "focus", "status"}
        }
    export = ExportRequest.objects.create(requested_by=actor, format=format, parameters=parameters)
    return export, _enqueue(export, actor)


def _enqueue(export, actor):
    from core.models import BackgroundJob

    job, _ = BackgroundJob.enqueue(
        "export.generate", {"export_id": str(export.pk)}, unique_key=f"export:{export.pk}", priority=60
    )
    job.actor_id = actor.pk
    job.save(update_fields=["actor_id"])
    return job
