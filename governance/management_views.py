from __future__ import annotations

import csv
import re
from datetime import timedelta
from functools import wraps
from uuid import UUID

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, Count, F, Prefetch, Q, Value
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from compliance.models import CatalogImportStatus, SCFCatalogImport, SCFCatalogRelease
from compliance.permissions import can_import_catalog
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
    JobStatus,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
    UserIdentitySource,
)
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    capabilities_for_user,
    globally_scoped,
    has_role,
    is_access_administrator,
    permitted_unit_ids,
    scope_queryset,
)
from governance.forms import (
    AccessRoleForm,
    ChangeAssessmentForm,
    ContinuityExerciseCompletionForm,
    ContinuityExerciseForm,
    ContinuityPlanForm,
    ContractAssignmentForm,
    ContractForm,
    ContractInstrumentForm,
    ContractObligationForm,
    ContractPerformanceReviewForm,
    FinancialEntryForm,
    GLPIConnectionForm,
    GovernanceBodyForm,
    GovernanceDecisionForm,
    GovernanceObjectiveForm,
    GovernanceProfileForm,
    GovernanceRiskForm,
    ImportUploadForm,
    IndicatorMeasurementForm,
    InstitutionalPageForm,
    ITProcessForm,
    NormativeInstrumentForm,
    NormativeRevisionForm,
    OrganizationUnitForm,
    PerformanceIndicatorForm,
    PublicationDraftForm,
    ReferenceValueForm,
    ResponsibleForm,
    ReviewerAssignmentForm,
    RoleAssignmentForm,
    ServiceForm,
    SupplierActionCompletionForm,
    SupplierEvaluationForm,
    SupplierForm,
    TopologyEdgeForm,
    TopologyNodeScopeForm,
    WorkflowReasonForm,
    WorkflowReassignForm,
)
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractPerformanceReview,
    DecisionStatus,
    EvaluationState,
    ExportFormat,
    ExportRequest,
    ExportStatus,
    GovernanceBody,
    GovernanceDecision,
    GovernanceObjective,
    GovernanceRisk,
    GovernanceSettings,
    ImportBatch,
    ImportRowStatus,
    ImportStatus,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    NodeKind,
    NormativeInstrument,
    NormativeKind,
    NormativeRevision,
    NormativeRevisionState,
    NormativeSourceKind,
    ObjectiveStatus,
    PerformanceIndicator,
    Publication,
    PublicationResource,
    PublicationState,
    ReferenceValue,
    RiskStatus,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.contracts import scoped_suppliers
from governance.services.dashboard import build_management_dashboard, build_personal_tasks, rasci_gap_count
from governance.services.imports import create_import_upload
from governance.services.normatives import (
    approve_revision,
    inspect_normative_pdf,
    reassign_revision,
    return_revision,
    revoke_revision,
    submit_revision,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    complete_supplier_action,
    decide_change,
    reassign_change,
    reassign_continuity_plan,
    reassign_contract_review,
    reassign_measurement,
    reassign_supplier_evaluation,
    retire_continuity_plan,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.publication import (
    approve,
    prepare_draft,
    publication_unit_id,
    reassign_publication,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.review_support import reviewer_queryset
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    process_services,
    scoped_topology_nodes,
)
from integrations.glpi import client_for, close_client
from integrations.models import ExternalMapping, GLPIConnection, SyncDirection, SyncState
from integrations.sync import SYNC_RESOURCES


def _error_message(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return "; ".join(message for messages_list in exc.message_dict.values() for message in messages_list)
    return "; ".join(exc.messages)


def _form_error_message(form) -> str:
    return "; ".join(str(message) for messages_list in form.errors.values() for message in messages_list)


def _posted_reviewer(request, *, roles, unit_id=None, exclude_user_ids=()):
    form = ReviewerAssignmentForm(
        request.POST,
        reviewer_queryset=reviewer_queryset(
            roles=roles,
            unit_id=unit_id,
            exclude_user_ids=exclude_user_ids,
        ),
    )
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reviewer"]


def _posted_reason(request) -> str:
    form = WorkflowReasonForm(request.POST)
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reason"]


def _posted_reassignment(request, *, roles, unit_id=None, exclude_user_ids=()):
    form = WorkflowReassignForm(
        request.POST,
        reviewer_queryset=reviewer_queryset(
            roles=roles,
            unit_id=unit_id,
            exclude_user_ids=exclude_user_ids,
        ),
    )
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reviewer"], form.cleaned_data["reason"]


def _workflow_actions(
    user,
    *,
    state,
    reviewer,
    review_state,
    roles,
    unit_id=None,
    can_edit=False,
    can_submit=False,
    exclude_user_ids=(),
):
    scope = str(unit_id) if unit_id else ""
    can_decide = bool(
        state == review_state
        and reviewer
        and reviewer.pk == user.pk
        and has_role(user, *roles, unit_id=scope)
    )
    can_reassign = bool(state == review_state and has_role(user, Role.ADMIN, unit_id=scope))
    choices = reviewer_queryset(
        roles=roles,
        unit_id=unit_id,
        exclude_user_ids=exclude_user_ids,
    )
    return {
        "is_in_review": state == review_state,
        "can_edit": can_edit,
        "can_submit": can_submit,
        "can_decide": can_decide,
        "can_reassign": can_reassign,
        "reviewer": reviewer,
        "reviewer_choices": choices,
    }


def roles_required(*roles: str):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            required = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
            if not has_role(request.user, *required):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def global_roles_required(*roles: str):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            required = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
            if not has_role(request.user, *required, unit_id=""):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def _page(request: HttpRequest, queryset, per_page: int = 30):
    return Paginator(queryset, per_page).get_page(request.GET.get("page"))


def _limit_form_units(form, user, *roles: str) -> None:
    write_roles = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
    if "unit" not in form.fields or globally_scoped(user, write_roles):
        return
    form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
        id__in=permitted_unit_ids(user, write_roles)
    )


def _check_unit(user, unit_id, *roles: str) -> None:
    required = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
    if not has_role(user, *required, unit_id=str(unit_id)):
        raise PermissionDenied


@login_required
def dashboard(request: HttpRequest) -> HttpResponse:
    context = build_management_dashboard(request.user, request.GET.get("unit", ""))
    return render(request, "management/dashboard.html", context)


@login_required
def task_list(request: HttpRequest) -> HttpResponse:
    context = build_personal_tasks(
        request.user,
        request.GET.get("unit", ""),
        request.GET.get("domain", ""),
        request.GET.get("group", ""),
    )
    page = _page(request, context.pop("tasks"))
    context["page"] = page
    context["page_groups"] = [
        {
            **group,
            "items": [item for item in page.object_list if item["group"] == group["key"]],
        }
        for group in context["task_groups"]
    ]
    return render(request, "management/task_list.html", context)


@login_required
def notification_list(request: HttpRequest) -> HttpResponse:
    notifications = Notification.objects.filter(recipient=request.user)
    return render(
        request,
        "management/notification_list.html",
        {"page": _page(request, notifications)},
    )


@login_required
@require_POST
def notification_read(request: HttpRequest, pk) -> HttpResponse:
    notification = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not notification.read_at:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at", "updated_at"])
    return redirect(notification.link or "management:notification-list")


def _can_view_job(user, job: BackgroundJob) -> bool:
    if has_role(user, CapabilityCode.JOBS_VIEW, unit_id=""):
        return True
    payload = job.payload if isinstance(job.payload, dict) else {}
    integration_job_identifier = {
        "glpi.sync_connection": "connection_id",
        "glpi.reconcile_mapping": "mapping_id",
    }.get(job.job_type)
    if integration_job_identifier and payload.get(integration_job_identifier):
        return has_role(
            user,
            CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
            CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
            unit_id="",
        )
    if export_id := payload.get("export_id"):
        return ExportRequest.objects.filter(pk=export_id, requested_by=user).exists()
    if batch_id := payload.get("batch_id"):
        return (
            ImportBatch.objects.filter(pk=batch_id, uploaded_by=user).exists()
            or SCFCatalogImport.objects.filter(pk=batch_id, uploaded_by=user).exists()
        )
    if notification_id := payload.get("notification_id"):
        return Notification.objects.filter(pk=notification_id, recipient=user).exists()
    return False


_SENSITIVE_JOB_KEYS = {
    "access_token",
    "api_key",
    "app_token",
    "authorization",
    "client_secret",
    "credential",
    "oauth_password",
    "password",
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
        return "[protegido]"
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
    value = job.last_error or ""
    value = re.sub(
        r"(?i)\b(bearer|user_token|session-token)\s+[A-Za-z0-9._~+/=-]+",
        r"\1 [protegido]",
        value,
    )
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
                    value = value.replace(secret, "[protegido]")
    return value


def _job_links(job: BackgroundJob) -> list[dict[str, str]]:
    payload = job.payload if isinstance(job.payload, dict) else {}
    links = []
    if export_id := payload.get("export_id"):
        links.append({"label": "Exportação", "url": reverse("management:export-detail", args=[export_id])})
    if batch_id := payload.get("batch_id"):
        if ImportBatch.objects.filter(pk=batch_id).exists():
            links.append({"label": "Importação", "url": reverse("management:import-detail", args=[batch_id])})
        elif SCFCatalogImport.objects.filter(pk=batch_id).exists():
            links.append(
                {"label": "Importação SCF", "url": reverse("management:scf-import-detail", args=[batch_id])}
            )
    if payload.get("connection_id"):
        links.append({"label": "Integração GLPI", "url": reverse("management:integration-list")})
    if mapping_id := payload.get("mapping_id"):
        links.append(
            {
                "label": "Conflito GLPI",
                "url": reverse("management:integration-mapping-detail", args=[mapping_id]),
            }
        )
    if notification_id := payload.get("notification_id"):
        notification = Notification.objects.filter(pk=notification_id).first()
        if notification and notification.link:
            links.append({"label": notification.title, "url": notification.link})
    return links


@global_roles_required(CapabilityCode.JOBS_VIEW)
def job_list(request: HttpRequest) -> HttpResponse:
    queryset = BackgroundJob.objects.all().order_by("-created_at")
    query = request.GET.get("q", "").strip()
    selected_status = request.GET.get("status", "").strip()
    if query:
        queryset = queryset.filter(Q(job_type__icontains=query) | Q(unique_key__icontains=query))
    if selected_status in JobStatus.values:
        queryset = queryset.filter(status=selected_status)
    page = Paginator(queryset, 30).get_page(request.GET.get("page"))
    connections_by_id = GLPIConnection.objects.in_bulk(
        connection_id
        for job in page
        if (connection_id := _job_connection_id(job)) is not None
    )
    for job in page:
        job.sanitized_error = _sanitize_job_error(job, connections_by_id=connections_by_id)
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
    return render(
        request,
        "management/job_detail.html",
        {
            "job": job,
            "sanitized_payload": _sanitize_job_value(job.payload),
            "sanitized_result": _sanitize_job_value(job.result),
            "sanitized_error": _sanitize_job_error(job),
            "job_links": _job_links(job),
            "can_retry": job.status == JobStatus.DEAD
            and has_role(request.user, CapabilityCode.JOBS_RETRY, unit_id=""),
        },
    )


@global_roles_required(CapabilityCode.JOBS_RETRY)
@require_POST
def job_retry(request: HttpRequest, pk) -> HttpResponse:
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "Informe a justificativa para repetir o trabalho.")
        return redirect("management:job-detail", pk=pk)
    with transaction.atomic():
        job = get_object_or_404(BackgroundJob.objects.select_for_update(), pk=pk, status=JobStatus.DEAD)
        job.status = JobStatus.RETRY
        job.attempts = 0
        job.run_at = timezone.now()
        job.locked_at = None
        job.locked_by = ""
        job.finished_at = None
        job.save(
            update_fields=[
                "status",
                "attempts",
                "run_at",
                "locked_at",
                "locked_by",
                "finished_at",
                "updated_at",
            ]
        )
        AuditEvent.append(
            action="BACKGROUND_JOB_RETRY",
            object_type="core.backgroundjob",
            object_id=str(job.pk),
            actor=request.user,
            request_id=request.request_id,
            metadata={"job_type": job.job_type, "reason": reason},
        )
    messages.success(request, "Trabalho devolvido à fila.")
    return redirect("management:job-detail", pk=pk)


@login_required
def service_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(Service.objects.select_related("unit", "owner"), request.user)
    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(Q(name__icontains=query) | Q(description__icontains=query))
    return render(request, "management/service_list.html", {"page": _page(request, queryset), "query": query})


@roles_required(CapabilityCode.SERVICES_MANAGE)
def service_create(request: HttpRequest) -> HttpResponse:
    form = ServiceForm(request.POST or None)
    _limit_form_units(form, request.user, CapabilityCode.SERVICES_MANAGE)
    if request.method == "POST" and form.is_valid():
        service = form.save()
        messages.success(request, "Serviço criado.")
        return redirect("management:service-detail", pk=service.pk)
    return render(request, "management/form.html", {"form": form, "title": "Novo serviço"})


@login_required
def service_detail(request: HttpRequest, pk) -> HttpResponse:
    service = get_object_or_404(
        scope_queryset(Service.objects.select_related("unit", "owner"), request.user), pk=pk
    )
    visible_nodes = scoped_topology_nodes(request.user)
    processes = impacted_it_processes(service.topology_node, visible_nodes=visible_nodes)
    return render(
        request,
        "management/service_detail.html",
        {"service": service, "processes": processes},
    )


@roles_required(CapabilityCode.SERVICES_MANAGE)
def service_edit(request: HttpRequest, pk) -> HttpResponse:
    service = get_object_or_404(Service, pk=pk)
    _check_unit(request.user, service.unit_id, CapabilityCode.SERVICES_MANAGE)
    form = ServiceForm(request.POST or None, instance=service)
    _limit_form_units(form, request.user, CapabilityCode.SERVICES_MANAGE)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Serviço atualizado.")
        return redirect("management:service-detail", pk=service.pk)
    return render(request, "management/form.html", {"form": form, "title": f"Editar {service.name}"})


def _process_form(request: HttpRequest, instance: ITProcess | None = None) -> ITProcessForm:
    role_scope = (CapabilityCode.PROCESSES_MANAGE,)
    writable_services = scope_queryset(Service.objects.all(), request.user, roles=role_scope)
    writable_processes = scope_queryset(ITProcess.objects.all(), request.user, roles=role_scope)
    form = ITProcessForm(
        request.POST or None,
        instance=instance,
        services_queryset=writable_services,
        processes_queryset=writable_processes,
    )
    _limit_form_units(form, request.user, CapabilityCode.PROCESSES_MANAGE)
    return form


@login_required
def process_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(
        ITProcess.objects.select_related("unit", "owner", "category", "parent"),
        request.user,
    )
    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(purpose__icontains=query)
        )
    return render(
        request,
        "management/process_list.html",
        {"page": _page(request, queryset), "query": query},
    )


@roles_required(CapabilityCode.PROCESSES_MANAGE)
def process_create(request: HttpRequest) -> HttpResponse:
    form = _process_form(request)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            process = form.save()
        messages.success(request, "Processo criado.")
        return redirect("management:process-detail", pk=process.pk)
    return render(request, "management/form.html", {"form": form, "title": "Novo processo"})


@login_required
def process_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_objectives = scope_queryset(GovernanceObjective.objects.all(), request.user)
    visible_risks = scope_queryset(GovernanceRisk.objects.all(), request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    visible_plans = scope_queryset(ContinuityPlan.objects.all(), request.user)
    process = get_object_or_404(
        scope_queryset(
            ITProcess.objects.select_related("unit", "owner", "category", "parent").prefetch_related(
                Prefetch("subprocesses", queryset=visible_processes),
                Prefetch("governance_objectives", queryset=visible_objectives),
                Prefetch("risks", queryset=visible_risks),
                Prefetch("indicators", queryset=visible_indicators),
                Prefetch("continuity_plans", queryset=visible_plans),
            ),
            request.user,
        ),
        pk=pk,
    )
    visible_services = scope_queryset(Service.objects.all(), request.user)
    return render(
        request,
        "management/process_detail.html",
        {"process": process, "services": process_services(process, visible_services)},
    )


@roles_required(CapabilityCode.PROCESSES_MANAGE)
def process_edit(request: HttpRequest, pk) -> HttpResponse:
    process = get_object_or_404(ITProcess, pk=pk)
    _check_unit(request.user, process.unit_id, CapabilityCode.PROCESSES_MANAGE)
    form = _process_form(request, process)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
        messages.success(request, "Processo atualizado.")
        return redirect("management:process-detail", pk=process.pk)
    return render(
        request,
        "management/form.html",
        {"form": form, "title": f"Editar {process.name}"},
    )


@login_required
def page_list(request: HttpRequest) -> HttpResponse:
    if not (
        has_role(request.user, CapabilityCode.PAGES_MANAGE, unit_id="")
        or has_role(request.user, CapabilityCode.PUBLICATIONS_REVIEW, unit_id="")
        or has_role(request.user, Role.AUDITOR, unit_id="")
    ):
        raise PermissionDenied
    page = _page(request, InstitutionalPage.objects.all())
    return render(
        request,
        "management/page_list.html",
        {"pages": page, "page": page},
    )


@login_required
def page_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if not has_role(request.user, CapabilityCode.PAGES_MANAGE, unit_id=""):
        raise PermissionDenied
    page = get_object_or_404(InstitutionalPage, pk=pk) if pk else None
    form = InstitutionalPageForm(request.POST or None, instance=page)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Página institucional salva.")
        return redirect("management:page-list")
    return render(request, "management/form.html", {"form": form, "title": "Página institucional"})


@login_required
def supplier_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_suppliers(request.user)
    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(
            Q(legal_name__icontains=query) | Q(trade_name__icontains=query) | Q(cnpj__icontains=query)
        )
    return render(
        request, "management/supplier_list.html", {"page": _page(request, queryset), "query": query}
    )


@global_roles_required(CapabilityCode.SUPPLIERS_MANAGE)
def supplier_create(request: HttpRequest) -> HttpResponse:
    form = SupplierForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        supplier = form.save()
        messages.success(request, "Fornecedor criado.")
        return redirect("management:supplier-detail", pk=supplier.pk)
    return render(request, "management/form.html", {"form": form, "title": "Novo fornecedor"})


@login_required
def supplier_detail(request: HttpRequest, pk) -> HttpResponse:
    supplier = get_object_or_404(scoped_suppliers(request.user).prefetch_related("evaluations"), pk=pk)
    contracts = scope_queryset(supplier.contracts.select_related("unit"), request.user)
    evaluations = scope_queryset(supplier.evaluations.select_related("unit", "evaluator"), request.user)
    return render(
        request,
        "management/supplier_detail.html",
        {"supplier": supplier, "contracts": contracts, "evaluations": evaluations},
    )


@global_roles_required(CapabilityCode.SUPPLIERS_MANAGE)
def supplier_edit(request: HttpRequest, pk) -> HttpResponse:
    supplier = get_object_or_404(Supplier, pk=pk)
    form = SupplierForm(request.POST or None, instance=supplier)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Fornecedor atualizado.")
        return redirect("management:supplier-detail", pk=supplier.pk)
    return render(request, "management/form.html", {"form": form, "title": f"Editar {supplier.legal_name}"})


@login_required
def contract_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(
        Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"), request.user
    )
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    horizon = request.GET.get("horizon", "").strip()
    if query:
        queryset = queryset.filter(
            Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)
        )
    if state:
        queryset = [item for item in queryset if item.renewal_state == state]
    elif horizon in {"90", "180", "365"}:
        queryset = queryset.filter(
            current_end_date__gte=timezone.localdate(),
            current_end_date__lte=timezone.localdate() + timedelta(days=int(horizon)),
        )
    return render(
        request,
        "management/contract_list.html",
        {
            "page": _page(request, queryset),
            "query": query,
            "state": state,
            "horizon": horizon,
        },
    )


@login_required
@require_POST
def export_create(request: HttpRequest, format: str) -> HttpResponse:
    if format not in ExportFormat.values:
        raise Http404
    with transaction.atomic():
        export = ExportRequest.objects.create(requested_by=request.user, format=format)
        job, _ = BackgroundJob.enqueue(
            "export.generate",
            {"export_id": str(export.pk)},
            unique_key=f"export:{export.pk}",
            priority=60,
        )
    messages.success(
        request,
        format_html(
            'Exportação colocada na fila. <a href="{}">Acompanhar trabalho</a>.',
            reverse("management:job-detail", args=[job.pk]),
        ),
    )
    return redirect("management:export-detail", pk=export.pk)


@login_required
def export_list(request: HttpRequest) -> HttpResponse:
    queryset = ExportRequest.objects.select_related("requested_by").order_by("-created_at")
    if not has_role(request.user, CapabilityCode.AUDIT_VIEW, unit_id=""):
        queryset = queryset.filter(requested_by=request.user)
    query = request.GET.get("q", "").strip()
    selected_status = request.GET.get("status", "").strip()
    selected_format = request.GET.get("format", "").strip()
    if query:
        queryset = queryset.filter(
            Q(filename__icontains=query)
            | Q(requested_by__username__icontains=query)
            | Q(requested_by__first_name__icontains=query)
            | Q(requested_by__last_name__icontains=query)
        )
    if selected_status in ExportStatus.values:
        queryset = queryset.filter(status=selected_status)
    if selected_format in ExportFormat.values:
        queryset = queryset.filter(format=selected_format)
    return render(
        request,
        "management/export_list.html",
        {
            "page": Paginator(queryset, 30).get_page(request.GET.get("page")),
            "query": query,
            "selected_status": selected_status,
            "selected_format": selected_format,
            "status_choices": ExportStatus.choices,
            "format_choices": ExportFormat.choices,
        },
    )


@login_required
def export_detail(request: HttpRequest, pk) -> HttpResponse:
    export = get_object_or_404(ExportRequest, pk=pk)
    if export.requested_by_id != request.user.pk and not has_role(
        request.user, CapabilityCode.AUDIT_VIEW, unit_id=""
    ):
        raise PermissionDenied
    return render(request, "management/export_detail.html", {"export": export})


@login_required
def export_download(request: HttpRequest, pk) -> HttpResponse:
    export = get_object_or_404(ExportRequest, pk=pk)
    if export.requested_by_id != request.user.pk and not has_role(
        request.user, CapabilityCode.AUDIT_VIEW, unit_id=""
    ):
        raise PermissionDenied
    if export.status != ExportStatus.READY or not export.content:
        raise Http404
    if export.expires_at and export.expires_at < timezone.now():
        return HttpResponse("Exportação expirada.", status=410)
    export.downloaded_at = timezone.now()
    export.save(update_fields=["downloaded_at", "updated_at"])
    response = HttpResponse(bytes(export.content), content_type=export.content_type)
    response["Content-Disposition"] = f'attachment; filename="{export.filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


@roles_required(CapabilityCode.CONTRACTS_MANAGE)
def contract_create(request: HttpRequest) -> HttpResponse:
    form = ContractForm(request.POST or None)
    _limit_form_units(form, request.user, CapabilityCode.CONTRACTS_MANAGE)
    if request.method == "POST" and form.is_valid():
        contract = form.save()
        messages.success(request, "Contrato criado.")
        return redirect("management:contract-detail", pk=contract.pk)
    return render(request, "management/form.html", {"form": form, "title": "Novo contrato"})


@login_required
def contract_detail(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(
        scope_queryset(
            Contract.objects.select_related("supplier", "unit").prefetch_related(
                "assignments",
                "instruments",
                "financial_entries",
                "obligations",
                "indicators",
                "performance_reviews__prepared_by",
                "performance_reviews__reviewer",
                "performance_reviews__submitted_by",
                "performance_reviews__returned_by",
                "performance_reviews__approved_by",
                "performance_reviews__measurements",
            ),
            request.user,
        ),
        pk=pk,
    )
    performance_reviews = list(contract.performance_reviews.all())
    can_write_review = has_role(
        request.user,
        *CONTRACT_WRITE_ROLES,
        unit_id=str(contract.unit_id),
    )
    for review in performance_reviews:
        review.workflow = _workflow_actions(
            request.user,
            state=review.state,
            reviewer=review.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=contract.unit_id,
            can_edit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == request.user.pk
                and can_write_review
            ),
            can_submit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == request.user.pk
                and can_write_review
            ),
            exclude_user_ids={review.prepared_by_id},
        )
    return render(
        request,
        "management/contract_detail.html",
        {
            "contract": contract,
            "performance_reviews": performance_reviews,
            "quality_issues": contract.quality_issues(),
        },
    )


@roles_required(CapabilityCode.CONTRACTS_MANAGE)
def contract_edit(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, CapabilityCode.CONTRACTS_MANAGE)
    form = ContractForm(request.POST or None, instance=contract)
    _limit_form_units(form, request.user, CapabilityCode.CONTRACTS_MANAGE)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Contrato atualizado.")
        return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request, "management/form.html", {"form": form, "title": f"Editar {contract.display_number}"}
    )


def _contract_child(request, pk, form_class, success_message: str):
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, CapabilityCode.CONTRACTS_INSPECT)
    form = form_class(request.POST or None)
    if request.method == "POST" and form.is_valid():
        child = form.save(commit=False)
        child.contract = contract
        child.full_clean()
        child.save()
        messages.success(request, success_message)
        return redirect("management:contract-detail", pk=contract.pk)
    return render(request, "management/form.html", {"form": form, "title": success_message})


@roles_required(CapabilityCode.CONTRACTS_INSPECT)
def instrument_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractInstrumentForm, "Instrumento adicionado")


@roles_required(CapabilityCode.CONTRACTS_INSPECT)
def assignment_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractAssignmentForm, "Responsável adicionado")


@roles_required(CapabilityCode.CONTRACTS_INSPECT)
def financial_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, FinancialEntryForm, "Lançamento adicionado")


@roles_required(CapabilityCode.CONTRACTS_INSPECT)
def obligation_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractObligationForm, "Obrigação adicionada")


CONTRACT_WRITE_ROLES = (CapabilityCode.CONTRACTS_INSPECT,)
CONTRACT_REVIEW_ROLES = (CapabilityCode.CONTRACTS_INSPECT_REVIEW,)


@roles_required(*CONTRACT_WRITE_ROLES)
def contract_review_edit(request: HttpRequest, pk, review_pk=None) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, *CONTRACT_WRITE_ROLES)
    review = (
        get_object_or_404(ContractPerformanceReview, pk=review_pk, contract=contract) if review_pk else None
    )
    if review:
        if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente fiscalizações editáveis podem ser alteradas.")
        if review.prepared_by_id != request.user.pk:
            raise PermissionDenied("Somente quem preparou a fiscalização pode alterá-la.")
    form = ContractPerformanceReviewForm(request.POST or None, instance=review)
    form.fields["measurements"].queryset = IndicatorMeasurement.objects.filter(
        indicator__contract=contract,
        state=MeasurementState.APPROVED,
    ).select_related("indicator")
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.contract = contract
        if review is None:
            item.prepared_by = request.user
        item.full_clean()
        item.save()
        form.save_m2m()
        messages.success(request, "Fiscalização contratual salva como rascunho.")
        return redirect("management:contract-detail", pk=contract.pk)
    return render(request, "management/form.html", {"form": form, "title": "Fiscalização mensal"})


@roles_required(*CONTRACT_WRITE_ROLES)
@require_POST
def contract_review_submit(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_unit(request.user, review.contract.unit_id, *CONTRACT_WRITE_ROLES)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        submit_contract_review(review, request.user, reviewer)
        messages.success(request, "Fiscalização enviada ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:contract-detail", pk=review.contract_id)


@roles_required(*CONTRACT_REVIEW_ROLES)
@require_POST
def contract_review_return(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_unit(request.user, review.contract.unit_id, *CONTRACT_REVIEW_ROLES)
    try:
        return_contract_review(review, request.user, reason=_posted_reason(request))
        messages.success(request, "Fiscalização devolvida para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:contract-detail", pk=review.contract_id)


@roles_required(*CONTRACT_REVIEW_ROLES)
@require_POST
def contract_review_approve(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_unit(request.user, review.contract.unit_id, *CONTRACT_REVIEW_ROLES)
    try:
        approve_contract_review(review, request.user)
        messages.success(request, "Fiscalização aprovada e memória de cálculo congelada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:contract-detail", pk=review.contract_id)


@roles_required(Role.ADMIN)
@require_POST
def contract_review_reassign(request: HttpRequest, pk) -> HttpResponse:
    review = get_object_or_404(ContractPerformanceReview.objects.select_related("contract"), pk=pk)
    _check_unit(request.user, review.contract.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=review.contract.unit_id,
            exclude_user_ids={review.prepared_by_id},
        )
        reassign_contract_review(review, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da fiscalização alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:contract-detail", pk=review.contract_id)


GOVERNANCE_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)
INDICATOR_WRITE_ROLES = (CapabilityCode.INDICATORS_MANAGE,)
INDICATOR_REVIEW_ROLES = (CapabilityCode.INDICATORS_REVIEW,)
CHANGE_WRITE_ROLES = (CapabilityCode.CHANGES_MANAGE,)
CHANGE_REVIEW_ROLES = (CapabilityCode.CHANGES_REVIEW,)
CONTINUITY_WRITE_ROLES = (CapabilityCode.CONTINUITY_MANAGE,)
CONTINUITY_REVIEW_ROLES = (CapabilityCode.CONTINUITY_REVIEW,)
SUPPLIER_EVALUATION_ROLES = (CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,)
SUPPLIER_EVALUATION_REVIEW_ROLES = (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,)


def _scoped(queryset, request: HttpRequest, unit_field: str = "unit_id"):
    return scope_queryset(queryset, request.user, unit_field)


def _scoped_governance_records(queryset, user, *, roles=None):
    selected_roles = roles or GOVERNANCE_READ_CAPABILITIES
    if globally_scoped(user, selected_roles):
        return queryset
    unit_ids = permitted_unit_ids(user, selected_roles)
    return queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))


def _scoped_normative_records(queryset, user):
    scoped = _scoped_governance_records(queryset, user)
    return queryset.filter(Q(pk__in=scoped.values("pk")) | Q(owner=user)).distinct()


def _limit_linked_choices(form, request: HttpRequest, *roles: str) -> None:
    role_scope = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
    if "services" in form.fields:
        form.fields["services"].queryset = scope_queryset(
            Service.objects.all(), request.user, roles=role_scope
        )
    if "service" in form.fields:
        form.fields["service"].queryset = scope_queryset(
            Service.objects.all(), request.user, roles=role_scope
        )
    if "processes" in form.fields:
        form.fields["processes"].queryset = scope_queryset(
            ITProcess.objects.all(), request.user, roles=role_scope
        )
    if "process" in form.fields:
        form.fields["process"].queryset = scope_queryset(
            ITProcess.objects.all(), request.user, roles=role_scope
        )
    if "contracts" in form.fields:
        form.fields["contracts"].queryset = scope_queryset(
            Contract.objects.all(), request.user, roles=role_scope
        )
    if "contract" in form.fields:
        form.fields["contract"].queryset = scope_queryset(
            Contract.objects.all(), request.user, roles=role_scope
        )
    if "objective" in form.fields:
        form.fields["objective"].queryset = scope_queryset(
            GovernanceObjective.objects.all(), request.user, roles=role_scope
        )
    if "decision_body" in form.fields:
        current_body_id = getattr(form.instance, "decision_body_id", None)
        form.fields["decision_body"].queryset = _scoped_governance_records(
            GovernanceBody.objects.filter(Q(active=True) | Q(pk=current_body_id)),
            request.user,
            roles=role_scope,
        )


@login_required
def governance_dashboard(request: HttpRequest) -> HttpResponse:
    from compliance.permissions import scoped_programs

    objectives = list(_scoped(GovernanceObjective.objects.select_related("unit", "owner"), request))
    decisions = list(_scoped(GovernanceDecision.objects.select_related("unit", "owner"), request))
    risks = list(_scoped(GovernanceRisk.objects.select_related("unit", "owner", "category"), request))
    indicators = list(
        _scoped(
            PerformanceIndicator.objects.select_related("unit", "owner", "unit_of_measure").prefetch_related(
                "measurements"
            ),
            request,
        )
    )
    changes = list(_scoped(ChangeAssessment.objects.select_related("unit", "owner", "change_type"), request))
    plans = list(
        _scoped(
            ContinuityPlan.objects.select_related("unit", "owner", "service", "process", "strategy"),
            request,
        )
    )
    evaluations = list(
        _scoped(SupplierEvaluation.objects.select_related("unit", "supplier", "evaluator"), request)
    )
    normatives = list(
        _scoped_normative_records(
            NormativeInstrument.objects.select_related("unit", "owner", "current_revision"),
            request.user,
        )
    )
    rasci_gaps = rasci_gap_count(scoped_programs(request.user))
    missed_indicators = 0
    for indicator in indicators:
        approved = [item for item in indicator.measurements.all() if item.state == MeasurementState.APPROVED]
        indicator.latest_measurement = max(approved, key=lambda item: item.period_end, default=None)
        if indicator.latest_measurement and indicator.latest_measurement.result == "MISSED":
            missed_indicators += 1
    context = {
        "summary": {
            "objectives": len(objectives),
            "objectives_attention": sum(
                item.status == ObjectiveStatus.AT_RISK or item.is_overdue for item in objectives
            ),
            "decisions_open": sum(
                item.status not in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
                for item in decisions
            ),
            "decisions_overdue": sum(item.is_overdue for item in decisions),
            "normatives_attention": sum(
                bool(
                    item.current_revision
                    and (
                        item.current_revision.review_due
                        or item.current_revision.effective_status == "EXPIRED"
                    )
                )
                for item in normatives
            ),
            "rasci_gaps": rasci_gaps,
            "risks": sum(item.status != RiskStatus.CLOSED for item in risks),
            "high_risks": sum(
                item.status != RiskStatus.CLOSED and item.residual_score >= 12 for item in risks
            ),
            "missed_indicators": missed_indicators,
            "changes_waiting": sum(item.status == ChangeStatus.ASSESSED for item in changes),
            "continuity_overdue": sum(item.review_overdue for item in plans),
            "supplier_actions": sum(
                bool(item.action_plan and item.action_due and item.action_due < timezone.localdate())
                for item in evaluations
                if item.state == EvaluationState.APPROVED
            ),
        },
        "objectives": objectives[:8],
        "decisions": decisions[:8],
        "risks": sorted(risks, key=lambda item: item.residual_score, reverse=True)[:8],
        "indicators": indicators[:8],
        "changes": changes[:8],
        "plans": plans[:8],
        "normatives": normatives[:8],
    }
    return render(request, "management/governance_dashboard.html", context)


@login_required
def organization(request: HttpRequest) -> HttpResponse:
    from compliance.models import ProgramControl
    from compliance.permissions import scoped_programs

    unit_ids = permitted_unit_ids(request.user)
    if globally_scoped(request.user):
        units = list(OrganizationUnit.objects.select_related("parent"))
    else:
        visible_ids = set(unit_ids)
        parents = {
            str(unit_id): str(parent_id) if parent_id else None
            for unit_id, parent_id in OrganizationUnit.objects.values_list("id", "parent_id")
        }
        pending = list(visible_ids)
        while pending:
            parent_id = parents.get(pending.pop())
            if parent_id and parent_id not in visible_ids:
                visible_ids.add(parent_id)
                pending.append(parent_id)
        units = list(OrganizationUnit.objects.filter(pk__in=visible_ids).select_related("parent"))
    unit_by_id = {str(unit.pk): unit for unit in units}
    children: dict[str | None, list[OrganizationUnit]] = {}
    for unit in units:
        parent_id = str(unit.parent_id) if unit.parent_id and str(unit.parent_id) in unit_by_id else None
        children.setdefault(parent_id, []).append(unit)
    ordered_units = []

    def append_branch(parent_id: str | None, depth: int) -> None:
        for unit in sorted(children.get(parent_id, []), key=lambda item: item.code):
            unit.tree_depth = depth
            unit.tree_prefix = "↳ " * depth
            unit.is_context_ancestor = bool(unit_ids and str(unit.pk) not in unit_ids)
            ordered_units.append(unit)
            append_branch(str(unit.pk), depth + 1)

    append_branch(None, 0)
    bodies = _scoped_governance_records(
        GovernanceBody.objects.select_related("unit", "chair").prefetch_related("members"),
        request.user,
    )
    baseline_ids = scoped_programs(request.user).exclude(current_baseline=None).values("current_baseline_id")
    controls = (
        ProgramControl.objects.filter(baseline_id__in=baseline_ids)
        .select_related("baseline__program__unit", "control", "owner")
        .prefetch_related("responsibilities__user")
    )
    return render(
        request,
        "management/organization.html",
        {
            "profile": GovernanceSettings.load(),
            "units": ordered_units,
            "bodies": bodies,
            "controls": controls,
            "can_admin": has_role(request.user, Role.ADMIN, unit_id=""),
        },
    )


@global_roles_required(Role.ADMIN)
def governance_profile_edit(request: HttpRequest) -> HttpResponse:
    profile = GovernanceSettings.load()
    form = GovernanceProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Perfil institucional atualizado.")
        return redirect("management:organization")
    return render(request, "management/form.html", {"form": form, "title": "Perfil institucional"})


@roles_required(CapabilityCode.GOVERNANCE_MANAGE)
def governance_body_edit(request: HttpRequest, pk=None) -> HttpResponse:
    body = get_object_or_404(GovernanceBody, pk=pk) if pk else None
    if body and not has_role(
        request.user,
        CapabilityCode.GOVERNANCE_MANAGE,
        unit_id=str(body.unit_id or ""),
    ):
        raise PermissionDenied
    form = GovernanceBodyForm(request.POST or None, instance=body)
    _limit_form_units(form, request.user, CapabilityCode.GOVERNANCE_MANAGE)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_role(
            request.user,
            CapabilityCode.GOVERNANCE_MANAGE,
            unit_id=str(unit.pk) if unit else "",
        ):
            raise PermissionDenied
        item = form.save(commit=False)
        item.full_clean(exclude=["members"])
        item.save()
        form.save_m2m()
        messages.success(request, "Instância de governança salva.")
        return redirect("management:organization")
    return render(request, "management/form.html", {"form": form, "title": "Instância de governança"})


@login_required
def objective_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceObjective.objects.select_related("unit", "owner").prefetch_related("services", "processes"),
        request,
    )
    return render(request, "management/objective_list.html", {"page": _page(request, queryset)})


@roles_required(*GOVERNANCE_WRITE_ROLES)
def objective_edit(request: HttpRequest, pk=None) -> HttpResponse:
    objective = get_object_or_404(GovernanceObjective, pk=pk) if pk else None
    if objective:
        _check_unit(request.user, objective.unit_id, *GOVERNANCE_WRITE_ROLES)
    form = GovernanceObjectiveForm(request.POST or None, instance=objective)
    _limit_form_units(form, request.user, *GOVERNANCE_WRITE_ROLES)
    _limit_linked_choices(form, request, *GOVERNANCE_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        item = form.save()
        messages.success(request, "Objetivo de governança salvo.")
        return redirect("management:objective-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Objetivo de governança"})


@login_required
def objective_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_services = scope_queryset(Service.objects.all(), request.user)
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_decisions = scope_queryset(GovernanceDecision.objects.all(), request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    objective = get_object_or_404(
        _scoped(
            GovernanceObjective.objects.select_related("unit", "owner").prefetch_related(
                Prefetch("services", queryset=visible_services),
                Prefetch("processes", queryset=visible_processes),
                Prefetch("decisions", queryset=visible_decisions),
                Prefetch("indicators", queryset=visible_indicators),
            ),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/objective_detail.html", {"objective": objective})


@login_required
def decision_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective"),
        request,
    )
    return render(request, "management/decision_list.html", {"page": _page(request, queryset)})


@login_required
def decision_detail(request: HttpRequest, pk) -> HttpResponse:
    decision = get_object_or_404(
        _scoped(
            GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective"),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/decision_detail.html", {"decision": decision})


@roles_required(*GOVERNANCE_WRITE_ROLES)
def decision_edit(request: HttpRequest, pk=None) -> HttpResponse:
    decision = get_object_or_404(GovernanceDecision, pk=pk) if pk else None
    if decision:
        _check_unit(request.user, decision.unit_id, *GOVERNANCE_WRITE_ROLES)
        if decision.status == DecisionStatus.IMPLEMENTED:
            raise PermissionDenied("Decisões implementadas são registros encerrados.")
    form = GovernanceDecisionForm(request.POST or None, instance=decision)
    _limit_form_units(form, request.user, *GOVERNANCE_WRITE_ROLES)
    _limit_linked_choices(form, request, *GOVERNANCE_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        item = form.save()
        messages.success(request, "Decisão registrada.")
        return redirect("management:decision-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Decisão de governança"})


@login_required
def normative_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped_normative_records(
        NormativeInstrument.objects.select_related("unit", "owner", "current_revision"),
        request.user,
    )
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "")
    status_filter = request.GET.get("status", "")
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(current_revision__title__icontains=query)
            | Q(current_revision__reference__icontains=query)
        )
    if kind:
        queryset = queryset.filter(kind=kind)
    if status_filter:
        queryset = queryset.filter(revisions__state=status_filter).distinct()
    page = _page(request, queryset)
    scf_catalog_is_eligible = page.number == 1 and not status_filter and kind in {"", NormativeKind.FRAMEWORK}
    latest_scf_catalog = (
        SCFCatalogRelease.objects.select_related("imported_by").first() if scf_catalog_is_eligible else None
    )
    catalog_search_text = "scf catálogo scf catalogo scf secure controls framework"
    if latest_scf_catalog:
        catalog_search_text = f"{catalog_search_text} scf {latest_scf_catalog.version}"
    show_scf_catalog = scf_catalog_is_eligible and (
        not query or query.casefold() in catalog_search_text.casefold()
    )
    return render(
        request,
        "management/normative_list.html",
        {
            "page": page,
            "query": query,
            "kind": kind,
            "status_filter": status_filter,
            "kinds": NormativeInstrument._meta.get_field("kind").choices,
            "states": NormativeRevisionState.choices,
            "show_scf_catalog": show_scf_catalog,
            "latest_scf_catalog": latest_scf_catalog if show_scf_catalog else None,
        },
    )


def _normative_for_user(request, pk, *, manage=False):
    queryset = NormativeInstrument.objects.select_related("unit", "owner", "current_revision")
    if manage:
        item = get_object_or_404(queryset, pk=pk)
        if not has_role(
            request.user,
            CapabilityCode.NORMATIVES_MANAGE,
            unit_id=str(item.unit_id or ""),
        ):
            raise PermissionDenied
        return item
    return get_object_or_404(_scoped_normative_records(queryset, request.user), pk=pk)


@login_required
def control_search(request: HttpRequest) -> HttpResponse:
    from compliance.models import SCFControl

    release_id = request.GET.get("release") or request.GET.get("catalog_release")
    try:
        release = SCFCatalogRelease.objects.filter(pk=release_id).first() if release_id else None
    except (ValidationError, ValueError):
        release = None
    if release is None:
        return render(
            request,
            "management/_control_search_results.html",
            {"missing_release": True},
        )
    query = request.GET.get("q", "").strip()
    controls = SCFControl.objects.filter(release=release, deprecated=False).select_related("domain")
    if query:
        controls = controls.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(domain__name__icontains=query)
            | Q(domain__code__icontains=query)
        )
    page = Paginator(controls.order_by("source_order", "code"), 50).get_page(request.GET.get("page"))
    selected = set(request.GET.getlist("controls") + request.GET.getlist("control"))
    for item in page.object_list:
        item.selected = str(item.pk) in selected
    return render(
        request,
        "management/_control_search_results.html",
        {
            "page": page,
            "query": query,
            "release_id": release.pk,
            "search_url": reverse("management:control-search"),
        },
    )


@roles_required(CapabilityCode.NORMATIVES_MANAGE)
def normative_edit(request: HttpRequest, pk=None) -> HttpResponse:
    item = _normative_for_user(request, pk, manage=True) if pk else None
    initial = None
    source_id = request.GET.get("source") if item is None else None
    if source_id:
        from compliance.models import SCFReferenceSource

        source = get_object_or_404(SCFReferenceSource, pk=source_id)
        initial = {
            "code": source.key[:80],
            "kind": "FRAMEWORK",
            "owner": request.user,
        }
    form = NormativeInstrumentForm(request.POST or None, instance=item, initial=initial)
    _limit_form_units(form, request.user, CapabilityCode.NORMATIVES_MANAGE)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_role(
            request.user,
            CapabilityCode.NORMATIVES_MANAGE,
            unit_id=str(unit.pk) if unit else "",
        ):
            raise PermissionDenied
        normative = form.save(commit=False)
        normative.full_clean()
        normative.save()
        messages.success(request, "Normativo salvo.")
        if item is None:
            target = reverse("management:normative-revision-create", args=[normative.pk])
            if source_id:
                target = f"{target}?source={source_id}"
            return redirect(target)
        return redirect("management:normative-detail", pk=normative.pk)
    return render(request, "management/form.html", {"form": form, "title": "Normativo"})


@login_required
def normative_detail(request: HttpRequest, pk) -> HttpResponse:
    item = _normative_for_user(request, pk)
    revisions = list(
        item.revisions.select_related(
            "catalog_release",
            "approval_body",
            "created_by",
            "submitted_by",
            "reviewer",
            "returned_by",
            "approved_by",
        ).prefetch_related("controls")
    )
    for revision in revisions:
        revision.workflow = _workflow_actions(
            request.user,
            state=revision.state,
            reviewer=revision.reviewer,
            review_state=NormativeRevisionState.REVIEW,
            roles=(CapabilityCode.NORMATIVES_REVIEW,),
            unit_id=item.unit_id,
            can_edit=(
                revision.state
                in {
                    NormativeRevisionState.DRAFT,
                    NormativeRevisionState.RETURNED,
                }
                and has_role(
                    request.user,
                    CapabilityCode.NORMATIVES_MANAGE,
                    unit_id=str(item.unit_id or ""),
                )
            ),
            can_submit=(
                revision.state
                in {
                    NormativeRevisionState.DRAFT,
                    NormativeRevisionState.RETURNED,
                }
                and has_role(
                    request.user,
                    CapabilityCode.NORMATIVES_MANAGE,
                    unit_id=str(item.unit_id or ""),
                )
            ),
            exclude_user_ids={revision.created_by_id, revision.submitted_by_id or request.user.pk},
        )
    return render(
        request,
        "management/normative_detail.html",
        {
            "item": item,
            "revisions": revisions,
            "can_manage": has_role(
                request.user,
                CapabilityCode.NORMATIVES_MANAGE,
                unit_id=str(item.unit_id or ""),
            ),
            "can_publish": has_role(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                unit_id=str(item.unit_id or ""),
            ),
        },
    )


@roles_required(CapabilityCode.NORMATIVES_MANAGE)
def normative_revision_edit(request: HttpRequest, instrument_pk, pk=None) -> HttpResponse:
    instrument = _normative_for_user(request, instrument_pk, manage=True)
    creating = pk is None
    revision = None if creating else get_object_or_404(instrument.revisions, pk=pk)
    editable_states = {NormativeRevisionState.DRAFT, NormativeRevisionState.RETURNED}
    if revision and revision.state not in editable_states:
        raise PermissionDenied("Somente revisões editáveis podem ser alteradas.")
    if (
        revision is None
        and instrument.revisions.filter(
            state__in=[
                NormativeRevisionState.DRAFT,
                NormativeRevisionState.REVIEW,
                NormativeRevisionState.RETURNED,
            ]
        ).exists()
    ):
        messages.error(request, "O normativo já possui uma revisão em andamento.")
        return redirect("management:normative-detail", pk=instrument.pk)
    initial = {}
    if revision is None and request.GET.get("source"):
        from compliance.models import SCFControl, SCFReferenceSource

        source = get_object_or_404(SCFReferenceSource, pk=request.GET["source"])
        initial = {
            "title": source.name,
            "summary": source.raw_header,
            "issuer": source.name,
            "reference": source.key,
            "catalog_release": source.release,
            "controls": SCFControl.objects.filter(
                release=source.release,
                reference_mappings__reference__source=source,
            ).distinct(),
            "source_kind": NormativeSourceKind.LINK,
        }
    if revision is None:
        revision = NormativeRevision(
            instrument=instrument,
            revision=(
                instrument.revisions.order_by("-revision").values_list("revision", flat=True).first() or 0
            )
            + 1,
            created_by=request.user,
        )
    form = NormativeRevisionForm(
        request.POST or None,
        request.FILES or None,
        instance=revision,
        initial=initial,
    )
    form.fields["approval_body"].queryset = GovernanceBody.objects.filter(
        Q(unit__isnull=True) | Q(unit_id=instrument.unit_id), active=True
    )
    if request.method == "POST" and form.is_valid():
        upload = request.FILES.get("file")
        inspected_pdf = None
        if upload:
            try:
                inspected_pdf = inspect_normative_pdf(upload)
            except ValidationError as exc:
                form.add_error("file", exc)
        if not form.errors:
            with transaction.atomic():
                if creating:
                    instrument = NormativeInstrument.objects.select_for_update().get(pk=instrument.pk)
                    if instrument.revisions.filter(
                        state__in=[
                            NormativeRevisionState.DRAFT,
                            NormativeRevisionState.REVIEW,
                            NormativeRevisionState.RETURNED,
                        ]
                    ).exists():
                        messages.error(request, "O normativo já possui uma revisão em andamento.")
                        return redirect("management:normative-detail", pk=instrument.pk)
                else:
                    locked_state = (
                        NormativeRevision.objects.select_for_update()
                        .values_list("state", flat=True)
                        .get(pk=revision.pk)
                    )
                    if locked_state not in editable_states:
                        raise PermissionDenied("Somente revisões editáveis podem ser alteradas.")
                saved = form.save(commit=False)
                if creating:
                    saved.instrument = instrument
                    saved.revision = (
                        instrument.revisions.order_by("-revision").values_list("revision", flat=True).first()
                        or 0
                    ) + 1
                previous_file = (
                    instrument.revisions.filter(pk=revision.pk).values_list("file", flat=True).first()
                    if not creating
                    else ""
                )
                previous_storage = NormativeRevision._meta.get_field("file").storage
                if saved.source_kind == NormativeSourceKind.FILE:
                    if inspected_pdf:
                        name, size, mime_type, digest = inspected_pdf
                        saved.original_name = name
                        saved.size = size
                        saved.mime_type = mime_type
                        saved.source_sha256 = digest
                    saved.url = ""
                else:
                    import hashlib

                    saved.file = ""
                    saved.original_name = ""
                    saved.size = 0
                    saved.mime_type = "text/uri-list"
                    saved.source_sha256 = hashlib.sha256(saved.url.encode()).hexdigest()
                saved.content_hash = ""
                saved.full_clean(exclude=["content_hash", "controls"])
                saved.save()
                form.save_m2m()
                if previous_file and saved.file.name != previous_file:
                    transaction.on_commit(lambda: previous_storage.delete(previous_file))
            messages.success(request, "Revisão normativa salva como rascunho.")
            return redirect("management:normative-detail", pk=instrument.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Revisão de {instrument.code}",
            "cancel_url": reverse("management:normative-detail", args=[instrument.pk]),
        },
    )


@login_required
@require_POST
def normative_revision_submit(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=(CapabilityCode.NORMATIVES_REVIEW,),
            unit_id=revision.instrument.unit_id,
            exclude_user_ids={request.user.pk, revision.created_by_id},
        )
        submit_revision(revision, request.user, reviewer)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão enviada para aprovação independente.")
    return redirect("management:normative-detail", pk=revision.instrument_id)


@login_required
@require_POST
def normative_revision_return(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    try:
        return_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão normativa devolvida para correção.")
    return redirect("management:normative-detail", pk=revision.instrument_id)


@login_required
@require_POST
def normative_revision_approve(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    try:
        approve_revision(revision, request.user)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão normativa aprovada.")
    return redirect("management:normative-detail", pk=revision.instrument_id)


@roles_required(Role.ADMIN)
@require_POST
def normative_revision_reassign(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    _check_unit(request.user, revision.instrument.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=(CapabilityCode.NORMATIVES_REVIEW,),
            unit_id=revision.instrument.unit_id,
            exclude_user_ids={revision.created_by_id, revision.submitted_by_id},
        )
        reassign_revision(revision, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da revisão normativa alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:normative-detail", pk=revision.instrument_id)


@login_required
@require_POST
def normative_revision_revoke(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    try:
        revoke_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão normativa revogada e publicação retirada.")
    return redirect("management:normative-detail", pk=revision.instrument_id)


@login_required
def normative_revision_download(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    _normative_for_user(request, revision.instrument_id)
    if not revision.file:
        raise Http404
    response = FileResponse(revision.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, revision.original_name or f"{revision.instrument.code}.pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def risk_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceRisk.objects.select_related("unit", "owner", "category").prefetch_related(
            "services", "processes", "contracts"
        ),
        request,
    )
    return render(request, "management/risk_list.html", {"page": _page(request, queryset)})


@roles_required(*GOVERNANCE_WRITE_ROLES)
def risk_edit(request: HttpRequest, pk=None) -> HttpResponse:
    risk = get_object_or_404(GovernanceRisk, pk=pk) if pk else None
    if risk:
        _check_unit(request.user, risk.unit_id, *GOVERNANCE_WRITE_ROLES)
    initial = None
    if risk is None and request.method == "GET":
        source = request.GET.get("source", "").strip()
        initial = {
            "title": request.GET.get("title", "").strip(),
            "description": source,
            "unit": request.GET.get("unit") or None,
        }
    form = GovernanceRiskForm(request.POST or None, instance=risk, initial=initial)
    _limit_form_units(form, request.user, *GOVERNANCE_WRITE_ROLES)
    _limit_linked_choices(form, request, *GOVERNANCE_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        item = form.save()
        messages.success(request, "Risco salvo.")
        return redirect("management:risk-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Risco de governança"})


@login_required
def risk_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_services = scope_queryset(Service.objects.all(), request.user)
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_contracts = scope_queryset(Contract.objects.select_related("supplier"), request.user)
    risk = get_object_or_404(
        _scoped(
            GovernanceRisk.objects.select_related("unit", "owner", "category").prefetch_related(
                Prefetch("services", queryset=visible_services),
                Prefetch("processes", queryset=visible_processes),
                Prefetch("contracts", queryset=visible_contracts),
            ),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/risk_detail.html", {"risk": risk})


@login_required
def indicator_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        PerformanceIndicator.objects.select_related("unit", "owner", "unit_of_measure").prefetch_related(
            "measurements"
        ),
        request,
    )
    return render(request, "management/indicator_list.html", {"page": _page(request, queryset)})


@roles_required(*INDICATOR_WRITE_ROLES)
def indicator_edit(request: HttpRequest, pk=None) -> HttpResponse:
    indicator = get_object_or_404(PerformanceIndicator, pk=pk) if pk else None
    if indicator:
        _check_unit(request.user, indicator.unit_id, *INDICATOR_WRITE_ROLES)
    form = PerformanceIndicatorForm(request.POST or None, instance=indicator)
    _limit_form_units(form, request.user, *INDICATOR_WRITE_ROLES)
    _limit_linked_choices(form, request, *INDICATOR_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        if indicator and indicator.measurements.filter(state=MeasurementState.APPROVED).exists():
            protected = {"direction", "target_value", "warning_value", "unit_of_measure", "periodicity"}
            if protected & set(form.changed_data):
                form.add_error(
                    None,
                    "A definição de um indicador com medições aprovadas é imutável; desative-o e crie uma nova versão.",
                )
            else:
                item = form.save()
                messages.success(request, "Indicador salvo.")
                return redirect("management:indicator-detail", pk=item.pk)
        else:
            item = form.save()
            messages.success(request, "Indicador salvo.")
            return redirect("management:indicator-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Indicador"})


@login_required
def indicator_detail(request: HttpRequest, pk) -> HttpResponse:
    indicator = get_object_or_404(
        _scoped(
            PerformanceIndicator.objects.select_related(
                "unit", "owner", "unit_of_measure", "service", "process", "contract", "objective"
            ).prefetch_related(
                "measurements__measured_by",
                "measurements__reviewer",
                "measurements__submitted_by",
                "measurements__returned_by",
                "measurements__approved_by",
            ),
            request,
        ),
        pk=pk,
    )
    measurements = list(indicator.measurements.all())
    for measurement in measurements:
        measurement.workflow = _workflow_actions(
            request.user,
            state=measurement.state,
            reviewer=measurement.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id=indicator.unit_id,
            can_edit=(
                measurement.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and measurement.measured_by_id == request.user.pk
            ),
            can_submit=(
                measurement.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and measurement.measured_by_id == request.user.pk
            ),
            exclude_user_ids={measurement.measured_by_id},
        )
    return render(
        request,
        "management/indicator_detail.html",
        {
            "indicator": indicator,
            "measurements": measurements,
            "can_publish": has_role(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                unit_id=str(indicator.unit_id),
            ),
        },
    )


@roles_required(*INDICATOR_WRITE_ROLES)
def measurement_create(request: HttpRequest, pk, measurement_pk=None) -> HttpResponse:
    indicator = get_object_or_404(PerformanceIndicator, pk=pk, active=True)
    _check_unit(request.user, indicator.unit_id, *INDICATOR_WRITE_ROLES)
    measurement = (
        get_object_or_404(IndicatorMeasurement, pk=measurement_pk, indicator=indicator)
        if measurement_pk
        else None
    )
    if measurement:
        if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente medições editáveis podem ser alteradas.")
        if measurement.measured_by_id != request.user.pk:
            raise PermissionDenied("Somente quem registrou a medição pode alterá-la.")
    form = IndicatorMeasurementForm(request.POST or None, instance=measurement)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.indicator = indicator
        if measurement is None:
            saved.measured_by = request.user
        saved.full_clean()
        saved.save()
        messages.success(request, "Medição salva como rascunho editável.")
        return redirect("management:indicator-detail", pk=indicator.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Editar medição" if measurement else "Nova medição",
            "cancel_url": reverse("management:indicator-detail", args=[indicator.pk]),
        },
    )


@roles_required(*INDICATOR_WRITE_ROLES)
@require_POST
def measurement_submit(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_unit(request.user, measurement.indicator.unit_id, *INDICATOR_WRITE_ROLES)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        submit_measurement(measurement, request.user, reviewer)
        messages.success(request, "Medição enviada ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@roles_required(*INDICATOR_REVIEW_ROLES)
@require_POST
def measurement_return(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_unit(request.user, measurement.indicator.unit_id, *INDICATOR_REVIEW_ROLES)
    try:
        return_measurement(measurement, request.user, reason=_posted_reason(request))
        messages.success(request, "Medição devolvida para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@roles_required(*INDICATOR_REVIEW_ROLES)
@require_POST
def measurement_approve(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_unit(request.user, measurement.indicator.unit_id, *INDICATOR_REVIEW_ROLES)
    try:
        approve_measurement(measurement, request.user)
        messages.success(request, "Medição aprovada e bloqueada para edição.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@roles_required(Role.ADMIN)
@require_POST
def measurement_reassign(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_unit(request.user, measurement.indicator.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        reassign_measurement(measurement, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da medição alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@login_required
def change_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        ChangeAssessment.objects.select_related("unit", "owner", "change_type", "decision_by"),
        request,
    )
    return render(request, "management/change_list.html", {"page": _page(request, queryset)})


@roles_required(*CHANGE_WRITE_ROLES)
def change_edit(request: HttpRequest, pk=None) -> HttpResponse:
    change = get_object_or_404(ChangeAssessment, pk=pk) if pk else None
    if change:
        _check_unit(request.user, change.unit_id, *CHANGE_WRITE_ROLES)
        if change.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
            raise PermissionDenied(
                "A avaliação já foi capturada; crie uma nova mudança para alterar o escopo."
            )
    form = ChangeAssessmentForm(request.POST or None, instance=change)
    _limit_form_units(form, request.user, *CHANGE_WRITE_ROLES)
    form.fields["target_nodes"].queryset = scoped_topology_nodes(
        request.user, roles=CHANGE_WRITE_ROLES
    )
    if request.method == "POST" and form.is_valid():
        item = form.save()
        messages.success(request, "Mudança salva. Execute a avaliação para congelar o impacto.")
        return redirect("management:change-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Avaliação de mudança"})


@login_required
def change_detail(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(
        _scoped(
            ChangeAssessment.objects.select_related(
                "unit",
                "owner",
                "requester",
                "change_type",
                "assessed_by",
                "decision_reviewer",
                "returned_by",
                "decision_by",
            ).prefetch_related("target_nodes"),
            request,
        ),
        pk=pk,
    )
    workflow = _workflow_actions(
        request.user,
        state=change.status,
        reviewer=change.decision_reviewer,
        review_state=ChangeStatus.ASSESSED,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        can_edit=(
            change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}
            and has_role(request.user, *CHANGE_WRITE_ROLES, unit_id=str(change.unit_id))
        ),
        can_submit=(
            change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}
            and has_role(request.user, *CHANGE_WRITE_ROLES, unit_id=str(change.unit_id))
        ),
        exclude_user_ids={change.requester_id, change.owner_id, request.user.pk},
    )
    return render(
        request,
        "management/change_detail.html",
        {"change": change, "workflow": workflow},
    )


@roles_required(*CHANGE_WRITE_ROLES)
@require_POST
def change_assess(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, *CHANGE_WRITE_ROLES)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=CHANGE_REVIEW_ROLES,
            unit_id=change.unit_id,
            exclude_user_ids={request.user.pk, change.requester_id, change.owner_id},
        )
        assess_change(change, request.user, reviewer)
        messages.success(request, "Impacto capturado em snapshot e risco calculado.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)


@roles_required(CapabilityCode.CHANGES_REVIEW)
@require_POST
def change_return(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, *CHANGE_REVIEW_ROLES)
    try:
        return_change(change, request.user, reason=_posted_reason(request))
        messages.success(request, "Mudança devolvida para correção da avaliação.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:change-detail", pk=pk)


@roles_required(CapabilityCode.CHANGES_REVIEW)
@require_POST
def change_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    if decision not in {"approve", "reject"}:
        raise Http404
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, *CHANGE_REVIEW_ROLES)
    try:
        decide_change(
            change,
            request.user,
            approve=decision == "approve",
            notes=request.POST.get("notes", ""),
        )
        messages.success(request, "Decisão registrada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)


@roles_required(Role.ADMIN)
@require_POST
def change_reassign(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CHANGE_REVIEW_ROLES,
            unit_id=change.unit_id,
            exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
        )
        reassign_change(change, request.user, reviewer, reason=reason)
        messages.success(request, "Responsável pela decisão alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:change-detail", pk=pk)


@roles_required(*CHANGE_WRITE_ROLES)
@require_POST
def change_close(request: HttpRequest, pk, outcome: str) -> HttpResponse:
    states = {"implemented": ChangeStatus.IMPLEMENTED, "failed": ChangeStatus.FAILED}
    if outcome not in states:
        raise Http404
    change = get_object_or_404(ChangeAssessment, pk=pk, status=ChangeStatus.APPROVED)
    _check_unit(request.user, change.unit_id, *CHANGE_WRITE_ROLES)
    notes = request.POST.get("notes", "").strip()
    if not notes:
        messages.error(request, "Registre o resultado da implementação.")
    else:
        change.status = states[outcome]
        change.implementation_notes = notes
        change.save(update_fields=["status", "implementation_notes", "updated_at"])
        messages.success(request, "Resultado da mudança registrado.")
    return redirect("management:change-detail", pk=pk)


@login_required
def continuity_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        ContinuityPlan.objects.select_related("unit", "service", "process", "owner", "strategy"),
        request,
    )
    return render(request, "management/continuity_list.html", {"page": _page(request, queryset)})


@roles_required(*CONTINUITY_WRITE_ROLES)
def continuity_edit(request: HttpRequest, pk=None) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk) if pk else None
    if plan:
        _check_unit(request.user, plan.unit_id, *CONTINUITY_WRITE_ROLES)
        if plan.status not in {
            ContinuityPlanStatus.DRAFT,
            ContinuityPlanStatus.RETURNED,
            ContinuityPlanStatus.REVIEW_REQUIRED,
            ContinuityPlanStatus.APPROVED,
        }:
            raise PermissionDenied("O plano não está disponível para alteração.")
    form = ContinuityPlanForm(request.POST or None, instance=plan)
    _limit_linked_choices(form, request, *CONTINUITY_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.unit = item.target.unit
        _check_unit(request.user, item.unit_id, *CONTINUITY_WRITE_ROLES)
        if plan and plan.status == ContinuityPlanStatus.APPROVED and form.changed_data:
            item.status = ContinuityPlanStatus.REVIEW_REQUIRED
            item.approved_by = None
            item.approved_at = None
        item.full_clean()
        item.save()
        messages.success(request, "Plano de continuidade salvo.")
        return redirect("management:continuity-detail", pk=item.pk)
    return render(request, "management/form.html", {"form": form, "title": "Plano de continuidade"})


@login_required
def continuity_detail(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(
        _scoped(
            ContinuityPlan.objects.select_related(
                "unit",
                "service",
                "process",
                "owner",
                "strategy",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
            ).prefetch_related("exercises__exercise_type", "exercises__led_by"),
            request,
        ),
        pk=pk,
    )
    workflow = _workflow_actions(
        request.user,
        state=plan.status,
        reviewer=plan.reviewer,
        review_state=ContinuityPlanStatus.REVIEW,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        can_edit=(
            plan.status
            in {
                ContinuityPlanStatus.DRAFT,
                ContinuityPlanStatus.RETURNED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
                ContinuityPlanStatus.APPROVED,
            }
            and has_role(request.user, *CONTINUITY_WRITE_ROLES, unit_id=str(plan.unit_id))
        ),
        can_submit=(
            plan.status
            in {
                ContinuityPlanStatus.DRAFT,
                ContinuityPlanStatus.RETURNED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
            }
            and has_role(request.user, *CONTINUITY_WRITE_ROLES, unit_id=str(plan.unit_id))
        ),
        exclude_user_ids={request.user.pk, plan.owner_id},
    )
    return render(
        request,
        "management/continuity_detail.html",
        {
            "plan": plan,
            "workflow": workflow,
            "can_operate": (
                plan.status != ContinuityPlanStatus.RETIRED
                and has_role(
                    request.user,
                    *CONTINUITY_WRITE_ROLES,
                    unit_id=str(plan.unit_id),
                )
            ),
        },
    )


@roles_required(*CONTINUITY_WRITE_ROLES)
def continuity_exercise_edit(
    request: HttpRequest,
    pk,
    exercise_pk=None,
) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_WRITE_ROLES)
    if plan.status == ContinuityPlanStatus.RETIRED:
        raise PermissionDenied("Planos retirados não recebem novos exercícios.")
    exercise = get_object_or_404(ContinuityExercise, pk=exercise_pk, plan=plan) if exercise_pk else None
    if exercise and exercise.outcome != "PLANNED":
        raise PermissionDenied("Somente exercícios planejados podem ser alterados.")
    form = ContinuityExerciseForm(request.POST or None, instance=exercise)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.plan = plan
        saved.full_clean()
        saved.save()
        messages.success(request, "Planejamento do exercício salvo.")
        return redirect("management:continuity-detail", pk=plan.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Planejar exercício de continuidade",
            "cancel_url": reverse("management:continuity-detail", args=[plan.pk]),
        },
    )


@roles_required(*CONTINUITY_WRITE_ROLES)
def continuity_exercise_complete(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan"),
        pk=pk,
    )
    _check_unit(request.user, exercise.plan.unit_id, *CONTINUITY_WRITE_ROLES)
    if exercise.outcome != "PLANNED":
        raise PermissionDenied("O exercício já foi encerrado.")
    form = ContinuityExerciseCompletionForm(
        request.POST or None,
        instance=exercise,
        initial={"occurred_on": timezone.localdate()},
    )
    if request.method == "POST" and form.is_valid():
        try:
            complete_continuity_exercise(
                exercise,
                request.user,
                outcome=form.cleaned_data["outcome"],
                occurred_on=form.cleaned_data["occurred_on"],
                achieved_rto_hours=form.cleaned_data["achieved_rto_hours"],
                achieved_rpo_hours=form.cleaned_data["achieved_rpo_hours"],
                findings=form.cleaned_data["findings"],
                corrective_actions=form.cleaned_data["corrective_actions"],
                action_due=form.cleaned_data["action_due"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Exercício concluído e encerramento preenchido automaticamente.")
            return redirect("management:continuity-detail", pk=exercise.plan_id)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Concluir exercício de continuidade",
            "submit_label": "Concluir exercício",
            "cancel_url": reverse("management:continuity-detail", args=[exercise.plan_id]),
        },
    )


@roles_required(*CONTINUITY_WRITE_ROLES)
@require_POST
def continuity_exercise_cancel(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan"),
        pk=pk,
    )
    _check_unit(request.user, exercise.plan.unit_id, *CONTINUITY_WRITE_ROLES)
    try:
        cancel_continuity_exercise(
            exercise,
            request.user,
            reason=_posted_reason(request),
        )
        messages.success(request, "Exercício cancelado com histórico preservado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=exercise.plan_id)


@roles_required(*CONTINUITY_WRITE_ROLES)
@require_POST
def continuity_retire(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_WRITE_ROLES)
    try:
        retire_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, "Plano retirado; seu histórico permanece disponível.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@roles_required(*CONTINUITY_WRITE_ROLES)
@require_POST
def continuity_submit(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_WRITE_ROLES)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=CONTINUITY_REVIEW_ROLES,
            unit_id=plan.unit_id,
            exclude_user_ids={request.user.pk, plan.owner_id},
        )
        submit_continuity_plan(plan, request.user, reviewer)
        messages.success(request, "Plano enviado ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@roles_required(CapabilityCode.CONTINUITY_REVIEW)
@require_POST
def continuity_return(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_REVIEW_ROLES)
    try:
        return_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, "Plano devolvido para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@roles_required(CapabilityCode.CONTINUITY_REVIEW)
@require_POST
def continuity_approve(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_REVIEW_ROLES)
    try:
        approve_continuity_plan(plan, request.user)
        messages.success(request, "Plano aprovado.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:continuity-detail", pk=pk)


@roles_required(Role.ADMIN)
@require_POST
def continuity_reassign(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CONTINUITY_REVIEW_ROLES,
            unit_id=plan.unit_id,
            exclude_user_ids={plan.owner_id, plan.submitted_by_id},
        )
        reassign_continuity_plan(plan, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor do plano alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@login_required
def supplier_evaluation_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        SupplierEvaluation.objects.select_related("unit", "supplier", "evaluator", "reviewer", "approved_by"),
        request,
    )
    return render(request, "management/supplier_evaluation_list.html", {"page": _page(request, queryset)})


@login_required
def supplier_evaluation_detail(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(
        _scoped(
            SupplierEvaluation.objects.select_related(
                "unit",
                "supplier",
                "evaluator",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
                "action_responsible",
                "action_completed_by",
            ),
            request,
        ),
        pk=pk,
    )
    workflow = _workflow_actions(
        request.user,
        state=evaluation.state,
        reviewer=evaluation.reviewer,
        review_state=EvaluationState.REVIEW,
        roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        can_edit=(
            evaluation.state in {EvaluationState.DRAFT, EvaluationState.RETURNED}
            and (
                evaluation.evaluator_id == request.user.pk
                or has_role(request.user, Role.ADMIN, unit_id=str(evaluation.unit_id))
            )
        ),
        can_submit=(
            evaluation.state in {EvaluationState.DRAFT, EvaluationState.RETURNED}
            and evaluation.evaluator_id == request.user.pk
        ),
        exclude_user_ids={evaluation.evaluator_id},
    )
    can_complete_action = bool(
        evaluation.state == EvaluationState.APPROVED
        and evaluation.action_plan
        and not evaluation.action_completed_at
        and (
            evaluation.evaluator_id == request.user.pk
            or has_role(
                request.user,
                *SUPPLIER_EVALUATION_REVIEW_ROLES,
                unit_id=str(evaluation.unit_id),
            )
        )
    )
    return render(
        request,
        "management/supplier_evaluation_detail.html",
        {
            "evaluation": evaluation,
            "workflow": workflow,
            "can_complete_action": can_complete_action,
            "action_form": SupplierActionCompletionForm(
                responsible_queryset=reviewer_queryset(
                    roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
                    unit_id=evaluation.unit_id,
                )
            ),
        },
    )


@roles_required(*SUPPLIER_EVALUATION_ROLES)
def supplier_evaluation_edit(request: HttpRequest, pk=None) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk) if pk else None
    if evaluation:
        _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_ROLES)
        if evaluation.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
            raise PermissionDenied("Somente avaliações editáveis podem ser alteradas.")
        if evaluation.evaluator_id != request.user.pk and not has_role(
            request.user,
            Role.ADMIN,
            unit_id=str(evaluation.unit_id),
        ):
            raise PermissionDenied("Somente o avaliador responsável pode alterar a avaliação.")
    form = SupplierEvaluationForm(request.POST or None, instance=evaluation)
    _limit_form_units(form, request.user, *SUPPLIER_EVALUATION_ROLES)
    form.fields["supplier"].queryset = scoped_suppliers(request.user)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, "Avaliação de fornecedor salva como rascunho.")
        return redirect("management:supplier-evaluation-detail", pk=saved.pk)
    return render(request, "management/form.html", {"form": form, "title": "Avaliação de fornecedor"})


@roles_required(*SUPPLIER_EVALUATION_ROLES)
@require_POST
def supplier_evaluation_submit(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk)
    _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_ROLES)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        submit_supplier_evaluation(evaluation, request.user, reviewer)
        messages.success(request, "Avaliação enviada ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@roles_required(*SUPPLIER_EVALUATION_REVIEW_ROLES)
@require_POST
def supplier_evaluation_return(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk)
    _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_REVIEW_ROLES)
    try:
        return_supplier_evaluation(evaluation, request.user, reason=_posted_reason(request))
        messages.success(request, "Avaliação devolvida para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@roles_required(*SUPPLIER_EVALUATION_REVIEW_ROLES)
@require_POST
def supplier_evaluation_approve(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk)
    _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_REVIEW_ROLES)
    try:
        approve_supplier_evaluation(evaluation, request.user)
        messages.success(request, "Avaliação aprovada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@roles_required(Role.ADMIN)
@require_POST
def supplier_evaluation_reassign(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk)
    _check_unit(request.user, evaluation.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        reassign_supplier_evaluation(evaluation, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da avaliação alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@login_required
@require_POST
def supplier_evaluation_complete_action(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(_scoped(SupplierEvaluation.objects.all(), request), pk=pk)
    form = SupplierActionCompletionForm(
        request.POST,
        responsible_queryset=reviewer_queryset(
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
        ),
    )
    if form.is_valid():
        try:
            complete_supplier_action(
                evaluation,
                request.user,
                responsible=form.cleaned_data["action_responsible"],
                notes=form.cleaned_data["action_completion_notes"],
                evidence_url=form.cleaned_data["action_evidence_url"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Plano de ação concluído com evidência registrada.")
    else:
        messages.error(request, _form_error_message(form))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@login_required
def settings_overview(request: HttpRequest) -> HttpResponse:
    available = capabilities_for_user(request.user, global_only=True)
    settings_capabilities = {
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
        CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    }
    if not (is_access_administrator(request.user) or available & settings_capabilities):
        raise PermissionDenied
    return render(
        request,
        "management/settings_overview.html",
        {
            "user_count": get_user_model().objects.count(),
            "role_count": AccessRole.objects.filter(active=True).count(),
            "unit_count": OrganizationUnit.objects.filter(active=True).count(),
            "integration_count": GLPIConnection.objects.filter(enabled=True).count(),
            "reference_count": ReferenceValue.objects.filter(active=True).count(),
        },
    )


@global_roles_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_list(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "management/unit_list.html",
        {"units": OrganizationUnit.objects.select_related("parent")},
    )


@global_roles_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_edit(request: HttpRequest, pk=None) -> HttpResponse:
    unit = get_object_or_404(OrganizationUnit, pk=pk) if pk else None
    form = OrganizationUnitForm(request.POST or None, instance=unit)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.unit.saved",
                object_type="OrganizationUnit",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, "Unidade salva.")
        return redirect("management:unit-list")
    return render(request, "management/form.html", {"form": form, "title": "Unidade organizacional"})


@global_roles_required(Role.ADMIN)
def user_list(request: HttpRequest) -> HttpResponse:
    queryset = (
        get_user_model()
        .objects.select_related("identity_metadata")
        .prefetch_related("role_assignments__role", "role_assignments__unit")
        .order_by("first_name", "last_name", "username")
    )
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    source = request.GET.get("source", "").strip()
    role = request.GET.get("role", "").strip()
    unit = request.GET.get("unit", "").strip()
    if query:
        queryset = queryset.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
        )
    if state in {"active", "inactive"}:
        queryset = queryset.filter(is_active=state == "active")
    if source in UserIdentitySource.values:
        queryset = queryset.filter(identity_metadata__source=source)
    if role:
        queryset = queryset.filter(role_assignments__role_id=role)
    if unit == "global":
        queryset = queryset.filter(role_assignments__unit__isnull=True)
    elif unit:
        queryset = queryset.filter(role_assignments__unit_id=unit)
    return render(
        request,
        "management/user_list.html",
        {
            "page": _page(request, queryset.distinct()),
            "query": query,
            "state_filter": state,
            "source_filter": source,
            "role_filter": role,
            "unit_filter": unit,
            "roles": AccessRole.objects.all(),
            "units": OrganizationUnit.objects.all(),
            "identity_sources": UserIdentitySource.choices,
        },
    )


@global_roles_required(Role.ADMIN)
def user_detail(request: HttpRequest, pk) -> HttpResponse:
    user = get_object_or_404(
        get_user_model().objects.select_related("identity_metadata"), pk=pk
    )
    assignments = user.role_assignments.select_related("role", "unit")
    return render(
        request,
        "management/user_detail.html",
        {"managed_user": user, "assignments": assignments},
    )


@global_roles_required(Role.ADMIN)
def responsible_edit(request: HttpRequest, pk=None) -> HttpResponse:
    responsible = get_object_or_404(get_user_model(), pk=pk) if pk else None
    if responsible and responsible.is_superuser:
        raise PermissionDenied("A conta administrativa de contingência não pode ser alterada aqui.")
    form = ResponsibleForm(request.POST or None, instance=responsible)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.user.saved",
                object_type="User",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"username": form.instance.username, "active": form.instance.is_active},
            )
        messages.success(request, "Responsável salvo e disponível nos campos de seleção.")
        return redirect("management:user-detail", pk=form.instance.pk)
    return render(request, "management/form.html", {"form": form, "title": "Usuário"})


@global_roles_required(Role.ADMIN)
def access_role_list(request: HttpRequest) -> HttpResponse:
    roles = AccessRole.objects.annotate(assignment_count=Count("assignments")).prefetch_related(
        "capabilities"
    )
    return render(request, "management/access_role_list.html", {"roles": roles})


@global_roles_required(Role.ADMIN)
def access_role_detail(request: HttpRequest, code: str) -> HttpResponse:
    role = get_object_or_404(
        AccessRole.objects.prefetch_related("capabilities", "assignments__user", "assignments__unit"),
        pk=code,
    )
    grouped = {}
    for capability in role.capabilities.all():
        grouped.setdefault(capability.get_category_display(), []).append(capability)
    return render(
        request,
        "management/access_role_detail.html",
        {"access_role": role, "grouped_capabilities": grouped.items()},
    )


@global_roles_required(Role.ADMIN)
def access_role_edit(request: HttpRequest, code: str | None = None) -> HttpResponse:
    role = get_object_or_404(AccessRole, pk=code) if code else None
    if role and role.protected:
        raise PermissionDenied("Papéis padrão protegidos não podem ser editados.")
    form = AccessRoleForm(request.POST or None, instance=role)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            saved = form.save()
            AuditEvent.append(
                action="settings.role.saved",
                object_type="AccessRole",
                object_id=saved.code,
                actor=request.user,
                after={
                    "name": saved.name,
                    "active": saved.active,
                    "capabilities": list(saved.capabilities.values_list("code", flat=True)),
                },
            )
        messages.success(request, "Papel salvo.")
        return redirect("management:access-role-detail", code=saved.code)
    return render(
        request,
        "management/form.html",
        {"form": form, "title": "Papel de acesso", "description": "Combine capacidades de negócio e aplique o papel por escopo."},
    )


@global_roles_required(Role.ADMIN)
def access_role_clone(request: HttpRequest, code: str) -> HttpResponse:
    source = get_object_or_404(AccessRole.objects.prefetch_related("capabilities"), pk=code)
    initial = {
        "code": f"{source.code}_COPY",
        "name": f"Cópia de {source.name}",
        "description": source.description,
        "active": True,
        "capabilities": source.capabilities.all(),
    }
    form = AccessRoleForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            saved = form.save()
            AuditEvent.append(
                action="settings.role.cloned",
                object_type="AccessRole",
                object_id=saved.code,
                actor=request.user,
                metadata={"source_role": source.code},
            )
        messages.success(request, "Papel clonado.")
        return redirect("management:access-role-detail", code=saved.code)
    return render(request, "management/form.html", {"form": form, "title": "Clonar papel"})


@global_roles_required(Role.ADMIN)
@require_POST
def access_role_deactivate(request: HttpRequest, code: str) -> HttpResponse:
    role = get_object_or_404(AccessRole, pk=code)
    if role.protected:
        raise PermissionDenied("Papéis padrão protegidos não podem ser desativados.")
    with transaction.atomic():
        role.active = False
        role.save(update_fields=["active", "updated_at"])
        AuditEvent.append(
            action="settings.role.deactivated",
            object_type="AccessRole",
            object_id=role.code,
            actor=request.user,
        )
    messages.success(request, "Papel desativado; atribuições e histórico foram preservados.")
    return redirect("management:access-role-detail", code=role.code)


@global_roles_required(Role.ADMIN)
def role_assignment_edit(request: HttpRequest, pk=None) -> HttpResponse:
    assignment = get_object_or_404(RoleAssignment, pk=pk) if pk else None
    if assignment and assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied("Papéis sincronizados pelo LDAP devem ser alterados no diretório.")
    form = RoleAssignmentForm(request.POST or None, instance=assignment)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            item.source = AssignmentSource.LOCAL
            item.full_clean()
            item.save()
            AuditEvent.append(
                action="settings.role-assignment.saved",
                object_type="RoleAssignment",
                object_id=str(item.pk),
                actor=request.user,
                after={
                    "user": item.user_id,
                    "role": item.role_id,
                    "unit": str(item.unit_id) if item.unit_id else None,
                },
            )
        messages.success(request, "Papel atribuído.")
        return redirect("management:user-detail", pk=item.user_id)
    return render(request, "management/form.html", {"form": form, "title": "Atribuição de papel"})


@global_roles_required(Role.ADMIN)
@require_POST
def role_assignment_delete(request: HttpRequest, pk) -> HttpResponse:
    assignment = get_object_or_404(RoleAssignment, pk=pk)
    if assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied("Papéis sincronizados pelo LDAP devem ser alterados no diretório.")
    user_id = assignment.user_id
    before = {
        "user": user_id,
        "role": assignment.role_id,
        "unit": str(assignment.unit_id) if assignment.unit_id else None,
    }
    with transaction.atomic():
        assignment.delete()
        AuditEvent.append(
            action="settings.role-assignment.removed",
            object_type="RoleAssignment",
            object_id=str(pk),
            actor=request.user,
            before=before,
        )
    messages.success(request, "Atribuição local removida.")
    return redirect("management:user-detail", pk=user_id)


@global_roles_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_list(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    queryset = ReferenceValue.objects.all()
    if query:
        queryset = queryset.filter(Q(code__icontains=query) | Q(label__icontains=query))
    return render(
        request,
        "management/reference_value_list.html",
        {"page": _page(request, queryset), "query": query},
    )


@global_roles_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_edit(request: HttpRequest, pk=None) -> HttpResponse:
    value = get_object_or_404(ReferenceValue, pk=pk) if pk else None
    form = ReferenceValueForm(request.POST or None, instance=value)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.reference-value.saved",
                object_type="ReferenceValue",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, "Valor de seleção salvo.")
        return redirect("management:reference-value-list")
    return render(request, "management/form.html", {"form": form, "title": "Valor de seleção"})


@login_required
def topology(request: HttpRequest) -> HttpResponse:
    nodes = scoped_topology_nodes(request.user, TopologyNode.objects.select_related("unit"))
    query = request.GET.get("q", "").strip()
    root_id = request.GET.get("root")
    try:
        depth = min(max(int(request.GET.get("depth", 2)), 1), 6)
    except (TypeError, ValueError):
        depth = 2
    matching_nodes = nodes
    if query:
        matching_nodes = matching_nodes.filter(
            Q(label__icontains=query) | Q(external_id__icontains=query) | Q(external_source__icontains=query)
        )
    root = get_object_or_404(nodes, pk=root_id) if root_id else (matching_nodes.first() or nodes.first())
    node_options = list(matching_nodes.order_by("kind", "label")[:30])
    if root and all(item.pk != root.pk for item in node_options):
        node_options.insert(0, root)
    impacted_services = impacted_business_services(root, visible_nodes=nodes) if root else []
    impacted_processes = impacted_it_processes(root, visible_nodes=nodes) if root else []
    graph = graph_payload(root, max_depth=depth, visible_nodes=nodes) if root else {"nodes": [], "edges": []}
    graph_node_ids = [item["data"]["id"] for item in graph["nodes"]]
    graph_relations = (
        TopologyEdge.objects.filter(source_id__in=graph_node_ids, target_id__in=graph_node_ids)
        .select_related("source", "target")
        .order_by("source__label", "target__label")
        if root
        else TopologyEdge.objects.none()
    )
    related_edges = (
        TopologyEdge.objects.filter(
            Q(source=root) | Q(target=root),
            source_id__in=nodes.values("id"),
            target_id__in=nodes.values("id"),
        ).select_related("source", "target")
        if root
        else TopologyEdge.objects.none()
    )
    return render(
        request,
        "management/topology.html",
        {
            "nodes": node_options,
            "root": root,
            "query": query,
            "depth": depth,
            "graph_relations": graph_relations,
            "related_edges": related_edges,
            "impacted_services": impacted_services,
            "impacted_processes": impacted_processes,
            "can_scope_node": bool(root and root.kind == NodeKind.CI and root.external_source),
            "can_edit_edges": has_role(request.user, CapabilityCode.TOPOLOGY_MANAGE),
        },
    )


@login_required
def topology_graph(request: HttpRequest, pk) -> JsonResponse:
    nodes = scoped_topology_nodes(request.user)
    node = get_object_or_404(nodes, pk=pk)
    try:
        depth = min(max(int(request.GET.get("depth", 2)), 1), 6)
    except (TypeError, ValueError):
        depth = 2
    return JsonResponse(graph_payload(node, max_depth=depth, visible_nodes=nodes))


@login_required
def topology_matrix(request: HttpRequest) -> HttpResponse:
    consumer_query = request.GET.get("consumer", "").strip()
    dependency_query = request.GET.get("dependency", "").strip()
    dependency_kind = request.GET.get("kind", "").strip()
    matrix = dependency_matrix(
        scoped_topology_nodes(request.user),
        consumer_query=consumer_query,
        dependency_query=dependency_query,
        dependency_kind=dependency_kind,
    )
    return render(
        request,
        "management/topology_matrix.html",
        {
            "matrix": matrix,
            "consumer_query": consumer_query,
            "dependency_query": dependency_query,
            "dependency_kind": dependency_kind,
            "dependency_kinds": ((NodeKind.CI, "Item de configuração"), (NodeKind.CONTRACT, "Contrato")),
        },
    )


class _CsvEcho:
    def write(self, value):
        return value


def _safe_csv_cell(value):
    if isinstance(value, str):
        stripped = value.lstrip()
        if value.startswith(("\t", "\r", "\n")) or stripped.startswith(("=", "+", "-", "@")):
            return f"'{value}"
    return value


@login_required
def topology_matrix_export(request: HttpRequest) -> StreamingHttpResponse:
    nodes = scoped_topology_nodes(request.user)
    consumers = nodes.filter(kind__in=[NodeKind.IT_PROCESS, NodeKind.BUSINESS_SERVICE])
    dependencies = nodes.filter(kind__in=[NodeKind.CI, NodeKind.CONTRACT])
    if query := request.GET.get("consumer", "").strip():
        consumers = consumers.filter(label__icontains=query)
    if query := request.GET.get("dependency", "").strip():
        dependencies = dependencies.filter(label__icontains=query)
    if kind := request.GET.get("kind", "").strip():
        if kind in {NodeKind.CI, NodeKind.CONTRACT}:
            dependencies = dependencies.filter(kind=kind)
    relations = (
        TopologyReachability.objects.filter(
            ancestor_id__in=consumers.values("id"),
            descendant_id__in=dependencies.values("id"),
        )
        .select_related("ancestor", "descendant")
        .order_by("ancestor__label", "descendant__label")
    )
    writer = csv.writer(_CsvEcho(), delimiter=";")

    def rows():
        yield "\ufeff" + writer.writerow(
            ["Tipo do consumidor", "Consumidor", "Tipo da dependência", "Dependência", "Profundidade"]
        )
        for item in relations.iterator(chunk_size=1000):
            yield writer.writerow(
                [
                    _safe_csv_cell(item.ancestor.get_kind_display()),
                    _safe_csv_cell(item.ancestor.label),
                    _safe_csv_cell(item.descendant.get_kind_display()),
                    _safe_csv_cell(item.descendant.label),
                    item.depth,
                ]
            )

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="matriz-topologia.csv"'
    return response


@roles_required(CapabilityCode.TOPOLOGY_MANAGE)
def topology_node_scope(request: HttpRequest, pk) -> HttpResponse:
    node = get_object_or_404(
        scoped_topology_nodes(
            request.user,
            roles=(CapabilityCode.TOPOLOGY_MANAGE,),
        )
        .filter(kind=NodeKind.CI)
        .exclude(external_source=""),
        pk=pk,
    )
    form = TopologyNodeScopeForm(request.POST or None, instance=node)
    _limit_form_units(form, request.user, CapabilityCode.TOPOLOGY_MANAGE)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if unit and not has_role(
            request.user,
            CapabilityCode.TOPOLOGY_MANAGE,
            unit_id=str(unit.pk),
        ):
            raise PermissionDenied
        form.save()
        messages.success(request, "Escopo do nó atualizado.")
        return redirect(f"{reverse('management:topology')}?root={node.pk}")
    return render(
        request,
        "management/form.html",
        {"form": form, "title": f"Definir unidade de {node.label}"},
    )


@roles_required(CapabilityCode.TOPOLOGY_MANAGE)
def edge_edit(request: HttpRequest, pk=None) -> HttpResponse:
    allowed_nodes = scoped_topology_nodes(
        request.user,
        roles=(CapabilityCode.TOPOLOGY_MANAGE,),
    )
    edge = (
        get_object_or_404(
            TopologyEdge.objects.select_related("source", "target").filter(
                source_id__in=allowed_nodes.values("id"),
                target_id__in=allowed_nodes.values("id"),
            ),
            pk=pk,
        )
        if pk
        else None
    )
    form = TopologyEdgeForm(request.POST or None, instance=edge)
    form.fields["source"].queryset = allowed_nodes
    form.fields["target"].queryset = allowed_nodes
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(
            request, "Relação atualizada na topologia." if edge else "Relação adicionada à topologia."
        )
        return redirect(f"{reverse('management:topology')}?root={saved.source_id}")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Editar relação" if edge else "Nova relação",
            "submit_confirmation": "Confirma a alteração desta relação de dependência?" if edge else "",
        },
    )


@roles_required(CapabilityCode.TOPOLOGY_MANAGE)
def edge_delete(request: HttpRequest, pk) -> HttpResponse:
    allowed_nodes = scoped_topology_nodes(
        request.user,
        roles=(CapabilityCode.TOPOLOGY_MANAGE,),
    )
    edge = get_object_or_404(
        TopologyEdge.objects.select_related("source", "target").filter(
            source_id__in=allowed_nodes.values("id"),
            target_id__in=allowed_nodes.values("id"),
        ),
        pk=pk,
    )
    if request.method == "POST":
        reason = request.POST.get("reason", "").strip()
        if not reason:
            messages.error(request, "Informe a justificativa para remover a relação.")
        else:
            source_id = edge.source_id
            with transaction.atomic():
                edge = (
                    TopologyEdge.objects.select_for_update()
                    .select_related("source", "target")
                    .get(pk=edge.pk)
                )
                AuditEvent.append(
                    action="TOPOLOGY_EDGE_REMOVED",
                    object_type="governance.topologyedge",
                    object_id=str(edge.pk),
                    actor=request.user,
                    source="WEB",
                    before={
                        "source": str(edge.source_id),
                        "target": str(edge.target_id),
                        "relation": edge.relation,
                        "notes": edge.notes,
                    },
                    metadata={"reason": reason},
                )
                edge.delete()
            messages.success(request, "Relação removida e matriz de alcance recalculada.")
            return redirect(f"{reverse('management:topology')}?root={source_id}")
    return render(
        request,
        "management/confirm_action.html",
        {
            "title": "Remover relação",
            "description": str(edge),
            "warning": "A relação será removida da topologia e o impacto transitivo será recalculado.",
            "submit_label": "Remover relação",
            "cancel_url": f"{reverse('management:topology')}?root={edge.source_id}",
        },
    )


edge_create = edge_edit


RESOURCE_MODELS = {
    PublicationResource.SERVICE: Service,
    PublicationResource.PROCESS: ITProcess,
    PublicationResource.SUPPLIER: Supplier,
    PublicationResource.CONTRACT: Contract,
    PublicationResource.PAGE: InstitutionalPage,
    PublicationResource.NORMATIVE: NormativeInstrument,
    PublicationResource.INDICATOR: PerformanceIndicator,
}


@login_required
def publication_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_publications(request.user).select_related("updated_by", "submitted_by")
    return render(request, "management/publication_list.html", {"page": _page(request, queryset)})


@roles_required(CapabilityCode.PUBLICATIONS_PREPARE)
@require_POST
def publication_prepare(request: HttpRequest, resource_type: str, pk) -> HttpResponse:
    model = RESOURCE_MODELS.get(resource_type)
    if not model:
        raise PermissionDenied
    resource = get_object_or_404(model, pk=pk)
    try:
        publication = prepare_draft(resource, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        if isinstance(resource, NormativeInstrument):
            return redirect("management:normative-detail", pk=resource.pk)
        return redirect("management:publication-list")
    messages.success(request, "Rascunho criado com os campos públicos autorizados.")
    return redirect("management:publication-detail", pk=publication.pk)


@login_required
def publication_detail(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(
        scoped_publications(request.user)
        .select_related("reviewer", "submitted_by", "returned_by")
        .prefetch_related("snapshots"),
        pk=pk,
    )
    unit_id = publication_unit_id(publication)
    form = PublicationDraftForm(request.POST or None, instance=publication)
    can_override_owner = has_role(
        request.user,
        Role.ADMIN,
        unit_id=unit_id,
    )
    if request.method == "POST":
        if publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED} or not has_role(
            request.user,
            CapabilityCode.PUBLICATIONS_PREPARE,
            unit_id=unit_id,
        ):
            raise PermissionDenied
        if publication.updated_by_id != request.user.pk and not can_override_owner:
            raise PermissionDenied("Somente o editor atual pode alterar este rascunho.")
        if form.is_valid():
            item = form.save(commit=False)
            item.updated_by = request.user
            item.save()
            messages.success(request, "Rascunho atualizado.")
            return redirect("management:publication-detail", pk=publication.pk)
    workflow = _workflow_actions(
        request.user,
        state=publication.state,
        reviewer=publication.reviewer,
        review_state=PublicationState.REVIEW,
        roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
        unit_id=unit_id,
        can_edit=(
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and (publication.updated_by_id == request.user.pk or can_override_owner)
        ),
        can_submit=(
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and (publication.updated_by_id == request.user.pk or can_override_owner)
        ),
        exclude_user_ids={publication.submitted_by_id or request.user.pk},
    )
    current_snapshot = publication.snapshots.filter(withdrawn_at__isnull=True).order_by("-revision").first()
    current_payload = current_snapshot.payload if current_snapshot else {}
    payload_diff = [
        {
            "field": key,
            "before": current_payload.get(key),
            "after": publication.draft_payload.get(key),
        }
        for key in sorted(set(current_payload) | set(publication.draft_payload))
        if current_payload.get(key) != publication.draft_payload.get(key)
    ]
    return render(
        request,
        "management/publication_detail.html",
        {
            "publication": publication,
            "form": form,
            "workflow": workflow,
            "current_snapshot": current_snapshot,
            "payload_diff": payload_diff,
        },
    )


@roles_required(CapabilityCode.PUBLICATIONS_PREPARE)
@require_POST
def publication_submit(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
            unit_id=publication_unit_id(publication),
            exclude_user_ids={request.user.pk},
        )
        submit_for_review(publication, request.user, reviewer)
        messages.success(request, "Rascunho enviado para revisão.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@roles_required(CapabilityCode.PUBLICATIONS_REVIEW)
@require_POST
def publication_return(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    try:
        return_for_revision(publication, request.user, reason=_posted_reason(request))
        messages.success(request, "Publicação devolvida ao editor.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)


@roles_required(CapabilityCode.PUBLICATIONS_REVIEW)
@require_POST
def publication_approve(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    try:
        approve(publication, request.user)
        messages.success(request, "Versão aprovada e publicada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@roles_required(Role.ADMIN)
@require_POST
def publication_reassign(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    _check_unit(request.user, publication_unit_id(publication), Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
            unit_id=publication_unit_id(publication),
            exclude_user_ids={publication.submitted_by_id},
        )
        reassign_publication(publication, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da publicação alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)


@roles_required(CapabilityCode.PUBLICATIONS_REVIEW)
@require_POST
def publication_withdraw(request: HttpRequest, pk) -> HttpResponse:
    try:
        withdraw(
            get_object_or_404(Publication, pk=pk),
            request.user,
            reason=_posted_reason(request),
        )
        messages.success(request, "Publicação retirada do portal.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)


@global_roles_required(CapabilityCode.CONTRACT_IMPORT_MANAGE)
def import_upload(request: HttpRequest) -> HttpResponse:
    form = ImportUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        uploaded = form.cleaned_data["file"]
        try:
            with transaction.atomic():
                batch = create_import_upload(uploaded.read(), uploaded.name, request.user)
                job, _ = BackgroundJob.enqueue(
                    "contract.stage_import",
                    {"batch_id": str(batch.pk)},
                    unique_key=f"contract-stage:{batch.pk}",
                    priority=25,
                )
        except ValidationError as exc:
            form.add_error("file", exc)
        else:
            messages.success(
                request,
                format_html(
                    'Arquivo recebido e validação enfileirada. <a href="{}">Acompanhar trabalho</a>.',
                    reverse("management:job-detail", args=[job.pk]),
                ),
            )
            return redirect("management:import-detail", pk=batch.pk)
    return render(
        request,
        "management/form.html",
        {
            "cancel_url": reverse("management:import-list"),
            "description": "Envie o arquivo CSV para validação antes de aplicar os dados contratuais.",
            "eyebrow": "Operação · Importações",
            "form": form,
            "submit_label": "Enviar para validação",
            "title": "Importar contratos",
        },
    )


@login_required
def import_list(request: HttpRequest) -> HttpResponse:
    can_view_contract_imports = has_role(
        request.user,
        CapabilityCode.CONTRACT_IMPORT_VIEW,
        CapabilityCode.CONTRACT_IMPORT_MANAGE,
        unit_id="",
    )
    can_view_scf_imports = can_import_catalog(request.user)
    if not can_view_contract_imports and not can_view_scf_imports:
        raise PermissionDenied

    projections = []
    projection_fields = (
        "id",
        "created_at",
        "original_name",
        "status",
        "summary",
        "uploaded_by_name",
        "import_kind",
        "import_type",
        "import_version",
    )
    if can_view_contract_imports:
        projections.append(
            ImportBatch.objects.annotate(
                import_kind=Value("contract", output_field=CharField()),
                import_type=Value("Contratos", output_field=CharField()),
                import_version=Value("", output_field=CharField()),
                uploaded_by_name=F("uploaded_by__username"),
            )
            .values(*projection_fields)
            .order_by()
        )
    if can_view_scf_imports:
        projections.append(
            SCFCatalogImport.objects.annotate(
                import_kind=Value("scf", output_field=CharField()),
                import_type=Value("Catálogo SCF", output_field=CharField()),
                import_version=F("detected_version"),
                uploaded_by_name=F("uploaded_by__username"),
            )
            .values(*projection_fields)
            .order_by()
        )

    imports = projections[0]
    if len(projections) == 2:
        imports = imports.union(projections[1], all=True)
    page = Paginator(imports.order_by("-created_at"), 30).get_page(request.GET.get("page"))
    contract_status_labels = dict(ImportStatus.choices)
    scf_status_labels = dict(CatalogImportStatus.choices)
    for item in page.object_list:
        if item["import_kind"] == "contract":
            row_count = item["summary"].get("rows")
            item["detail_url"] = reverse("management:import-detail", args=[item["id"]])
            item["status_label"] = contract_status_labels[item["status"]]
            item["summary"] = f"{row_count} linhas" if row_count is not None else "—"
        else:
            control_count = item["summary"].get("controls")
            summary_parts = []
            if item["import_version"]:
                summary_parts.append(f"SCF {item['import_version']}")
            if control_count is not None:
                summary_parts.append(f"{control_count} controles")
            item["detail_url"] = reverse("management:scf-import-detail", args=[item["id"]])
            item["status_label"] = scf_status_labels[item["status"]]
            item["summary"] = " · ".join(summary_parts) or "—"
        item["type"] = item["import_type"]
        item["uploaded_by"] = item["uploaded_by_name"]

    return render(
        request,
        "management/import_list.html",
        {
            "can_import_contracts": has_role(
                request.user,
                CapabilityCode.CONTRACT_IMPORT_MANAGE,
                unit_id="",
            ),
            "can_import_scf": can_view_scf_imports,
            "page": page,
        },
    )


@global_roles_required(
    CapabilityCode.CONTRACT_IMPORT_VIEW,
    CapabilityCode.CONTRACT_IMPORT_MANAGE,
)
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    batch = get_object_or_404(ImportBatch, pk=pk)
    row_status = request.GET.get("row_status", "").strip()
    rows = batch.rows.select_related("contract")
    if row_status in ImportRowStatus.values:
        rows = rows.filter(status=row_status)
    page = Paginator(rows, 30).get_page(request.GET.get("page"))
    return render(
        request,
        "management/import_detail.html",
        {
            "batch": batch,
            "page": page,
            "row_status": row_status,
            "row_status_choices": ImportRowStatus.choices,
        },
    )


@global_roles_required(CapabilityCode.CONTRACT_IMPORT_MANAGE)
@require_POST
def import_confirm(request: HttpRequest, pk) -> HttpResponse:
    batch = get_object_or_404(ImportBatch, pk=pk)
    if batch.status != ImportStatus.VALIDATED or batch.rows.filter(status="INVALID").exists():
        messages.error(request, "O lote não está validado ou contém linhas inválidas.")
    else:
        job, _ = BackgroundJob.enqueue(
            "contract.import_batch",
            {"batch_id": str(batch.pk)},
            unique_key=f"contract-import:{batch.pk}",
            priority=30,
        )
        messages.success(
            request,
            format_html(
                'Importação colocada na fila. <a href="{}">Acompanhar trabalho</a>.',
                reverse("management:job-detail", args=[job.pk]),
            ),
        )
    return redirect("management:import-detail", pk=pk)


@global_roles_required(CapabilityCode.AUDIT_VIEW)
def audit_list(request: HttpRequest) -> HttpResponse:
    queryset = AuditEvent.objects.select_related("actor")
    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(
            Q(action__icontains=query)
            | Q(object_type__icontains=query)
            | Q(actor_identifier__icontains=query)
        )
    return render(request, "management/audit_list.html", {"page": _page(request, queryset), "query": query})


@global_roles_required(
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
            connection_id = (
                str(job.payload.get("connection_id", "")) if isinstance(job.payload, dict) else ""
            )
            if connection_id in connection_ids and connection_id not in latest_by_connection:
                latest_by_connection[connection_id] = job
                if len(latest_by_connection) == len(connection_ids):
                    break
    for connection in connections:
        connection.latest_job = latest_by_connection.get(str(connection.pk))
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
        conflicts = conflicts.filter(connection_id=connection_filter)
    return render(
        request,
        "management/integration_list.html",
        {
            "connections": connections,
            "conflict_page": Paginator(conflicts, 30).get_page(request.GET.get("page")),
            "query": query,
            "connection_filter": connection_filter,
        },
    )


@global_roles_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
def integration_edit(request: HttpRequest, pk=None) -> HttpResponse:
    connection = get_object_or_404(GLPIConnection, pk=pk) if pk else None
    form = GLPIConnectionForm(request.POST or None, instance=connection)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Conexão GLPI salva.")
        return redirect("management:integration-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Conexão GLPI",
            "description": "Selecione a versão para informar somente as credenciais compatíveis.",
            "form_kind": "glpi",
            "form_version": request.POST.get("version") or (connection.version if connection else "11"),
            "cancel_url": reverse("management:integration-list"),
        },
    )


@global_roles_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
@require_POST
def integration_test(request: HttpRequest, pk) -> HttpResponse:
    connection = get_object_or_404(GLPIConnection, pk=pk)
    client = client_for(connection)
    try:
        client.list(SYNC_RESOURCES[0][1], start=0, limit=1)
    except Exception as exc:
        connection.last_error = str(exc)[:8000]
        connection.save(update_fields=["last_error", "updated_at"])
        messages.error(request, f"Falha no teste de conexão: {exc}")
    else:
        connection.last_error = ""
        connection.save(update_fields=["last_error", "updated_at"])
        AuditEvent.append(
            action="GLPI_CONNECTION_TESTED",
            object_type="integrations.glpiconnection",
            object_id=str(connection.pk),
            actor=request.user,
            source="WEB",
            after={"success": True, "version": connection.version},
        )
        messages.success(request, "Conexão e autenticação validadas com sucesso.")
    finally:
        close_client(client)
    return redirect("management:integration-list")


@global_roles_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
@require_POST
def integration_sync(request: HttpRequest, pk) -> HttpResponse:
    connection = get_object_or_404(GLPIConnection, pk=pk)
    if not connection.enabled:
        messages.error(request, "A conexão está desabilitada.")
        return redirect("management:integration-list")
    job, _ = BackgroundJob.enqueue(
        "glpi.sync_connection",
        {"connection_id": str(connection.pk)},
        unique_key=f"glpi-manual:{connection.pk}:{request.request_id}",
        priority=20,
    )
    messages.success(
        request,
        format_html(
            'Sincronização enfileirada. <a href="{}">Acompanhar trabalho</a>.',
            reverse("management:job-detail", args=[job.pk]),
        ),
    )
    return redirect("management:integration-list")


@global_roles_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
)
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
        {"mapping": mapping, "comparison": comparison},
    )


@global_roles_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
@require_POST
def integration_reconcile(request: HttpRequest, pk, choice: str) -> HttpResponse:
    mapping = get_object_or_404(
        ExternalMapping.objects.select_related("connection"), pk=pk, state=SyncState.CONFLICT
    )
    if choice not in {"local", "external"}:
        raise Http404
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Marque a confirmação explícita antes de conciliar o conflito.")
        return redirect("management:integration-mapping-detail", pk=pk)
    if choice == "local" and mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
        messages.error(request, "Conexões somente leitura não podem enviar dados ao GLPI.")
        return redirect("management:integration-mapping-detail", pk=pk)
    job, _ = BackgroundJob.enqueue(
        "glpi.reconcile_mapping",
        {"mapping_id": str(mapping.pk), "choice": choice},
        unique_key=f"glpi-reconcile:{mapping.pk}:{mapping.updated_at.isoformat()}:{choice}",
        priority=15,
    )
    messages.success(
        request,
        format_html(
            'Conciliação colocada na fila. <a href="{}">Acompanhar trabalho</a>.',
            reverse("management:job-detail", args=[job.pk]),
        ),
    )
    return redirect("management:integration-mapping-detail", pk=pk)
