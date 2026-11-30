from __future__ import annotations

import io
from datetime import timedelta

import xlsxwriter
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.list_filters import filter_snapshot, query_params
from core.localization import format_date, locale_snapshot, money_label, money_number, snapshot_locale
from core.models import BackgroundJob, CapabilityCode, lock_user
from core.pdf import render_pdf_from_html
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
)
from core.spreadsheets import neutralize_spreadsheet_row, safe_csv_writer, xlsx_cell
from core.unit_scope import PERSONAL_TASK_TABS, parse_personal_task_scope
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
    money_label(gettext_lazy("Current value")),
    gettext_lazy("Term and renewal"),
    gettext_lazy("Manager"),
    gettext_lazy("Reviewers"),
    gettext_lazy("Procurement process"),
    gettext_lazy("Payment procedure"),
    gettext_lazy("Outstanding items"),
    gettext_lazy("Financial inconsistencies"),
    money_label(gettext_lazy("Committed")),
    money_label(gettext_lazy("Recognized obligations")),
    money_label(gettext_lazy("Paid")),
    money_label(gettext_lazy("Available balance")),
]


def export_contract_queryset(user, *, unit_id="", parameters=None):
    from governance.services.contracts import filter_contracts

    parameters = parameters or {}
    queryset = authorized_queryset(
        Contract.objects.select_related("supplier", "unit").prefetch_related("assignments", "instruments"),
        user,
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
    if not grants.allows(CapabilityCode.CONTRACTS_MANAGE, "export"):
        return False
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
    from governance.services.contract_report import contract_rows

    rows, closed_rows, _ = contract_rows(contracts)
    for row in [*rows, *closed_rows]:
        yield [
            row["number"],
            row["supplier"],
            row["tax_id"],
            row["tax_country"],
            row["object"],
            row["unit"],
            row["status_label"],
            row["phase_label"],
            row["decision_label"],
            format_date(row["end_date"]),
            money_number(row["value"]),
            row["state_label"],
            "; ".join(row["managers"]),
            "; ".join(row["reviewers"]),
            row["procurement_process"],
            row["payment_process"],
            "; ".join(row["issues"]),
            "; ".join(row["finance_warnings"]),
            money_number(row["committed"]),
            money_number(row["settled"]),
            money_number(row["paid"]),
            money_number(row["balance"]),
        ]


def _csv(rows: list[list], headers=HEADERS) -> bytes:
    output = io.StringIO()
    writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
    writer.writerow([str(header) for header in headers])
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + output.getvalue().encode("utf-8")


def _xlsx(rows: list[list], scope_label="", headers=HEADERS, title=None) -> bytes:
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(
        output,
        {
            "constant_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "default_date_format": "yyyy-mm-dd",
        },
    )
    if scope_label:
        workbook.set_properties({"comments": str(scope_label)})
    sheet_name = "".join(" " if ch in "[]:*?/\\" else ch for ch in str(title or gettext("Contracts")))[:31]
    sheet = workbook.add_worksheet(sheet_name or "Export")
    sheet.write_row(0, 0, neutralize_spreadsheet_row(str(header) for header in headers))
    for row_index, row in enumerate(rows, start=1):
        sheet.write_row(row_index, 0, [xlsx_cell(value) for value in row])
    workbook.close()
    return output.getvalue()


def _table_html(rows: list[list], scope_label="", headers=HEADERS, title=None) -> str:
    return render_to_string(
        "exports/contracts_pdf.html",
        {"headers": headers, "rows": rows, "scope_label": scope_label, "title": title},
    )


def _report_pdf(report) -> bytes:
    from governance.services.contract_report import render_report

    return render_pdf_from_html(render_report(report, interactive=False))


def _pdf(rows: list[list], scope_label="", headers=HEADERS, title=None) -> bytes:
    return render_pdf_from_html(_table_html(rows, scope_label, headers, title))


def generate_export(export: ExportRequest) -> ExportRequest:
    with snapshot_locale(export.parameters.get("locale") or locale_snapshot()):
        return _generate_export(export)


def _encode(export, rows, *, headers=HEADERS, title=None, basename="contracts", report=None):
    """Write the file; contract exports pass their ``report`` for the overview and detail layout."""
    from governance.services.contract_report import render_report, report_xlsx

    stamp = timezone.localdate().isoformat()
    label = export.parameters.get("analysis_scope", {}).get("label", "")
    layout = {"headers": headers, "title": title}
    if export.format == ExportFormat.CSV:
        content = _csv(rows, headers=headers)
        extension, content_type = "csv", "text/csv; charset=utf-8"
    elif export.format == ExportFormat.XLSX:
        content = report_xlsx(report) if report else _xlsx(rows, label, **layout)
        extension = "xlsx"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif export.format == ExportFormat.HTML:
        html = render_report(report, interactive=True) if report else _table_html(rows, label, **layout)
        content, extension, content_type = html.encode("utf-8"), "html", "text/html; charset=utf-8"
    elif report:
        content, extension, content_type = _report_pdf(report), "pdf", "application/pdf"
    else:
        content, extension, content_type = _pdf(rows, label, **layout), "pdf", "application/pdf"
    filename = f"govtic-{basename}-{stamp}.{extension}"
    old_file_name = export.file.name if export.file else ""
    storage = export.file.storage
    stored_name = storage.save(f"exports/{export.pk}-{filename}", ContentFile(content))
    export.file.name = stored_name
    export.legacy_content = None
    export.filename = filename
    export.content_type = content_type
    export.status = ExportStatus.READY
    export.expires_at = timezone.now() + timedelta(days=1)
    export.error = ""
    try:
        export.save()
    except Exception:
        try:
            storage.delete(stored_name)
        except Exception:
            pass
        raise
    if old_file_name and old_file_name != stored_name:
        transaction.on_commit(lambda name=old_file_name: storage.delete(name))


def purge_expired_exports() -> int:
    """The daily export.purge job: an export past its expiry keeps its record and loses its file."""
    total = 0
    chunk_size = 500
    now = timezone.now()
    while True:
        batch = list(
            ExportRequest.objects.filter(expires_at__lt=now)
            .filter(Q(file__gt="") | Q(legacy_content__isnull=False))
            .defer("legacy_content")
            .order_by("pk")[:chunk_size]
        )
        if not batch:
            break
        cleaned_ids = []
        for export in batch:
            if export.file:
                export.file.delete(save=False)
            cleaned_ids.append(export.pk)
        total += ExportRequest.objects.filter(pk__in=cleaned_ids).update(file="", legacy_content=None)
        if len(batch) < chunk_size:
            break
    return total


def _is_personal_task_export(resource, filters) -> bool:
    return resource == "TASKS" and query_params(filters).get("tab") in PERSONAL_TASK_TABS


def _export_scope_snapshot(actor, scope, *, personal=False) -> dict:
    from core.models import OrganizationUnit
    from core.unit_scope import available_management_units

    ids = scope.unit_ids
    if ids is None:
        ids = {str(pk) for pk in available_management_units(actor).values_list("pk", flat=True)}
    unit = OrganizationUnit.objects.filter(pk=scope.unit_id).first() if scope.unit_id != "all" else None
    label = (
        gettext("All units in my scope")
        if unit is None
        else (
            gettext("{unit} only") if scope.mode == "own" else gettext("{unit} and subordinate units")
        ).format(unit=unit.code)
    )
    snapshot = {
        "unit_id": scope.unit_id,
        "mode": scope.mode,
        "content": scope.content,
        "unit_ids": sorted(ids),
        "include_unassigned": scope.unit_id == "all",
        "label": label,
    }
    if personal:
        snapshot["personal"] = True
    return snapshot


def _generate_registered_export(export: ExportRequest) -> ExportRequest:
    from governance.services.export_registry import RESOURCES

    resource = RESOURCES[export.resource]
    if not resource.can_export(export.requested_by):
        raise PermissionError(gettext("The user does not have permission to export these records."))
    export.status = ExportStatus.PROCESSING
    export.save(update_fields=["status", "updated_at"])
    try:
        snapshot = export.parameters.get("analysis_scope") or {}
        filters = export.parameters.get("filters", {})
        if _is_personal_task_export(export.resource, filters):
            if not snapshot.get("personal"):
                # Older requests captured the global selector. Recover the personal selection from its filters.
                scope = parse_personal_task_scope(export.requested_by, query_params(filters))
                export.parameters["analysis_scope"] = _export_scope_snapshot(
                    export.requested_by, scope, personal=True
                )
        elif snapshot:
            from core.unit_scope import UnitScope

            # The list's analysis scope, as the requester saw it; the coverage filter is not carried
            # (the form posts "local"), so organizational records stay in the file.
            export.requested_by._analysis_enabled = True
            export.requested_by._analysis_scope = UnitScope(
                None if snapshot["unit_id"] == "all" else frozenset(snapshot["unit_ids"]),
                mode=snapshot["mode"],
                content="all",
                unit_id=snapshot["unit_id"],
            )
        records = list(resource.records(export.requested_by, export.parameters))
        export.parameters["exported_ids"] = [str(record.pk) for record in records]
        export.parameters["result_summary"] = {
            "count": len(records),
            "generated_at": timezone.now().isoformat(),
        }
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


def export_criteria(export):
    """Describe captured criteria, never reconstruct an old selection from today's database."""
    from governance.models import RenewalState
    from governance.services.contracts import CONTRACT_STATUS_TABS

    if not export.parameters.get("criteria_version"):
        return None
    filters = export.parameters.get("filters", {})
    labels = {
        "q": gettext("Search"),
        "state": gettext("Term and renewal"),
        "horizon": gettext("Horizon"),
        "focus": gettext("Focus"),
        "status": gettext("Status"),
    }
    choices = {
        "status": dict(CONTRACT_STATUS_TABS),
        "state": dict(RenewalState.choices),
        "horizon": {
            "90": gettext("90 days"),
            "180": gettext("180 days"),
            "365": gettext("365 days"),
            "expired-recent": gettext("Recently expired"),
            "expired-older": gettext("Expired earlier"),
        },
        "focus": {
            "active": gettext("Active"),
            "renewals": gettext("Renewals"),
            "action-required": gettext("Action required"),
            "critical-action": gettext("Critical action required"),
        },
    }
    result = []
    for key in ("q", "status", "state", "horizon", "focus"):
        if key not in filters:
            continue
        values = filters[key] if isinstance(filters[key], list) else [filters[key]]
        result.append(
            {
                "label": labels[key],
                "value": ", ".join(
                    str(choices.get(key, {}).get(value, value or gettext("All"))) for value in values
                ),
            }
        )
    return result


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
        from governance.services.contract_report import build_contract_report

        contracts = list(queryset)
        export.parameters["result_summary"] = {
            "count": len(contracts),
            "generated_at": timezone.now().isoformat(),
        }
        export.parameters["exported_scope"] = {
            "contract_ids": [str(contract.pk) for contract in contracts],
            "unit_ids": sorted({str(contract.unit_id or "") for contract in contracts}),
        }
        if export.format == ExportFormat.CSV:
            _encode(export, list(_contract_rows(contracts)))
        else:
            report = build_contract_report(
                contracts, scope_label=export.parameters.get("analysis_scope", {}).get("label", "")
            )
            _encode(export, [], report=report)
    except Exception as exc:
        export.status = ExportStatus.FAILED
        export.error = str(exc)[:8000]
        export.save(update_fields=["status", "error", "updated_at"])
        raise
    return export


@transaction.atomic
def request_export(*, actor, format, unit_id="", scope=None, filters=None, resource="CONTRACTS"):
    from core.admission import AdmissionLimited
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
    lock_user(actor.pk)
    exports = ExportRequest.objects.filter(requested_by=actor)
    active = BackgroundJob.objects.filter(
        job_type="export.generate",
        status__in=["PENDING", "RUNNING", "RETRY"],
        actor_id=actor.pk,
    )
    if active.count() >= 2:
        raise AdmissionLimited(wait=60, in_progress=True)
    recent = exports.filter(created_at__gt=timezone.now() - timedelta(minutes=10)).order_by("created_at")
    if recent.count() >= 5:
        raise AdmissionLimited(
            wait=(recent.first().created_at + timedelta(minutes=10) - timezone.now()).total_seconds()
        )
    parameters = {} if resource != "CONTRACTS" else {"unit_id": unit_id}
    if resource != "CONTRACTS":
        parameters["filters"] = filter_snapshot(filters, RESOURCES[resource].filter_keys)
    personal = _is_personal_task_export(resource, parameters.get("filters"))
    if personal:
        scope = parse_personal_task_scope(actor, query_params(parameters["filters"]))
    if scope is not None:
        parameters["analysis_scope"] = _export_scope_snapshot(actor, scope, personal=personal)
    if resource != "CONTRACTS":
        export = ExportRequest.objects.create(
            requested_by=actor, format=format, resource=resource, parameters=parameters
        )
        return export, _enqueue(export, actor)
    if scope is not None:
        from governance.services.contracts import filter_contracts

        _, selection = filter_contracts(Contract.objects.none(), actor, filters or {})
        parameters["filters"] = selection["effective_filters"]
    parameters["criteria_version"] = 1
    export = ExportRequest.objects.create(requested_by=actor, format=format, parameters=parameters)
    return export, _enqueue(export, actor)


def regeneration_scope(export, actor):
    """Resolve the saved logical selection against today's units, never the old row manifest."""
    from core.unit_scope import parse_scope

    filters = export.parameters.get("filters", {})
    if _is_personal_task_export(export.resource, filters):
        return parse_personal_task_scope(actor, query_params(filters))
    saved = export.parameters.get("analysis_scope") or {}
    return parse_scope(
        actor,
        {
            "scope_unit": saved.get("unit_id") or export.parameters.get("unit_id") or "all",
            "scope_mode": saved.get("mode", "subtree"),
            "scope_content": saved.get("content", "local"),
        },
    )[0]


def regenerate_export(export, actor):
    """A fresh request with current authorization; the previous export remains immutable."""
    return request_export(
        actor=actor,
        format=export.format,
        resource=export.resource,
        scope=regeneration_scope(export, actor),
        filters=export.parameters.get("filters", {}),
    )


def _enqueue(export, actor):
    job, _ = BackgroundJob.enqueue(
        "export.generate", {"export_id": str(export.pk)}, unique_key=f"export:{export.pk}", priority=60
    )
    job.actor_id = actor.pk
    job.save(update_fields=["actor_id"])
    return job
