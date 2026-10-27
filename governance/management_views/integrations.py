from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import (
    Q,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.admission import AdmissionLimited, limited_response
from core.list_filters import PAGE_SIZE, filter_values
from core.models import (
    BackgroundJob,
    CapabilityCode,
)
from core.permissions import has_action_capability
from governance.forms import (
    GLPIConnectionForm,
)
from governance.management_views.common import (
    _error_message,
    global_capabilities_required,
)
from integrations.models import ExternalMapping, GLPIConnection, SyncState
from integrations.services import request_connection_sync, request_mapping_reconciliation, test_connection


@global_capabilities_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
)
def integration_list(request: HttpRequest) -> HttpResponse:
    connections = list(GLPIConnection.objects.all())
    latest_by_connection = {}
    connection_ids = {str(connection.pk) for connection in connections}
    if connection_ids:
        sync_jobs = BackgroundJob.objects.filter(job_type="glpi.sync_connection").order_by("-created_at")
        for job in sync_jobs.iterator(chunk_size=200):
            connection_id = str(job.payload.get("connection_id", "")) if isinstance(job.payload, dict) else ""
            if connection_id in connection_ids and connection_id not in latest_by_connection:
                latest_by_connection[connection_id] = job
                if len(latest_by_connection) == len(connection_ids):
                    break
    for connection in connections:
        connection.latest_job = latest_by_connection.get(str(connection.pk))
    can_view_synced_data = has_action_capability(
        request.user, CapabilityCode.SYNCED_DATA_VIEW, "read", unit_id=""
    )
    can_reconcile_synced_data = has_action_capability(
        request.user, CapabilityCode.SYNCED_DATA_MANAGE, "execute", unit_id=""
    )
    conflicts = ExternalMapping.objects.none()
    if can_view_synced_data:
        conflicts = ExternalMapping.objects.filter(state=SyncState.CONFLICT).select_related("connection")
    query = request.GET.get("q", "").strip()
    connection_filter = request.GET.get("connection", "").strip()
    if query:
        conflicts = conflicts.filter(
            Q(external_id__icontains=query)
            | Q(external_type__icontains=query)
            | Q(connection__name__icontains=query)
        )
    if connection_filter:
        conflicts = conflicts.filter(connection_id__in=filter_values(request.GET, "connection"))
    return render(
        request,
        "management/integration_list.html",
        {
            "connections": connections,
            "conflict_page": Paginator(conflicts, PAGE_SIZE).get_page(request.GET.get("page")),
            "query": query,
            "connection_filter": connection_filter,
            "can_view_synced_data": can_view_synced_data,
            "can_reconcile_synced_data": can_reconcile_synced_data,
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
def integration_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not has_action_capability(
        request.user,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
        action,
        unit_id="",
    ):
        raise PermissionDenied
    connection = get_object_or_404(GLPIConnection, pk=pk) if pk else None
    form = GLPIConnectionForm(request.POST or None, instance=connection)
    if request.method == "POST" and form.is_valid():
        if not has_action_capability(
            request.user,
            CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
            "update" if connection else "create",
            unit_id="",
        ):
            raise PermissionDenied
        form.save()
        messages.success(request, gettext("GLPI connection saved."))
        return redirect("management:integration-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("GLPI connection"),
            "description": gettext("Select the version and report the credentials required by GLPI APIs."),
            "form_kind": "glpi",
            "form_version": request.POST.get("version") or (connection.version if connection else "11"),
            "cancel_url": reverse("management:integration-list"),
        },
    )


@global_capabilities_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    action="execute",
)
@require_POST
def integration_test(request: HttpRequest, pk) -> HttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
        "execute",
        unit_id="",
    ):
        raise PermissionDenied
    connection = get_object_or_404(GLPIConnection, pk=pk)
    try:
        test_connection(connection, actor=request.user)
    except AdmissionLimited as exc:
        return limited_response(request, exc, "management:integration-list")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Successfully validated connection and authentication."))
    return redirect("management:integration-list")


@global_capabilities_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    action="execute",
)
@require_POST
def integration_sync(request: HttpRequest, pk) -> HttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
        "execute",
        unit_id="",
    ):
        raise PermissionDenied
    connection = get_object_or_404(GLPIConnection, pk=pk)
    try:
        job = request_connection_sync(connection, request_id=request.request_id)
    except AdmissionLimited as exc:
        return limited_response(request, exc, "management:integration-list")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("management:integration-list")
    messages.success(
        request,
        format_html(
            gettext('Synchronization queued. <a href="{}">Track job</a>.'),
            reverse("management:job-detail", args=[job.pk]),
        ),
    )
    return redirect("management:integration-list")


@global_capabilities_required(CapabilityCode.SYNCED_DATA_VIEW)
def integration_mapping_detail(request: HttpRequest, pk) -> HttpResponse:
    mapping = get_object_or_404(ExternalMapping.objects.select_related("connection"), pk=pk)
    conflict = mapping.conflict if isinstance(mapping.conflict, dict) else {}
    local = conflict.get("local") if isinstance(conflict.get("local"), dict) else {}
    external = conflict.get("external") if isinstance(conflict.get("external"), dict) else {}
    comparison = [
        {
            "field": key,
            "local": local.get(key),
            "external": external.get(key),
            "different": local.get(key) != external.get(key),
        }
        for key in sorted(set(local) | set(external))
    ]
    return render(
        request,
        "management/integration_mapping_detail.html",
        {
            "mapping": mapping,
            "comparison": comparison,
            "can_reconcile_synced_data": has_action_capability(
                request.user, CapabilityCode.SYNCED_DATA_MANAGE, "execute", unit_id=""
            ),
        },
    )


@global_capabilities_required(CapabilityCode.SYNCED_DATA_MANAGE, action="execute")
@require_POST
def integration_reconcile(request: HttpRequest, pk, choice: str) -> HttpResponse:
    if not has_action_capability(
        request.user,
        CapabilityCode.SYNCED_DATA_MANAGE,
        "execute",
        unit_id="",
    ):
        raise PermissionDenied
    mapping = get_object_or_404(
        ExternalMapping.objects.select_related("connection"), pk=pk, state=SyncState.CONFLICT
    )
    if choice not in {"local", "external"}:
        raise Http404
    if request.POST.get("confirm") != "yes":
        messages.error(request, gettext("Mark the explicit confirmation before reconciling the conflict."))
        return redirect("management:integration-mapping-detail", pk=pk)
    try:
        job = request_mapping_reconciliation(mapping, choice=choice)
    except AdmissionLimited as exc:
        return limited_response(request, exc, reverse("management:integration-mapping-detail", args=[pk]))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("management:integration-mapping-detail", pk=pk)
    messages.success(
        request,
        format_html(
            gettext('Reconciliation queued. <a href="{}">Track job</a>.'),
            reverse("management:job-detail", args=[job.pk]),
        ),
    )
    return redirect("management:integration-mapping-detail", pk=pk)
