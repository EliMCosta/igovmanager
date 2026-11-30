from __future__ import annotations

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Replace
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.admission import AdmissionLimited, limited_response
from core.list_filters import PAGE_SIZE, filter_values
from core.models import (
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
)
from core.permissions import has_action_capability
from governance.forms import (
    GLPIConnectionForm,
    StyledModelForm,
)
from governance.management_views.common import (
    _error_message,
    _is_valid_uuid,
    global_capabilities_required,
)
from integrations.models import ExternalMapping, GLPIConnection, GLPIWebhookSubscription, SyncState
from integrations.services import request_connection_sync, request_mapping_reconciliation, test_connection


@global_capabilities_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
)
def integration_list(request: HttpRequest) -> HttpResponse:
    # Select one job id per connection in SQL; never deserialize the entire job history.
    sync_jobs = (
        BackgroundJob.objects.filter(job_type="glpi.sync_connection")
        .annotate(
            _connection=Replace(KT("payload__connection_id"), Value("-"), Value(""), output_field=CharField())
        )
        .filter(_connection=Replace(Cast(OuterRef("pk"), CharField()), Value("-"), Value("")))
        .order_by("-created_at", "-pk")
    )
    connections = list(
        GLPIConnection.objects.prefetch_related(
            Prefetch("webhook_subscriptions", queryset=GLPIWebhookSubscription.objects.order_by("item_type"))
        )
        .annotate(latest_sync_job_id=Subquery(sync_jobs.values("pk")[:1]))
        .order_by("name", "pk")
    )
    latest_jobs = BackgroundJob.objects.in_bulk(
        {row.latest_sync_job_id for row in connections if row.latest_sync_job_id}
    )
    poll_parts = []
    has_active_jobs = False
    for connection in connections:
        connection.latest_job = latest_jobs.get(connection.latest_sync_job_id)
        job = connection.latest_job
        if job is not None:
            if job.status in {"PENDING", "RUNNING", "RETRY"}:
                has_active_jobs = True
            poll_parts.append(f"{connection.pk}:{job.pk}:{job.status}:{job.attempts}")
    poll_state = ",".join(poll_parts)
    if (
        request.headers.get("HX-Request") == "true"
        and request.GET.get("poll_state") is not None
        and request.GET.get("poll_state") == poll_state
    ):
        return HttpResponse(status=204)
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
        valid_connections = [
            value for value in filter_values(request.GET, "connection") if _is_valid_uuid(value)
        ]
        conflicts = (
            conflicts.filter(connection_id__in=valid_connections) if valid_connections else conflicts.none()
        )
    conflicts = conflicts.order_by("-updated_at", "pk")
    return render(
        request,
        "management/integration_list.html",
        {
            "connections": connections,
            "has_active_jobs": has_active_jobs,
            "poll_state": poll_state,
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
    if request.method == "POST":
        with transaction.atomic():
            AuditEvent.lock_trail()
            connection = get_object_or_404(GLPIConnection.objects.select_for_update(), pk=pk) if pk else None
            form = GLPIConnectionForm(request.POST, instance=connection)
            if form.is_valid():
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
    else:
        connection = get_object_or_404(GLPIConnection, pk=pk) if pk else None
        form = GLPIConnectionForm(instance=connection)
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


class WebhookSubscriptionForm(StyledModelForm):
    class Meta:
        model = GLPIWebhookSubscription
        fields = ["item_type", "enabled"]
        labels = {
            "item_type": gettext_lazy("Item type"),
            "enabled": gettext_lazy("Enabled"),
        }

    def clean_item_type(self):
        value = self.cleaned_data["item_type"]
        if GLPIWebhookSubscription.objects.filter(
            connection=self.instance.connection, item_type=value
        ).exists():
            raise forms.ValidationError(gettext("A subscription already exists for this item type."))
        return value


@global_capabilities_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, action="create")
def integration_webhook_create(request: HttpRequest, pk) -> HttpResponse:
    if not has_action_capability(
        request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "create", unit_id=""
    ):
        raise PermissionDenied
    context = {
        "title": gettext("Create webhook subscription"),
        "cancel_url": reverse("management:integration-list"),
    }
    template = "management/form.html"
    if request.method == "POST":
        with transaction.atomic():
            AuditEvent.lock_trail()
            connection = get_object_or_404(GLPIConnection.objects.select_for_update(), pk=pk)
            form = WebhookSubscriptionForm(
                request.POST, instance=GLPIWebhookSubscription(connection=connection)
            )
            if form.is_valid():
                item = form.save()
                AuditEvent.append(
                    action="GLPI_WEBHOOK_SUBSCRIPTION_CREATED",
                    actor=request.user,
                    object_type=item._meta.label_lower,
                    object_id=str(item.pk),
                    metadata={"connection": str(connection.pk), "item_type": item.item_type},
                )
                context.update(
                    subscription=item,
                    webhook_url=reverse(
                        "integrations:glpi-subscription-webhook", args=[connection.pk, item.pk]
                    ),
                )
                template = "management/integration_webhook_created.html"
    else:
        connection = get_object_or_404(GLPIConnection, pk=pk)
        form = WebhookSubscriptionForm(instance=GLPIWebhookSubscription(connection=connection))
    context["form"] = form
    response = render(request, template, context)
    response["Cache-Control"] = "private, no-store"
    return response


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
