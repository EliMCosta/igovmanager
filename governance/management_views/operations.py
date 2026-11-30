from __future__ import annotations

import io
from datetime import date
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    CharField,
    F,
    Q,
    Value,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from compliance.models import (
    CatalogImportStatus,
    SCFCatalogImport,
)
from compliance.permissions import can_view_catalog_imports
from core.forms import person_label
from core.jobs import job_type_label, visible_jobs
from core.list_filters import (
    PAGE_SIZE,
    apply_sort,
    choice_filter,
    date_filter,
    filter_field,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import localized_date
from core.models import (
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
    JobStatus,
    Notification,
)
from core.navigation import can_read_navigation, navigation_read_required
from core.permissions import (
    active_unit_scope_id,
    has_action_capability,
    scope_queryset,
)
from core.spreadsheets import safe_csv_writer
from governance.forms import (
    GLPIConnectionForm,
    ImportUploadForm,
)
from governance.management_views.common import (
    _page,
    global_capabilities_required,
)
from governance.models import (
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ExportFormat,
    ExportRequest,
    ExportStatus,
    ImportBatch,
    ImportRowStatus,
    ImportStatus,
)
from governance.services.audit_presentation import (
    event_action_label,
    event_changes,
    metadata_rows,
    named_records,
    object_label,
    object_names,
    record_url,
    referral_link,
)
from governance.services.imports import (
    TEMPLATE_EXAMPLE_ROW,
    TEMPLATE_HEADERS,
    create_import_upload,
    import_column_guidance,
    queue_import,
)
from integrations.models import GLPIConnection


def _can_view_job(user, job: BackgroundJob) -> bool:
    payload = job.payload if isinstance(job.payload, dict) else {}
    integration_job_identifier = {
        "glpi.sync_connection": "connection_id",
        "glpi.reconcile_mapping": "mapping_id",
    }.get(job.job_type)
    if integration_job_identifier and payload.get(integration_job_identifier):
        # Integration jobs may contain synchronized business records in their
        # payload/result.  The queue permission alone is therefore not enough
        # to open their detail; the explicit data read grant is required.
        return has_action_capability(
            user,
            CapabilityCode.SYNCED_DATA_VIEW,
            "read",
            unit_id="",
        ) and (
            has_action_capability(
                user,
                CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
                "read",
                unit_id="",
            )
            or has_action_capability(
                user,
                CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                "read",
                unit_id="",
            )
        )
    if has_action_capability(user, CapabilityCode.JOBS_VIEW, "read", unit_id=""):
        return True
    if export_id := payload.get("export_id"):
        return (
            _can_export_contracts(user)
            and ExportRequest.objects.filter(pk=export_id, requested_by=user).exists()
        )
    if batch_id := payload.get("batch_id"):
        return (
            ImportBatch.objects.filter(pk=batch_id, uploaded_by=user).exists()
            or SCFCatalogImport.objects.filter(pk=batch_id, uploaded_by=user).exists()
        )
    if notification_id := payload.get("notification_id"):
        return Notification.objects.filter(pk=notification_id, recipient=user).exists()
    return False


def _can_export_contracts(user) -> bool:
    """Export is a data action: the exports area needs an explicit export grant for some resource."""
    return can_read_navigation(user, "exports")


_SENSITIVE_JOB_KEYS = {
    "access_token",
    "api_key",
    "app_token",
    "authorization",
    "body",
    "client_secret",
    "correlation",  # a process message's key: the reference of the instance it may start
    "credential",
    "oauth_password",
    "password",
    "payload",
    "refresh_token",
    "secret",
    "session_token",
    "token",
    "user_token",
    "webhook_secret",
}


def _sanitize_job_value(value, *, key: str = ""):
    normalized = key.lower().replace("-", "_")
    if normalized and any(marker in normalized for marker in _SENSITIVE_JOB_KEYS):
        return "[protected]"
    if isinstance(value, dict):
        return {item_key: _sanitize_job_value(item, key=str(item_key)) for item_key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_job_value(item) for item in value]
    return value


def _job_connection_id(job: BackgroundJob) -> UUID | None:
    payload = job.payload if isinstance(job.payload, dict) else {}
    try:
        return UUID(str(payload.get("connection_id")))
    except (TypeError, ValueError):
        return None


def _sanitize_job_error(
    job: BackgroundJob,
    *,
    connections_by_id: dict[UUID, GLPIConnection] | None = None,
) -> str:
    from core.audit import redact_secret_text

    value = redact_secret_text(job.last_error or "", marker="[protected]")
    if connection_id := _job_connection_id(job):
        connection = (
            connections_by_id.get(connection_id)
            if connections_by_id is not None
            else GLPIConnection.objects.filter(pk=connection_id).first()
        )
        if connection:
            for field in GLPIConnectionForm.secret_fields + ("access_token", "refresh_token"):
                secret = getattr(connection, field, "")
                if secret:
                    value = value.replace(secret, "[protected]")
    return value


def _job_links(job: BackgroundJob) -> list[dict[str, str]]:
    payload = job.payload if isinstance(job.payload, dict) else {}
    links = []
    if export_id := payload.get("export_id"):
        links.append(
            {"label": gettext("Export"), "url": reverse("management:export-detail", args=[export_id])}
        )
    if batch_id := payload.get("batch_id"):
        if ImportBatch.objects.filter(pk=batch_id).exists():
            links.append(
                {"label": gettext("Import"), "url": reverse("management:import-detail", args=[batch_id])}
            )
        elif SCFCatalogImport.objects.filter(pk=batch_id).exists():
            links.append(
                {
                    "label": gettext("SCF import"),
                    "url": reverse("management:scf-import-detail", args=[batch_id]),
                }
            )
    if payload.get("connection_id"):
        links.append({"label": gettext("GLPI integration"), "url": reverse("management:integration-list")})
    if mapping_id := payload.get("mapping_id"):
        links.append(
            {
                "label": gettext("GLPI conflict"),
                "url": reverse("management:integration-mapping-detail", args=[mapping_id]),
            }
        )
    if notification_id := payload.get("notification_id"):
        notification = Notification.objects.filter(pk=notification_id).first()
        if notification and notification.link:
            links.append({"label": notification.display_title, "url": notification.link})
    return links


def filter_jobs(user, params) -> tuple:
    """The queue as its page lists it: the jobs the user follows, newest first, with the page's filters.

    The page and the API share it so they list the same jobs; returns the queryset, query and status.
    """
    queryset = visible_jobs(user).order_by("-created_at")
    query = params.get("q", "").strip()
    selected_status = params.get("status", "").strip()
    if query:
        queryset = queryset.filter(Q(job_type__icontains=query) | Q(unique_key__icontains=query))

    queryset = filter_field(
        queryset, params, "status", "status", default=selected_status, allowed=JobStatus.values
    )
    return queryset, query, selected_status


def can_retry_jobs(user) -> bool:
    return has_action_capability(user, CapabilityCode.JOBS_RETRY, "execute", unit_id="")


def retry_dead_job(pk, *, actor, reason: str, request_id) -> BackgroundJob:
    """Line a dead job up again for a stated reason; ValidationError when it may not run again."""
    if not reason:
        raise ValidationError(gettext("Please state the justification for repeating the work."))
    with transaction.atomic():
        job = get_object_or_404(BackgroundJob.objects.select_for_update(), pk=pk, status=JobStatus.DEAD)
        if not _can_view_job(actor, job):
            raise PermissionDenied(gettext("You do not have permission to repeat this job."))
        from governance.services.execution_authority import require_source_execution

        require_source_execution(job)
        job.requeue(actor=actor, reason=reason, request_id=request_id)
    return job


def describe_jobs(user, jobs) -> None:
    """Give each listed job what its row shows: the protected error, the type label, whether it opens."""
    connections_by_id = GLPIConnection.objects.in_bulk(
        connection_id for job in jobs if (connection_id := _job_connection_id(job)) is not None
    )
    for job in jobs:
        job.sanitized_error = _sanitize_job_error(job, connections_by_id=connections_by_id)
        job.type_label = job_type_label(job.job_type)
        job.can_open = _can_view_job(user, job)


@navigation_read_required("jobs")
def job_list(request: HttpRequest) -> HttpResponse:
    queryset, query, selected_status = filter_jobs(request.user, request.GET)
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    describe_jobs(request.user, page)
    return render(
        request,
        "management/job_list.html",
        {
            "page": page,
            "query": query,
            "selected_status": selected_status,
            "status_choices": JobStatus.choices,
        },
    )


@login_required
def job_detail(request: HttpRequest, pk) -> HttpResponse:
    job = get_object_or_404(BackgroundJob, pk=pk)
    if not _can_view_job(request.user, job):
        raise PermissionDenied
    if (
        request.headers.get("HX-Request") == "true"
        and job.status in {JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RETRY}
        and request.GET.get("poll_status") == job.status
        and request.GET.get("poll_attempts") == str(job.attempts)
    ):
        return HttpResponse(status=204)
    return render(
        request,
        "management/job_detail.html",
        {
            "job": job,
            "job_type_label": job_type_label(job.job_type),
            "sanitized_payload": _sanitize_job_value(job.payload),
            "sanitized_result": _sanitize_job_value(job.result),
            "sanitized_error": _sanitize_job_error(job),
            "job_links": _job_links(job),
            "can_retry": job.status == JobStatus.DEAD and can_retry_jobs(request.user),
        },
    )


@global_capabilities_required(CapabilityCode.JOBS_RETRY, action="execute")
@require_POST
def job_retry(request: HttpRequest, pk) -> HttpResponse:
    if not can_retry_jobs(request.user):
        raise PermissionDenied
    try:
        retry_dead_job(
            pk,
            actor=request.user,
            reason=request.POST.get("reason", "").strip(),
            request_id=request.request_id,
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:job-detail", pk=pk)
    messages.success(request, gettext("Work back in line."))
    return redirect("management:job-detail", pk=pk)


@login_required
@require_POST
def export_create(request: HttpRequest, format: str) -> HttpResponse:
    from governance.services.export_registry import can_export, module_enabled

    resource = request.POST.get("resource", "CONTRACTS")
    if not can_export(request.user, resource) or not module_enabled(request, resource):
        raise PermissionDenied
    if format not in ExportFormat.values:
        raise Http404
    from core.admission import AdmissionLimited, limited_response
    from governance.services.exports import request_export

    try:
        export, _ = request_export(
            actor=request.user,
            format=format,
            unit_id=active_unit_scope_id(request.user),
            scope=getattr(request, "analysis_scope", None),
            filters=request.POST,
            resource=resource,
        )
    except AdmissionLimited as exc:
        return limited_response(request, exc, "management:export-list")
    except ValidationError as exc:
        raise BadRequest(gettext("Invalid analysis scope.")) from exc
    return redirect("management:export-detail", pk=export.pk)


def _reads_all_exports(user) -> bool:
    # Other users' exports may span any unit, so only a global audit grant covers them.
    return has_action_capability(user, CapabilityCode.AUDIT_VIEW, "export", unit_id="")


def can_open_export(user, export: ExportRequest) -> bool:
    """Whoever reads the exports area opens their own exports; a global audit grant opens all."""
    return export.requested_by_id == user.pk or _reads_all_exports(user)


def filter_exports(user, params) -> tuple:
    """The exports as their page lists them; returns the queryset, query, status and format.

    The page and the API share it so they list the same exports.
    """
    from django.db.models import BooleanField, Case, Value, When

    queryset = (
        ExportRequest.objects.select_related("requested_by")
        .defer("legacy_content")
        .annotate(
            _has_content=Case(
                When(
                    Q(file__gt="") | (Q(legacy_content__isnull=False) & ~Q(legacy_content=b"")),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .order_by("-created_at")
    )
    if not _reads_all_exports(user):
        queryset = queryset.filter(requested_by=user)
    query = params.get("q", "").strip()
    selected_status = params.get("status", "").strip()
    selected_format = params.get("format", "").strip()
    if query:
        queryset = queryset.filter(
            Q(filename__icontains=query)
            | Q(requested_by__username__icontains=query)
            | Q(requested_by__first_name__icontains=query)
            | Q(requested_by__last_name__icontains=query)
        )

    queryset = filter_field(
        queryset, params, "status", "status", default=selected_status, allowed=ExportStatus.values
    )

    queryset = filter_field(
        queryset, params, "format", "format", default=selected_format, allowed=ExportFormat.values
    )
    return queryset, query, selected_status, selected_format


@login_required
def export_list(request: HttpRequest) -> HttpResponse:
    if not _can_export_contracts(request.user):
        raise PermissionDenied
    queryset, query, selected_status, selected_format = filter_exports(request.user, request.GET)
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    for export in page:
        export.download_available = _export_download_available(request, export)
    return render(
        request,
        "management/export_list.html",
        {
            "page": page,
            "query": query,
            "selected_status": selected_status,
            "selected_format": selected_format,
            "status_choices": ExportStatus.choices,
            "format_choices": ExportFormat.choices,
        },
    )


def _export_download_available(request, export):
    from governance.services.export_registry import module_enabled
    from governance.services.exports import can_download_export

    return (
        export.available
        and module_enabled(request, export.resource)
        and can_download_export(export, request.user)
    )


@login_required
def export_detail(request: HttpRequest, pk) -> HttpResponse:
    from django.db.models import BooleanField, Case, Value, When

    if not _can_export_contracts(request.user):
        raise PermissionDenied
    export = get_object_or_404(
        ExportRequest.objects.defer("legacy_content").annotate(
            _has_content=Case(
                When(
                    Q(file__gt="") | (Q(legacy_content__isnull=False) & ~Q(legacy_content=b"")),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        ),
        pk=pk,
    )
    if not can_open_export(request.user, export):
        raise PermissionDenied
    if (
        request.headers.get("HX-Request") == "true"
        and export.status in {ExportStatus.PENDING, ExportStatus.PROCESSING}
        and request.GET.get("poll_status") == export.status
    ):
        return HttpResponse(status=204)
    return render(request, "management/export_detail.html", _export_context(request, export))


def _export_context(request, export):
    from django.utils.dateparse import parse_datetime

    from governance.services.export_registry import can_export, module_enabled
    from governance.services.exports import export_criteria, regeneration_scope

    enabled = module_enabled(request, export.resource)
    can_regenerate = enabled and can_export(request.user, export.resource)
    scope_unavailable = False
    if can_regenerate:
        try:
            regeneration_scope(export, request.user)
        except ValidationError:
            can_regenerate, scope_unavailable = False, True
    return {
        "export": export,
        "export_criteria": export_criteria(export),
        "export_generated_at": parse_datetime(
            export.parameters.get("result_summary", {}).get("generated_at", "")
        ),
        "can_download": _export_download_available(request, export),
        "can_regenerate": can_regenerate,
        "scope_unavailable": scope_unavailable,
    }


@login_required
@require_POST
def export_regenerate(request: HttpRequest, pk) -> HttpResponse:
    from core.admission import AdmissionLimited, limited_response
    from governance.services.exports import regenerate_export

    if not _can_export_contracts(request.user):
        raise PermissionDenied
    export = get_object_or_404(ExportRequest, pk=pk)
    if not can_open_export(request.user, export):
        raise PermissionDenied
    context = _export_context(request, export)
    if context["scope_unavailable"]:
        messages.error(
            request,
            gettext(
                "The original scope is no longer available. Return to the resource list and choose an authorized scope."
            ),
        )
        return redirect("management:export-detail", pk=pk)
    if not context["can_regenerate"]:
        raise PermissionDenied
    try:
        new_export, _ = regenerate_export(export, request.user)
    except AdmissionLimited as exc:
        return limited_response(request, exc, "management:export-list")
    return redirect("management:export-detail", pk=new_export.pk)


@login_required
def export_download(request: HttpRequest, pk, *, recovery_page=True) -> HttpResponse:
    from governance.services.exports import can_download_export

    if not _can_export_contracts(request.user):
        raise PermissionDenied
    export = get_object_or_404(ExportRequest, pk=pk)
    if not can_open_export(request.user, export):
        raise PermissionDenied
    from governance.services.export_registry import module_enabled

    if not module_enabled(request, export.resource):
        raise PermissionDenied
    if export.status != ExportStatus.READY:
        raise Http404
    if export.expired:
        if not recovery_page:
            return HttpResponse(gettext("Export expired."), status=410)
        return render(request, "management/export_detail.html", _export_context(request, export), status=410)
    if not export.has_content:
        raise Http404
    if not can_download_export(export, request.user):
        raise PermissionDenied
    if export.file:
        from core.media_response import serve_private_file

        # Build the download response first so missing storage files raise Http404 before auditing DOWNLOAD.
        response = serve_private_file(
            request,
            export.file,
            filename=export.filename,
            content_type=export.content_type,
            inline=False,
            # An HTML report runs its script once saved; never on this origin if a browser renders it inline.
            csp="sandbox; default-src 'none'",
            buffered_fallback=True,
        )
    else:
        response = HttpResponse(bytes(export.legacy_content), content_type=export.content_type)
        response["Content-Disposition"] = content_disposition_header(True, export.filename)
        response["Cache-Control"] = "private, no-store"
        # An HTML report runs its script once saved; never on this origin if a browser renders it inline.
        response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    export.downloaded_at = timezone.now()
    export.save(update_fields=["downloaded_at", "updated_at"])
    AuditEvent.append(
        action="DOWNLOAD",
        object_type=export._meta.label_lower,
        object_id=str(export.pk),
        actor=request.user,
        request_id=getattr(request, "request_id", None),
        metadata={"resource": export.resource, "format": export.format, "filename": export.filename},
    )
    return response


@global_capabilities_required(CapabilityCode.CONTRACT_IMPORT_MANAGE, action="import")
def import_upload(request: HttpRequest) -> HttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.CONTRACT_IMPORT_MANAGE,
        "import",
        unit_id="",
    ):
        raise PermissionDenied
    form = ImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        uploaded = form.cleaned_data["file"]
        try:
            with transaction.atomic():
                batch = create_import_upload(uploaded.read(), uploaded.name, request.user)
                BackgroundJob.enqueue(
                    "contract.stage_import",
                    {"batch_id": str(batch.pk)},
                    unique_key=f"contract-stage:{batch.pk}",
                    priority=25,
                )
        except ValidationError as exc:
            form.add_error("file", exc)
        else:
            return redirect("management:import-detail", pk=batch.pk)

    return render(
        request,
        "management/import_upload.html",
        {
            "cancel_url": reverse("management:import-list"),
            "description": gettext("Send the CSV file for validation before applying the contractual data."),
            "eyebrow": gettext("Operation · Imports"),
            "form": form,
            "submit_label": gettext("Validate CSV"),
            "title": gettext_lazy("Import contracts"),
            "columns": import_column_guidance(),
        },
    )


@global_capabilities_required(CapabilityCode.CONTRACT_IMPORT_MANAGE, action="import")
def import_template_csv(request: HttpRequest) -> HttpResponse:
    output = io.StringIO()
    writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(TEMPLATE_HEADERS)
    writer.writerow([TEMPLATE_EXAMPLE_ROW[header] for header in TEMPLATE_HEADERS])
    response = HttpResponse("﻿" + output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="contracts-template.csv"'
    return response


def _can_view_contract_imports(user) -> bool:
    return any(
        has_action_capability(user, capability, "read", unit_id="")
        for capability in (
            CapabilityCode.CONTRACT_IMPORT_VIEW,
            CapabilityCode.CONTRACT_IMPORT_MANAGE,
        )
    )


@navigation_read_required("imports")
def import_list(request: HttpRequest) -> HttpResponse:
    can_view_contract_imports = _can_view_contract_imports(request.user)
    can_view_scf_imports = can_view_catalog_imports(request.user)

    query = request.GET.get("q", "").strip()
    import_type = request.GET.get("type", "").strip()
    status = request.GET.get("status", "").strip()
    available_types = {
        value
        for value, allowed in [
            ("contract", can_view_contract_imports),
            ("scf", can_view_scf_imports),
        ]
        if allowed
    }
    if import_type not in {"", *available_types}:
        import_type = ""
    status_labels = {}
    if can_view_contract_imports:
        status_labels.update(ImportStatus.choices)
    if can_view_scf_imports:
        status_labels.update(CatalogImportStatus.choices)
    if can_view_contract_imports and can_view_scf_imports:
        status_labels["PROCESSING"] = gettext("Processing / importing")
    if status not in {"", *status_labels}:
        status = ""

    projections = []
    projection_fields = (
        "id",
        "created_at",
        "original_name",
        "status",
        "summary",
        "uploaded_by_id",
        "import_kind",
        "import_type",
        "import_version",
    )
    if can_view_contract_imports and (
        not filter_values(request.GET, "type", allowed=available_types)
        or "contract" in filter_values(request.GET, "type", allowed=available_types)
    ):
        contract_imports = ImportBatch.objects.all()
        if query:
            contract_imports = contract_imports.filter(
                Q(original_name__icontains=query)
                | Q(uploaded_by__username__icontains=query)
                | Q(uploaded_by__first_name__icontains=query)
                | Q(uploaded_by__last_name__icontains=query)
            )
        if status:
            contract_imports = contract_imports.filter(
                status__in=filter_values(request.GET, "status", allowed=status_labels)
            )
        projections.append(
            contract_imports.annotate(
                import_kind=Value("contract", output_field=CharField()),
                import_type=Value(gettext("Contracts"), output_field=CharField()),
                import_version=Value("", output_field=CharField()),
            )
            .values(*projection_fields)
            .order_by()
        )
    if can_view_scf_imports and (
        not filter_values(request.GET, "type", allowed=available_types)
        or "scf" in filter_values(request.GET, "type", allowed=available_types)
    ):
        scf_imports = SCFCatalogImport.objects.all()
        if query:
            scf_imports = scf_imports.filter(
                Q(original_name__icontains=query)
                | Q(detected_version__icontains=query)
                | Q(uploaded_by__username__icontains=query)
                | Q(uploaded_by__first_name__icontains=query)
                | Q(uploaded_by__last_name__icontains=query)
            )
        if status:
            scf_imports = scf_imports.filter(
                status__in=filter_values(request.GET, "status", allowed=status_labels)
            )
        projections.append(
            scf_imports.annotate(
                import_kind=Value("scf", output_field=CharField()),
                import_type=Value(gettext("SCF catalog"), output_field=CharField()),
                import_version=F("detected_version"),
            )
            .values(*projection_fields)
            .order_by()
        )

    imports = projections[0]
    if len(projections) == 2:
        imports = imports.union(projections[1], all=True)
    page = Paginator(imports.order_by("-created_at"), PAGE_SIZE).get_page(request.GET.get("page"))
    contract_status_labels = dict(ImportStatus.choices)
    scf_status_labels = dict(CatalogImportStatus.choices)
    uploaders = get_user_model().objects.in_bulk({item["uploaded_by_id"] for item in page.object_list})
    for item in page.object_list:
        if item["import_kind"] == "contract":
            row_count = item["summary"].get("rows")
            item["detail_url"] = reverse("management:import-detail", args=[item["id"]])
            item["status_label"] = contract_status_labels[item["status"]]
            item["next_step"] = {
                ImportStatus.UPLOADED: gettext("Waiting for validation"),
                ImportStatus.VALIDATED: gettext("Review validation before applying"),
                ImportStatus.PROCESSING: gettext("Applying validated rows"),
                ImportStatus.COMPLETED: gettext("Consult application results"),
                ImportStatus.FAILED: gettext("Open the validation or application errors"),
            }.get(item["status"])
            item["summary"] = (
                ngettext("{value0} row", "{value0} rows", row_count).format(value0=row_count)
                if row_count is not None
                else "—"
            )
        else:
            control_count = item["summary"].get("controls")
            summary_parts = []
            if item["import_version"]:
                summary_parts.append(f"SCF {item['import_version']}")
            if control_count is not None:
                summary_parts.append(
                    ngettext("{value0} control", "{value0} controls", control_count).format(
                        value0=control_count
                    )
                )
            item["detail_url"] = reverse("management:scf-import-detail", args=[item["id"]])
            item["status_label"] = scf_status_labels[item["status"]]
            item["summary"] = " · ".join(summary_parts) or "—"
        item["type"] = item["import_type"]
        item["uploaded_by"] = person_label(uploaders[item["uploaded_by_id"]])

    type_choices = [
        (value, label)
        for value, label in [("contract", gettext("Contracts")), ("scf", gettext("SCF catalog"))]
        if value in available_types
    ]
    filters = list_filter_context(
        clear_url=reverse("management:import-list"),
        total=page.paginator.count,
        filter_id="import-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("File, version or user"),
            ),
            choice_filter(
                "type",
                gettext("Type"),
                import_type,
                type_choices,
                empty_label=gettext("All types"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                status_labels.items(),
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(type_choices).get(import_type),
            status_labels.get(status),
        ],
    )

    return render(
        request,
        "management/import_list.html",
        {
            "can_import_contracts": has_action_capability(
                request.user,
                CapabilityCode.CONTRACT_IMPORT_MANAGE,
                "import",
                unit_id="",
            ),
            "page": page,
            "query": query,
            "import_type": import_type,
            "status": status,
            **filters,
        },
    )


@global_capabilities_required(
    CapabilityCode.CONTRACT_IMPORT_VIEW,
    CapabilityCode.CONTRACT_IMPORT_MANAGE,
)
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    batch = get_object_or_404(ImportBatch.objects.defer("source_content"), pk=pk)
    if (
        request.headers.get("HX-Request") == "true"
        and batch.status in {"UPLOADED", "PROCESSING"}
        and request.GET.get("poll_status") == batch.status
    ):
        return HttpResponse(status=204)
    selected_row_statuses = filter_values(request.GET, "row_status", allowed=ImportRowStatus.values)
    row_status = selected_row_statuses[0] if selected_row_statuses else ""
    rows = batch.rows.select_related("contract")
    if selected_row_statuses:
        rows = rows.filter(status__in=selected_row_statuses)
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    contract_ids = {row.contract_id for row in page if row.contract_id}
    visible = set(
        scope_queryset(Contract.objects.all(), request.user)
        .filter(pk__in=contract_ids)
        .values_list("pk", flat=True)
    )
    assigned = set(
        ContractAssignment.objects.current()
        .filter(contract_id__in=visible, role=ContractAssignmentRole.MANAGER)
        .values_list("contract_id", flat=True)
    )
    for row in page:
        row.can_open_contract = row.contract_id in visible
        row.pending_manager = (
            row.status == ImportRowStatus.IMPORTED
            and row.can_open_contract
            and row.contract_id not in assigned
        )
        row.can_add_manager = (
            row.pending_manager
            and not row.contract.is_closed
            and has_action_capability(
                request.user, CapabilityCode.CONTRACTS_INSPECT, "create", unit_id=row.contract.unit_id
            )
        )
    return render(
        request,
        "management/import_detail.html",
        {
            "batch": batch,
            "page": page,
            "row_status": row_status,
            "row_status_choices": ImportRowStatus.choices,
            "can_confirm": batch.status == ImportStatus.VALIDATED
            and not batch.summary.get("INVALID")
            and has_action_capability(
                request.user, CapabilityCode.CONTRACT_IMPORT_MANAGE, "import", unit_id=""
            ),
        },
    )


@global_capabilities_required(CapabilityCode.CONTRACT_IMPORT_MANAGE, action="import")
@require_POST
def import_confirm(request: HttpRequest, pk) -> HttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.CONTRACT_IMPORT_MANAGE,
        "import",
        unit_id="",
    ):
        raise PermissionDenied
    batch = get_object_or_404(ImportBatch, pk=pk)
    if batch.status != ImportStatus.VALIDATED or batch.rows.filter(status="INVALID").exists():
        messages.error(request, gettext("The batch is not validated or contains invalid lines."))
    else:
        job = queue_import(batch, request.user, request.request_id)
        messages.success(
            request,
            format_html(
                gettext('Import queued. <a href="{}">Track job</a>.'),
                reverse("management:job-detail", args=[job.pk]),
            ),
        )
    return redirect("management:import-detail", pk=pk)


@navigation_read_required("audit")
def audit_detail(request: HttpRequest, pk: int) -> HttpResponse:
    event = get_object_or_404(AuditEvent.objects.select_related("actor"), pk=pk)
    return render(
        request,
        "management/audit_detail.html",
        {
            "event": event,
            "action_label": event_action_label(event),
            "referral": referral_link(event),
            "object_label": object_label(event.object_type),
            "object_name": object_names([event]).get((event.object_type, event.object_id), ""),
            "changes": event_changes(event),
            # A creation has no earlier state: its values are the record's initial values.
            "is_creation": not event.before and bool(event.after),
            "metadata": metadata_rows(event.metadata),
            "record_url": record_url(event),
            "history_url": f"{reverse('management:audit-list')}?{urlencode({'object': event.object_id, 'type': event.object_type})}"
            if event.object_id
            else "",
        },
    )


AUDIT_SORT_FIELDS = {"date": "occurred_at", "actor": "actor_identifier", "action": "action"}
# ponytail: a record's history beyond 50 records (itself and its children) drops the rest; page it if needed.
MAX_HISTORY_OBJECTS = 50


def filter_audit_events(params) -> tuple:
    """The audit trail filtered as its page filters it; invalid values are dropped, not refused.

    Returns the queryset and the cleaned values: query, source, source choices, dates, object ids,
    object type and the record label. The page and the API share it so they list the same events.
    """
    queryset = AuditEvent.objects.select_related("actor")
    record = ""
    query = params.get("q", "").strip()
    source = params.get("source", "").strip()
    date_from = params.get("date_from", "").strip()
    date_to = params.get("date_to", "").strip()
    source_choices = list(AuditEvent.objects.order_by().values_list("source", "source").distinct())
    if source not in {"", *(value for value, _ in source_choices)}:
        source = ""
    for parameter, value in [("date_from", date_from), ("date_to", date_to)]:
        if value:
            try:
                date.fromisoformat(value)
            except ValueError:
                if parameter == "date_from":
                    date_from = ""
                else:
                    date_to = ""
    # A record's history may add its children (responses, documents...); the type names one record only.
    object_ids = list(
        dict.fromkeys(value.strip()[:64] for value in params.getlist("object") if value.strip())
    )[:MAX_HISTORY_OBJECTS]
    named_type = params.get("type", "").strip()[:100]
    object_type = named_type if len(object_ids) == 1 else ""
    if object_ids:
        queryset = queryset.filter(object_id__in=object_ids)
        if object_type:
            queryset = queryset.filter(object_type=object_type)
        # The first record is the one the link was opened from.
        first = SimpleNamespace(object_type=named_type, object_id=object_ids[0])
        name = (
            object_names([first]).get((named_type, object_ids[0]), object_ids[0])
            if named_type
            else object_ids[0]
        )
        record = f"{object_label(named_type)} {name}" if named_type else name
        if len(object_ids) > 1:
            record += f" +{len(object_ids) - 1}"
    if query:
        matches = (
            Q(action__icontains=query)
            | Q(object_type__icontains=query)
            | Q(object_id__icontains=query)
            | Q(actor_identifier__icontains=query)
            | Q(request_id__icontains=query)
            | named_records(query)
        )
        try:
            record_id = str(UUID(query))
        except ValueError:
            pass
        else:
            matches |= Q(object_id=record_id) | Q(request_id=record_id)
            # A record ID also finds the events of records that point to it (a task's comments,
            # attachments, checklist...); request IDs, the usual pasted UUID, skip that scan.
            # ponytail: scans the snapshots (~+200 ms at 100k events); index the referenced IDs
            # if the trail grows by orders of magnitude.
            if not AuditEvent.objects.filter(request_id=record_id).exists():
                matches |= Q(after__icontains=record_id) | Q(before__icontains=record_id)
        queryset = queryset.filter(matches)
    if source:
        queryset = queryset.filter(
            source__in=filter_values(params, "source", allowed=[value for value, _ in source_choices])
        )
    if date_from:
        queryset = queryset.filter(occurred_at__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(occurred_at__date__lte=date_to)
    cleaned = SimpleNamespace(
        query=query,
        source=source,
        source_choices=source_choices,
        date_from=date_from,
        date_to=date_to,
        object_ids=object_ids,
        object_type=object_type,
        record=record,
    )
    return queryset, cleaned


@navigation_read_required("audit")
def audit_list(request: HttpRequest) -> HttpResponse:
    queryset, cleaned = filter_audit_events(request.GET)
    query, source, source_choices = cleaned.query, cleaned.source, cleaned.source_choices
    date_from, date_to, object_ids = cleaned.date_from, cleaned.date_to, cleaned.object_ids
    object_type, record = cleaned.object_type, cleaned.record
    queryset = apply_sort(queryset, request, AUDIT_SORT_FIELDS)
    page = _page(request, queryset)
    names = object_names(page)
    for event in page:
        event.object_name = names.get((event.object_type, event.object_id), "")
    filters = list_filter_context(
        clear_url=reverse("management:audit-list"),
        total=page.paginator.count,
        filter_id="audit-filters",
        hidden={"type": object_type},
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Action, object, user or request ID"),
            ),
            choice_filter(
                "source",
                gettext("Origin"),
                source,
                source_choices,
                empty_label=gettext("All origins"),
            ),
            date_filter("date_from", gettext("Start date"), date_from),
            date_filter("date_to", gettext("End date"), date_to),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            gettext("record: {value0}").format(value0=record) if object_ids else None,
            gettext("origin: {value0}").format(value0=source) if source else None,
            gettext("from {value0}").format(value0=localized_date(date.fromisoformat(date_from)))
            if date_from
            else None,
            gettext("up to {value0}").format(value0=localized_date(date.fromisoformat(date_to)))
            if date_to
            else None,
        ],
    )
    filters["filter_hidden"] = [("object", value) for value in object_ids] + filters["filter_hidden"]
    return render(
        request,
        "management/audit_list.html",
        {
            "page": page,
            "query": query,
            "source": source,
            "date_from": date_from,
            "date_to": date_to,
            **filters,
        },
    )
