from __future__ import annotations

import csv
import re
from datetime import date, timedelta
from functools import wraps
from uuid import UUID

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    CharField,
    Count,
    F,
    Max,
    OuterRef,
    Prefetch,
    ProtectedError,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.forms import modelform_factory
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from compliance.models import (
    CatalogImportStatus,
    ProgramControl,
    SCFCatalogImport,
    SCFCatalogRelease,
)
from compliance.permissions import can_import_catalog
from core.list_filters import choice_filter, date_filter, list_filter_context, search_filter
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
    JobStatus,
    Notification,
    NotificationSeverity,
    OrganizationUnit,
    Role,
    RoleAssignment,
    UserIdentitySource,
)
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    active_unit_scope_id,
    capabilities_for_user,
    globally_scoped,
    has_role,
    is_access_administrator,
    permitted_unit_ids,
    scope_queryset,
)
from core.spreadsheets import neutralize_spreadsheet_cell
from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY, available_management_units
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
    GovernanceProfileForm,
    GovernanceRiskForm,
    GuidingDocumentForm,
    GuidingDocumentRevisionForm,
    ICTObjectiveAlignmentForm,
    ICTPlanRevisionForm,
    ICTStrategicObjectiveVersionForm,
    ImportUploadForm,
    IndicatorMeasurementForm,
    InstitutionalIndicatorTargetForm,
    InstitutionalObjectiveVersionForm,
    InstitutionalThemeForm,
    InstitutionalPageForm,
    ITProcessForm,
    OrganizationUnitForm,
    PerformanceIndicatorForm,
    PlanningActionUpdateForm,
    PlanningBudgetExecutionForm,
    PlanningCycleForm,
    PlanningDecisionForm,
    PlanningFoundationForm,
    PlanningGuidingDocumentForm,
    PlanningIndicatorMeasurementForm,
    PlanningLegacyPlanForm,
    PlanningNeedAlignmentForm,
    PlanningNeedCampaignForm,
    PlanningNeedForm,
    PlanningObjectiveUpdateForm,
    PlanningRecorderForm,
    PlanningRiskUpdateForm,
    PlanningSignedArtifactForm,
    PlanningTeamMemberForm,
    PublicationDraftForm,
    ReferenceValueForm,
    ResponsibleForm,
    ReviewerAssignmentForm,
    RiskPolicyForm,
    RoleAssignmentForm,
    ServiceForm,
    StyledModelForm,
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
    GovernanceRisk,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ImportBatch,
    ImportRowStatus,
    ImportStatus,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    InstitutionalPage,
    ITProcess,
    Lifecycle,
    MeasurementResult,
    MeasurementState,
    NodeKind,
    ObjectiveStatus,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionUpdate,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningBudgetExecution,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningFoundationSection,
    PlanningFoundationState,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningIndicatorCommitment,
    PlanningIndicatorMeasurement,
    PlanningMilestone,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningPersonnelAction,
    PlanningPlanSection,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskUpdate,
    PlanningStrategicTheme,
    PlanningSWOTItem,
    PlanningTeamMember,
    PlanningVisibility,
    Publication,
    PublicationResource,
    PublicationState,
    ReferenceValue,
    ReferenceValueKind,
    RenewalState,
    RiskPolicy,
    RiskPolicyState,
    RiskStatus,
    Service,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.contracts import scoped_suppliers
from governance.services.dashboard import (
    _critical_contracts_requiring_action,
    _with_contract_renewal_state,
    _with_indicator_result,
    build_management_dashboard,
)
from governance.services.guiding_documents import (
    approve_revision,
    clone_institutional_content,
    inspect_guiding_document_pdf,
    reassign_revision,
    return_revision,
    revoke_revision,
    submit_revision,
)
from governance.services.imports import create_import_upload
from governance.services.objectives import objective_catalog, objective_dashboard_summary, objective_for_user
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
    visible_contract_reviews,
)
from governance.services.planning import (
    applicable_indicator_commitments,
    can_update_monitoring_item,
    can_view_cycle,
    clone_annual_cycle,
    close_need_campaign,
    consolidate_need_campaign,
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    ensure_cycle_manager,
    ensure_cycle_update_scope,
    ensure_monitor_contributor,
    ensure_need_campaign_collecting,
    ensure_need_contributor,
    initialize_cycle,
    need_contributor_units,
    open_need_campaign,
    override_need_rank,
    register_legacy_plan,
    scoped_planning_cycles,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    sync_indicator_commitment,
    triage_need,
    upload_signed_artifact,
    visible_indicator_commitments,
    visible_indicator_measurements,
    visible_indicator_measurements_for_units,
    withdraw_artifact,
)
from governance.services.publication import (
    approve,
    can_prepare_resource,
    has_publication_capability,
    prepare_draft,
    publication_unit_id,
    reassign_publication,
    resource_payload,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.review_support import reviewer_queryset
from governance.services.risks import (
    approve_risk_policy,
    ensure_risk_treatment_owner,
    record_risk_snapshot,
    risk_control_posture,
    set_risk_controls,
)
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


def _error_message(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return "; ".join(message for messages_list in exc.message_dict.values() for message in messages_list)
    return "; ".join(exc.messages)


def _form_error_message(form) -> str:
    return "; ".join(str(message) for messages_list in form.errors.values() for message in messages_list)


def _planning_has_scope(user, cycle: PlanningCycle, capability: str) -> bool:
    if user.is_superuser:
        return True
    if cycle.scope == "INSTITUTIONAL":
        return has_role(user, capability, unit_id="")
    unit_ids = cycle.covered_units.values_list("pk", flat=True)
    return all(has_role(user, capability, unit_id=str(unit_id)) for unit_id in unit_ids)


def _planning_can_manage(user, cycle: PlanningCycle) -> bool:
    try:
        ensure_cycle_manager(user, cycle)
    except PermissionDenied:
        return False
    return True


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
    scoped_unit_id = "" if unit_id is None else str(unit_id)
    if not has_role(user, *required, unit_id=scoped_unit_id):
        raise PermissionDenied


@login_required
@require_POST
def management_unit_scope_select(request: HttpRequest) -> HttpResponse:
    selected_id = request.POST.get("unit", "").strip()
    if selected_id:
        try:
            UUID(selected_id)
        except ValueError as exc:
            raise Http404("Unidade fora do escopo disponível.") from exc
        selected = available_management_units(request.user).filter(pk=selected_id).first()
        if selected is None:
            raise Http404("Unidade fora do escopo disponível.")
        request.session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(selected.pk)
    else:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)

    target = request.POST.get("next", "").strip()
    if not target or not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = reverse("management:dashboard")
    return redirect(target)


@login_required
def dashboard(request: HttpRequest) -> HttpResponse:
    selected = getattr(request, "management_unit_scope", None)
    context = build_management_dashboard(request.user, str(selected.pk) if selected else "")
    return render(request, "management/dashboard.html", context)


@login_required
def notification_list(request: HttpRequest) -> HttpResponse:
    notifications = Notification.objects.filter(recipient=request.user)
    query = request.GET.get("q", "").strip()
    read_state = request.GET.get("read", "").strip()
    severity = request.GET.get("severity", "").strip()
    if read_state not in {"", "unread", "read"}:
        read_state = ""
    if severity not in {"", *NotificationSeverity.values}:
        severity = ""
    if query:
        notifications = notifications.filter(
            Q(title__icontains=query) | Q(message__icontains=query)
        )
    if read_state == "unread":
        notifications = notifications.filter(read_at__isnull=True)
    elif read_state == "read":
        notifications = notifications.filter(read_at__isnull=False)
    if severity:
        notifications = notifications.filter(severity=severity)
    page = _page(request, notifications)
    filters = list_filter_context(
        clear_url=reverse("management:notification-list"),
        total=page.paginator.count,
        filter_id="notification-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Título ou mensagem"),
            choice_filter(
                "read",
                "Leitura",
                read_state,
                [("unread", "Não lidas"), ("read", "Lidas")],
                empty_label="Todas",
            ),
            choice_filter(
                "severity",
                "Severidade",
                severity,
                NotificationSeverity.choices,
                empty_label="Todas as severidades",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            {"unread": "não lidas", "read": "lidas"}.get(read_state),
            dict(NotificationSeverity.choices).get(severity),
        ],
    )
    return render(
        request,
        "management/notification_list.html",
        {"page": page, "query": query, "read_state": read_state, "severity": severity, **filters},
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
    focus = request.GET.get("focus", "").strip()
    lifecycle = request.GET.get("lifecycle", "").strip()
    if focus not in {"", "active", "high", "critical"}:
        focus = ""
    if lifecycle not in {"", *Lifecycle.values}:
        lifecycle = ""
    if query:
        queryset = queryset.filter(Q(name__icontains=query) | Q(description__icontains=query))
    if lifecycle:
        queryset = queryset.filter(lifecycle=lifecycle)
    if focus == "active":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE)
    elif focus == "high":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"])
    elif focus == "critical":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality="CRITICAL")
    page = _page(request, queryset)
    labels = {"active": "serviços ativos", "high": "serviços altos ou críticos", "critical": "serviços críticos"}
    filters = list_filter_context(
        clear_url=reverse("management:service-list"),
        total=page.paginator.count,
        filter_id="service-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Nome ou descrição"),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Ativos"),
                    ("high", "Ativos altos ou críticos"),
                    ("critical", "Ativos críticos"),
                ],
                empty_label="Catálogo completo",
            ),
            choice_filter(
                "lifecycle",
                "Ciclo de vida",
                lifecycle,
                Lifecycle.choices,
                empty_label="Todos os ciclos",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(Lifecycle.choices).get(lifecycle),
        ],
    )
    return render(
        request,
        "management/service_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "lifecycle": lifecycle,
            **filters,
        },
    )


@roles_required(CapabilityCode.SERVICES_MANAGE)
def service_create(request: HttpRequest) -> HttpResponse:
    form = ServiceForm(request.POST or None)
    _limit_form_units(form, request.user, CapabilityCode.SERVICES_MANAGE)
    if request.method == "POST" and form.is_valid():
        service = form.save()
        messages.success(request, "Serviço criado.")
        return redirect("management:service-detail", pk=service.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Novo serviço",
            "cancel_url": reverse("management:service-list"),
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Editar {service.name}",
            "cancel_url": reverse("management:service-detail", args=[service.pk]),
        },
    )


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
    focus = request.GET.get("focus", "").strip()
    lifecycle = request.GET.get("lifecycle", "").strip()
    if focus not in {"", "active", "high", "critical", "overdue"}:
        focus = ""
    if lifecycle not in {"", *Lifecycle.values}:
        lifecycle = ""
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(purpose__icontains=query)
        )
    if lifecycle:
        queryset = queryset.filter(lifecycle=lifecycle)
    if focus == "active":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE)
    elif focus == "high":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality__in=["HIGH", "CRITICAL"])
    elif focus == "critical":
        queryset = queryset.filter(lifecycle=Lifecycle.ACTIVE, criticality="CRITICAL")
    elif focus == "overdue":
        queryset = queryset.exclude(lifecycle=Lifecycle.RETIRED).filter(
            next_review__lt=timezone.localdate()
        )
    page = _page(request, queryset)
    labels = {
        "active": "processos ativos",
        "high": "processos altos ou críticos",
        "critical": "processos críticos",
        "overdue": "processos com revisão vencida",
    }
    filters = list_filter_context(
        clear_url=reverse("management:process-list"),
        total=page.paginator.count,
        filter_id="process-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, nome, descrição ou finalidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Ativos"),
                    ("high", "Ativos altos ou críticos"),
                    ("critical", "Ativos críticos"),
                    ("overdue", "Revisão vencida"),
                ],
                empty_label="Catálogo completo",
            ),
            choice_filter(
                "lifecycle",
                "Ciclo de vida",
                lifecycle,
                Lifecycle.choices,
                empty_label="Todos os ciclos",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(Lifecycle.choices).get(lifecycle),
        ],
    )
    return render(
        request,
        "management/process_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "lifecycle": lifecycle,
            **filters,
        },
    )


@roles_required(CapabilityCode.PROCESSES_MANAGE)
def process_create(request: HttpRequest) -> HttpResponse:
    form = _process_form(request)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            process = form.save()
        messages.success(request, "Processo criado.")
        return redirect("management:process-detail", pk=process.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Novo processo",
            "cancel_url": reverse("management:process-list"),
        },
    )


@login_required
def process_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_risks = scope_queryset(GovernanceRisk.objects.all(), request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    visible_plans = scope_queryset(ContinuityPlan.objects.all(), request.user)
    process = get_object_or_404(
        scope_queryset(
            ITProcess.objects.select_related("unit", "owner", "category", "parent").prefetch_related(
                Prefetch("subprocesses", queryset=visible_processes),
                Prefetch("risks", queryset=visible_risks),
                Prefetch("indicators", queryset=visible_indicators),
                Prefetch("continuity_plans", queryset=visible_plans),
            ),
            request.user,
        ),
        pk=pk,
    )
    process.objectives_for_display = [
        objective
        for objective in objective_catalog(request.user)
        if objective.display_definition
        and any(item.pk == process.pk for item in objective.display_definition.processes.all())
    ]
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
        {
            "form": form,
            "title": f"Editar {process.name}",
            "cancel_url": reverse("management:process-detail", args=[process.pk]),
        },
    )


@login_required
def page_list(request: HttpRequest) -> HttpResponse:
    if not (
        has_role(request.user, CapabilityCode.PAGES_MANAGE, unit_id="")
        or has_role(request.user, CapabilityCode.PUBLICATIONS_REVIEW, unit_id="")
        or has_role(request.user, Role.AUDITOR, unit_id="")
    ):
        raise PermissionDenied
    queryset = InstitutionalPage.objects.all()
    query = request.GET.get("q", "").strip()
    active = request.GET.get("active", "").strip()
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        queryset = queryset.filter(
            Q(title__icontains=query)
            | Q(slug__icontains=query)
            | Q(summary__icontains=query)
            | Q(body__icontains=query)
        )
    if active:
        queryset = queryset.filter(active=active == "yes")
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:page-list"),
        total=page.paginator.count,
        filter_id="page-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Título, slug ou conteúdo"),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativas"), ("no", "Inativas")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            {"yes": "páginas ativas", "no": "páginas inativas"}.get(active),
        ],
    )
    return render(
        request,
        "management/page_list.html",
        {"pages": page, "page": page, "query": query, "active": active, **filters},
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Página institucional",
            "cancel_url": reverse("management:page-list"),
        },
    )


@login_required
def supplier_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_suppliers(request.user)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "visible", "blocked"}:
        focus = ""
    if status not in {"", *SupplierStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(legal_name__icontains=query) | Q(trade_name__icontains=query) | Q(cnpj__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if focus == "blocked":
        queryset = queryset.filter(status=SupplierStatus.BLOCKED)
    page = _page(request, queryset)
    focus_labels = {
        "visible": "todos os fornecedores visíveis",
        "blocked": "fornecedores impedidos",
    }
    filters = list_filter_context(
        clear_url=reverse("management:supplier-list"),
        total=page.paginator.count,
        filter_id="supplier-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Razão social, nome fantasia ou CNPJ",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [("visible", "Visíveis no meu escopo"), ("blocked", "Impedidos")],
                empty_label="Todos no meu escopo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                SupplierStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            focus_labels.get(focus),
            dict(SupplierStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/supplier_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@global_roles_required(CapabilityCode.SUPPLIERS_MANAGE)
def supplier_create(request: HttpRequest) -> HttpResponse:
    form = SupplierForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        supplier = form.save()
        messages.success(request, "Fornecedor criado.")
        return redirect("management:supplier-detail", pk=supplier.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Novo fornecedor",
            "cancel_url": reverse("management:supplier-list"),
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Editar {supplier.legal_name}",
            "cancel_url": reverse("management:supplier-detail", args=[supplier.pk]),
        },
    )


@login_required
def contract_list(request: HttpRequest) -> HttpResponse:
    today = timezone.localdate()
    renewal_settings = GovernanceSettings.load()
    queryset = _with_contract_renewal_state(
        scope_queryset(
            Contract.objects.select_related("supplier", "unit").prefetch_related("assignments"), request.user
        ),
        today=today,
        settings=renewal_settings,
    )
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    horizon = request.GET.get("horizon", "").strip()
    focus = request.GET.get("focus", "").strip()
    if state not in {"", *RenewalState.values}:
        state = ""
    if horizon not in {"", "90", "180", "365"}:
        horizon = ""
    if focus not in {"", "active", "action-required", "critical-action"}:
        focus = ""
    if query:
        queryset = queryset.filter(
            Q(number__icontains=query) | Q(object__icontains=query) | Q(supplier__legal_name__icontains=query)
        )
    if focus in {"active", "action-required", "critical-action"}:
        queryset = queryset.filter(active=True)
    if focus == "action-required":
        queryset = queryset.filter(
            _dashboard_renewal_state__in=[
                RenewalState.START,
                RenewalState.URGENT,
                RenewalState.EXPIRED,
                RenewalState.NO_DATE,
            ]
        )
    elif focus == "critical-action":
        queryset = _critical_contracts_requiring_action(
            queryset,
            services=scope_queryset(Service.objects.all(), request.user),
        )
    if state:
        queryset = queryset.filter(_dashboard_renewal_state=state)
    if horizon:
        queryset = queryset.filter(
            current_end_date__gte=today,
            current_end_date__lte=today + timedelta(days=int(horizon)),
        )
    summary_value = queryset.aggregate(value=Sum("current_value"))["value"]
    page = _page(request, queryset)
    focus_labels = {
        "active": "contratos ativos",
        "action-required": "contratos ativos que exigem ação de renovação",
        "critical-action": "contratos críticos que exigem ação",
    }
    horizon_labels = {
        "90": "vigência nos próximos 90 dias",
        "180": "vigência nos próximos 180 dias",
        "365": "vigência nos próximos 365 dias",
    }
    filters = list_filter_context(
        clear_url=reverse("management:contract-list"),
        total=page.paginator.count,
        filter_id="contract-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Número, objeto ou fornecedor",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Ativos"),
                    ("action-required", "Ativos que exigem ação"),
                    ("critical-action", "Críticos que exigem ação"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "state",
                "Situação da renovação",
                state,
                RenewalState.choices,
                empty_label="Todas as situações",
            ),
            choice_filter(
                "horizon",
                "Horizonte da vigência",
                horizon,
                [("90", "Próximos 90 dias"), ("180", "Próximos 180 dias"), ("365", "Próximos 365 dias")],
                empty_label="Todas as vigências",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            focus_labels.get(focus),
            dict(RenewalState.choices).get(state),
            horizon_labels.get(horizon),
        ],
    )
    return render(
        request,
        "management/contract_list.html",
        {
            "page": page,
            "query": query,
            "state": state,
            "horizon": horizon,
            "focus": focus,
            "filter_summary": summary_value,
            "filter_summary_label": "Valor vigente do conjunto",
            "filter_summary_format": "currency",
            "has_filter_summary": bool(query or focus or state or horizon),
            **filters,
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Novo contrato",
            "cancel_url": reverse("management:contract-list"),
        },
    )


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
            ),
            request.user,
        ),
        pk=pk,
    )
    performance_reviews = list(
        visible_contract_reviews(
            ContractPerformanceReview.objects.filter(contract=contract)
            .select_related(
                "prepared_by",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
            )
            .prefetch_related("measurements"),
            request.user,
            {str(contract.unit_id)},
        )
    )
    _attach_contract_review_workflows(request.user, performance_reviews)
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
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Editar {contract.display_number}",
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
        },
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": success_message,
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
        },
    )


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


def _attach_contract_review_workflows(user, reviews) -> None:
    writable_units: dict[object, bool] = {}
    for review in reviews:
        unit_id = review.contract.unit_id
        can_write = writable_units.setdefault(
            unit_id,
            has_role(user, *CONTRACT_WRITE_ROLES, unit_id=str(unit_id)),
        )
        review.workflow = _workflow_actions(
            user,
            state=review.state,
            reviewer=review.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=CONTRACT_REVIEW_ROLES,
            unit_id=unit_id,
            can_edit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == user.pk
                and can_write
            ),
            can_submit=(
                review.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and review.prepared_by_id == user.pk
                and can_write
            ),
            exclude_user_ids={review.prepared_by_id},
        )


@login_required
def contract_review_list(request: HttpRequest) -> HttpResponse:
    visible_contracts = scope_queryset(
        Contract.objects.select_related("supplier", "unit"),
        request.user,
    )
    visible_unit_ids = {
        str(value) for value in visible_contracts.values_list("unit_id", flat=True)
    }
    reviews = visible_contract_reviews(
        ContractPerformanceReview.objects.filter(
            contract__in=visible_contracts,
        ).select_related(
            "contract__supplier",
            "contract__unit",
            "prepared_by",
            "reviewer",
            "submitted_by",
            "returned_by",
            "approved_by",
        ),
        request.user,
        visible_unit_ids,
    )

    selected_state = request.GET.get("state", "").strip()
    selected_unit = request.GET.get("unit", "").strip()
    selected_contract = request.GET.get("contract", "").strip()
    selected_month = request.GET.get("month", "").strip()
    mine_value = request.GET.get("mine")
    mine = not is_access_administrator(request.user) if mine_value is None else mine_value == "1"

    if mine:
        reviews = reviews.filter(Q(prepared_by=request.user) | Q(reviewer=request.user))
    if selected_state in MeasurementState.values:
        reviews = reviews.filter(state=selected_state)
    else:
        selected_state = ""
    if selected_unit in visible_unit_ids:
        reviews = reviews.filter(contract__unit_id=selected_unit)
    else:
        selected_unit = ""
    try:
        selected_contract_uuid = UUID(selected_contract) if selected_contract else None
    except ValueError:
        selected_contract_uuid = None
        selected_contract = ""
    if selected_contract_uuid and visible_contracts.filter(pk=selected_contract_uuid).exists():
        reviews = reviews.filter(contract_id=selected_contract_uuid)
    else:
        selected_contract = ""
    month_match = re.fullmatch(r"(\d{4})-(\d{2})", selected_month)
    if month_match and 1 <= int(month_match.group(2)) <= 12:
        reviews = reviews.filter(
            reference_month__year=int(month_match.group(1)),
            reference_month__month=int(month_match.group(2)),
        )
    else:
        selected_month = ""

    page = _page(request, reviews)
    _attach_contract_review_workflows(request.user, page.object_list)
    eligible_contracts = scope_queryset(
        visible_contracts,
        request.user,
        roles=CONTRACT_WRITE_ROLES,
    ).order_by("number", "year")
    units = OrganizationUnit.objects.filter(
        pk__in=visible_contracts.values("unit_id"),
        active=True,
    ).order_by("code")
    return render(
        request,
        "management/contract_review_list.html",
        {
            "page": page,
            "contracts": visible_contracts.order_by("number", "year"),
            "eligible_contracts": eligible_contracts,
            "units": units,
            "state_choices": MeasurementState.choices,
            "selected_state": selected_state,
            "selected_unit": selected_unit,
            "selected_contract": selected_contract,
            "selected_month": selected_month,
            "mine": mine,
        },
    )


@roles_required(*CONTRACT_WRITE_ROLES)
def contract_review_edit(request: HttpRequest, pk, review_pk=None) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, *CONTRACT_WRITE_ROLES)
    review = (
        get_object_or_404(
            visible_contract_reviews(
                ContractPerformanceReview.objects.filter(contract=contract),
                request.user,
                {str(contract.unit_id)},
            ),
            pk=review_pk,
        )
        if review_pk
        else None
    )
    if review:
        if review.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente fiscalizações editáveis podem ser alteradas.")
        if review.prepared_by_id != request.user.pk:
            raise PermissionDenied("Somente quem preparou a fiscalização pode alterá-la.")
    form = ContractPerformanceReviewForm(request.POST or None, instance=review)
    form.fields["measurements"].queryset = visible_indicator_measurements_for_units(
        IndicatorMeasurement.objects.filter(
            indicator__contract=contract,
            state=MeasurementState.APPROVED,
        ),
        request.user,
        {str(contract.unit_id)},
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Fiscalização mensal",
            "cancel_url": reverse("management:contract-detail", args=[contract.pk]),
            "contract": contract,
            "review": review,
            "navigation_review_label": (
                f"Fiscalização {review.reference_month:%m/%Y}" if review else ""
            ),
        },
    )


def _contract_review_redirect(request: HttpRequest, review) -> HttpResponse:
    if request.POST.get("return_to") == "list":
        return redirect("management:contract-review-list")
    return redirect("management:contract-detail", pk=review.contract_id)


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
    return _contract_review_redirect(request, review)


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
    return _contract_review_redirect(request, review)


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
    return _contract_review_redirect(request, review)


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
    return _contract_review_redirect(request, review)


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
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, selected_roles)
        authorized = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))
    selected_unit_id = active_unit_scope_id(user)
    if selected_unit_id:
        authorized = authorized.filter(unit_id=selected_unit_id)
    return authorized


def _scoped_guiding_document_records(queryset, user):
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
        form.fields["objective"].queryset = ICTStrategicObjective.objects.filter(
            pk__in=[item.pk for item in objective_catalog(request.user)]
        )
    if "institutional_objective" in form.fields:
        form.fields["institutional_objective"].queryset = (
            InstitutionalObjective.objects.filter(
                document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN
            ).order_by("document__code", "code")
        )
    if "decision_body" in form.fields:
        current_body_id = getattr(form.instance, "decision_body_id", None)
        form.fields["decision_body"].queryset = _scoped_governance_records(
            GovernanceBody.objects.filter(Q(active=True) | Q(pk=current_body_id)),
            request.user,
            roles=role_scope,
        )


def _limit_risk_controls(form, request: HttpRequest, risk=None) -> None:
    if "program_control_ids" not in form.fields:
        return
    queryset = scope_queryset(
        ProgramControl.objects.select_related("baseline__program", "control"),
        request.user,
        field="baseline__program__unit_id",
        roles=GOVERNANCE_WRITE_ROLES,
    ).filter(baseline__state="ACTIVE")
    if risk is not None:
        queryset = queryset.filter(baseline__program__unit_id=risk.unit_id)
    form.fields["program_control_ids"].queryset = queryset


@login_required
def governance_dashboard(request: HttpRequest) -> HttpResponse:
    from compliance.permissions import scoped_programs
    from compliance.services.dashboard import compliance_posture

    objectives = objective_catalog(request.user)
    decisions = list(_scoped(GovernanceDecision.objects.select_related("unit", "owner"), request))
    risks = list(_scoped(GovernanceRisk.objects.select_related("unit", "owner", "category"), request))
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
    guiding_documents = list(
        _scoped_guiding_document_records(
            GuidingDocument.objects.select_related("unit", "owner", "current_revision"),
            request.user,
        )
    )
    planning_cycles = list(
        scoped_planning_cycles(request.user).prefetch_related(
            "foundation_revisions",
            "plans__revisions",
            "plans__current_revision",
        )
    )
    planning_plans = [plan for cycle in planning_cycles for plan in cycle.plans.all()]
    review_horizon = timezone.localdate() + timedelta(days=30)
    planning_attention = sum(
        any(
            foundation.state
            in {
                PlanningFoundationState.PREPARATION_REVIEW,
                PlanningFoundationState.PREPARATION_RETURNED,
                PlanningFoundationState.INVENTORY_REVIEW,
                PlanningFoundationState.INVENTORY_RETURNED,
            }
            for foundation in cycle.foundation_revisions.all()
        )
        or any(
            revision.state
            in {ICTPlanRevisionState.REVIEW, ICTPlanRevisionState.RETURNED}
            for plan in cycle.plans.all()
            for revision in plan.revisions.all()
        )
        or any(
            plan.current_revision
            and plan.current_revision.next_review <= review_horizon
            for plan in cycle.plans.all()
        )
        for cycle in planning_cycles
    )
    posture = compliance_posture(scoped_programs(request.user))
    objective_summary = objective_dashboard_summary(request.user, today=timezone.localdate())
    risk_policy = RiskPolicy.current()
    high_risk_threshold = risk_policy.high_threshold if risk_policy else 12
    context = {
        "summary": {
            "objectives": sum(objective_summary["counts"].values()),
            "objectives_attention": objective_summary["attention"],
            "decisions_open": sum(
                item.status not in {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}
                for item in decisions
            ),
            "decisions_overdue": sum(item.is_overdue for item in decisions),
            "guiding_documents_attention": sum(
                bool(
                    item.current_revision
                    and (
                        item.current_revision.review_due
                        or item.current_revision.effective_status == "EXPIRED"
                    )
                )
                for item in guiding_documents
            ),
            "rasci_gaps": posture["rasci_gap_count"],
            "risks": sum(item.status != RiskStatus.CLOSED for item in risks),
            "high_risks": sum(
                item.status != RiskStatus.CLOSED and item.residual_score >= high_risk_threshold
                for item in risks
            ),
            "changes_waiting": sum(item.status == ChangeStatus.ASSESSED for item in changes),
            "continuity_overdue": sum(item.review_overdue for item in plans),
            "supplier_actions": sum(
                bool(item.action_plan and item.action_due and item.action_due < timezone.localdate())
                for item in evaluations
                if item.state == EvaluationState.APPROVED
            ),
            "planning_cycles": len(planning_cycles),
            "planning_approved": sum(bool(plan.current_revision_id) for plan in planning_plans),
            "planning_attention": planning_attention,
            "compliance_coverage": posture["coverage"],
            "compliance_evaluated": posture["evaluated_count"],
            "compliance_total": posture["control_count"],
            "compliance_attention": sum(
                row["results"].get("PARCIAL", 0) + row["results"].get("NAO_CONFORME", 0)
                for row in posture["classification_rows"]
            ),
        },
        "objectives": objectives[:8],
        "decisions": decisions[:8],
        "risks": sorted(risks, key=lambda item: item.residual_score, reverse=True)[:8],
        "changes": changes[:8],
        "plans": plans[:8],
        "guiding_documents": guiding_documents[:8],
        "urls": {
            "objectives_attention": f"{reverse('management:objective-list')}?focus=attention",
            "objectives_current": f"{reverse('management:objective-list')}?focus=current",
            "decisions_open": f"{reverse('management:decision-list')}?focus=open",
            "decisions_overdue": f"{reverse('management:decision-list')}?focus=overdue",
            "guiding_documents_attention": (
                f"{reverse('management:guiding-document-list')}?focus=attention"
            ),
            "rasci_gaps": f"{reverse('compliance:effective-control-list')}?issue=rasci-gap",
            "planning_approved": f"{reverse('management:planning-list')}?focus=approved-plans",
            "planning_attention": f"{reverse('management:planning-list')}?focus=attention-cycles",
            "planning_cycles": reverse("management:planning-list"),
            "risks_open": f"{reverse('management:risk-list')}?focus=open",
            "risks_high": f"{reverse('management:risk-list')}?focus=high",
            "compliance_coverage": (
                f"{reverse('compliance:effective-control-list')}?evaluation=evaluated"
            ),
            "compliance_total": reverse("compliance:effective-control-list"),
            "compliance_attention": (
                f"{reverse('compliance:effective-control-list')}?result=attention"
            ),
        },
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Perfil institucional",
            "cancel_url": reverse("management:organization"),
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Instância de governança",
            "cancel_url": reverse("management:organization"),
        },
    )


@login_required
def objective_list(request: HttpRequest) -> HttpResponse:
    items = objective_catalog(request.user)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "current", "open", "attention"}:
        focus = ""
    if status not in {"", *ObjectiveStatus.values}:
        status = ""
    if query:
        normalized_query = query.casefold()
        items = [
            item
            for item in items
            if normalized_query
            in " ".join(
                [
                    item.code,
                    item.display_definition.title if item.display_definition else "",
                    item.unit.code if item.unit_id else "Institucional",
                ]
            ).casefold()
        ]
    if focus in {"current", "open", "attention"}:
        items = [item for item in items if item.definition_state in {"CURRENT", "UNPLANNED"}]
    if focus in {"open", "attention"}:
        items = [
            item
            for item in items
            if item.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
        ]
    if focus == "attention":
        items = [
            item
            for item in items
            if item.status == ObjectiveStatus.AT_RISK or item.is_overdue
        ]
    if status:
        items = [item for item in items if item.status == status]
    page = _page(request, items)
    labels = {
        "current": "objetivos com definição vigente",
        "open": "objetivos abertos com definição vigente",
        "attention": "objetivos em atenção com definição vigente",
    }
    filters = list_filter_context(
        clear_url=reverse("management:objective-list"),
        total=page.paginator.count,
        filter_id="objective-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, objetivo ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("current", "Definição vigente"),
                    ("open", "Abertos com definição vigente"),
                    ("attention", "Em atenção com definição vigente"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                ObjectiveStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(ObjectiveStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/objective_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@login_required
def objective_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_services = scope_queryset(Service.objects.all(), request.user)
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_decisions = scope_queryset(GovernanceDecision.objects.all(), request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    objective = objective_for_user(request.user, pk)
    if objective is None:
        raise Http404
    definition = objective.resolved_definition
    services = (
        [
            item
            for item in definition.services.all()
            if visible_services.filter(pk=item.pk).exists()
        ]
        if definition
        else []
    )
    processes = (
        [
            item
            for item in definition.processes.all()
            if visible_processes.filter(pk=item.pk).exists()
        ]
        if definition
        else []
    )
    decisions = visible_decisions.filter(objective=objective).select_related("unit", "owner")
    indicators = visible_indicators.filter(objective=objective)
    return render(
        request,
        "management/objective_detail.html",
        {
            "objective": objective,
            "definition": definition,
            "services": services,
            "processes": processes,
            "decisions": decisions,
            "indicators": indicators,
        },
    )


@login_required
def decision_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective"),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "open", "overdue"}:
        focus = ""
    if status not in {"", *DecisionStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(decision__icontains=query)
            | Q(decision_body__name__icontains=query)
            | Q(owner__first_name__icontains=query)
            | Q(owner__last_name__icontains=query)
            | Q(owner__username__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if focus in {"open", "overdue"}:
        queryset = queryset.exclude(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
        if focus == "overdue":
            queryset = queryset.filter(due_date__lt=timezone.localdate())
    page = _page(request, queryset)
    labels = {"open": "decisões abertas", "overdue": "decisões abertas vencidas"}
    filters = list_filter_context(
        clear_url=reverse("management:decision-list"),
        total=page.paginator.count,
        filter_id="decision-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Referência, decisão, instância ou responsável",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [("open", "Abertas"), ("overdue", "Abertas vencidas")],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                DecisionStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(DecisionStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/decision_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Decisão de governança",
            "cancel_url": (
                reverse("management:decision-detail", args=[decision.pk])
                if decision
                else reverse("management:decision-list")
            ),
        },
    )


@login_required
def guiding_document_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped_guiding_document_records(
        GuidingDocument.objects.select_related("unit", "owner", "current_revision"),
        request.user,
    )
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    status_filter = request.GET.get("status", "").strip()
    focus = request.GET.get("focus", "").strip()
    allowed_kinds = {value for value, _ in GuidingDocument._meta.get_field("kind").choices}
    if kind not in {"", *allowed_kinds}:
        kind = ""
    if status_filter not in {"", *GuidingDocumentRevisionState.values}:
        status_filter = ""
    if focus not in {"", "attention"}:
        focus = ""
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
    if focus == "attention":
        today = timezone.localdate()
        queryset = queryset.filter(
            Q(
                current_revision__state=GuidingDocumentRevisionState.APPROVED,
                current_revision__next_review__lte=today,
            )
            | Q(
                current_revision__state=GuidingDocumentRevisionState.APPROVED,
                current_revision__effective_to__lt=today,
            )
        )
    page = _page(request, queryset)
    scf_catalog_is_eligible = (
        page.number == 1
        and not status_filter
        and not focus
        and kind in {"", GuidingDocumentKind.FRAMEWORK}
    )
    latest_scf_catalog = (
        SCFCatalogRelease.objects.select_related("imported_by").first() if scf_catalog_is_eligible else None
    )
    catalog_search_text = "scf catálogo scf catalogo scf secure controls framework"
    if latest_scf_catalog:
        catalog_search_text = f"{catalog_search_text} scf {latest_scf_catalog.version}"
    show_scf_catalog = scf_catalog_is_eligible and (
        not query or query.casefold() in catalog_search_text.casefold()
    )
    filters = list_filter_context(
        clear_url=reverse("management:guiding-document-list"),
        total=page.paginator.count,
        filter_id="guiding-document-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, título ou referência",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [("attention", "Em atenção")],
                empty_label="Todos os documentos",
            ),
            choice_filter(
                "kind",
                "Tipo",
                kind,
                GuidingDocument._meta.get_field("kind").choices,
                empty_label="Todos os tipos",
            ),
            choice_filter(
                "status",
                "Fluxo",
                status_filter,
                GuidingDocumentRevisionState.choices,
                empty_label="Todos os estados",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            "documentos direcionadores em atenção" if focus else None,
            dict(GuidingDocument._meta.get_field("kind").choices).get(kind),
            dict(GuidingDocumentRevisionState.choices).get(status_filter),
        ],
    )
    return render(
        request,
        "management/guiding_document_list.html",
        {
            "page": page,
            "query": query,
            "kind": kind,
            "status_filter": status_filter,
            "focus": focus,
            "show_scf_catalog": show_scf_catalog,
            "latest_scf_catalog": latest_scf_catalog if show_scf_catalog else None,
            **filters,
        },
    )


def _guiding_document_for_user(request, pk, *, manage=False):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    if manage:
        item = get_object_or_404(queryset, pk=pk)
        if not has_role(
            request.user,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            unit_id=str(item.unit_id or ""),
        ):
            raise PermissionDenied
        return item
    return get_object_or_404(_scoped_guiding_document_records(queryset, request.user), pk=pk)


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


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def guiding_document_edit(request: HttpRequest, pk=None) -> HttpResponse:
    item = _guiding_document_for_user(request, pk, manage=True) if pk else None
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
    form = GuidingDocumentForm(request.POST or None, instance=item, initial=initial)
    _limit_form_units(form, request.user, CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_role(
            request.user,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            unit_id=str(unit.pk) if unit else "",
        ):
            raise PermissionDenied
        document = form.save(commit=False)
        document.full_clean()
        document.save()
        messages.success(request, "Documento direcionador salvo.")
        if item is None:
            target = reverse("management:guiding-document-revision-create", args=[document.pk])
            if source_id:
                target = f"{target}?source={source_id}"
            return redirect(target)
        return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Documento direcionador",
            "cancel_url": (
                reverse("management:guiding-document-detail", args=[item.pk])
                if item
                else reverse("management:guiding-document-list")
            ),
        },
    )


def _latest_approved_measurements_by_year(indicator_ids: list) -> dict:
    """Mapa (indicador, exercício) → última medição aprovada daquele exercício."""
    if not indicator_ids:
        return {}
    latest: dict = {}
    measurements = (
        IndicatorMeasurement.objects.filter(
            indicator_id__in=indicator_ids,
            state=MeasurementState.APPROVED,
        )
        .select_related("indicator")
        .order_by("period_end", "period_start")
    )
    for measurement in measurements:
        anchor = measurement.period_end or measurement.period_start
        if anchor:
            latest[(measurement.indicator_id, anchor.year)] = measurement
    return latest


@login_required
def guiding_document_detail(request: HttpRequest, pk) -> HttpResponse:
    item = _guiding_document_for_user(request, pk)
    revisions = list(
        item.revisions.select_related(
            "catalog_release",
            "approval_body",
            "created_by",
            "submitted_by",
            "reviewer",
            "returned_by",
            "approved_by",
        ).prefetch_related(
            "controls",
            "institutional_objective_versions__objective",
            "institutional_objective_versions__theme",
            "institutional_objective_versions__indicator_targets__indicator__unit_of_measure",
            "institutional_themes",
        )
    )
    if item.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        objective_ids = {
            version.objective_id
            for revision in revisions
            for version in revision.institutional_objective_versions.all()
        }
        projects_by_objective: dict = {}
        if objective_ids:
            from work.models import Project, ProjectStatus

            for project in (
                Project.objects.filter(institutional_objective_id__in=objective_ids)
                .exclude(status=ProjectStatus.CANCELLED)
                .order_by("planned_end")
            ):
                projects_by_objective.setdefault(
                    project.institutional_objective_id, []
                ).append(project)
        approved_measurements = _latest_approved_measurements_by_year(
            [
                target.indicator_id
                for revision in revisions
                for version in revision.institutional_objective_versions.all()
                for target in version.indicator_targets.all()
            ]
        )
    else:
        projects_by_objective = {}
        approved_measurements = {}
    for revision in revisions:
        versions = list(revision.institutional_objective_versions.all())
        revision.ui_institutional_objectives = versions
        revision.ui_institutional_themes = list(revision.institutional_themes.all())
        theme_groups: list[tuple] = []
        for theme in revision.ui_institutional_themes:
            themed = [version for version in versions if version.theme_id == theme.pk]
            if themed:
                theme_groups.append((theme, themed))
        unthemed = [version for version in versions if version.theme_id is None]
        if unthemed:
            theme_groups.append((None, unthemed))
        revision.ui_theme_groups = theme_groups
        for version in versions:
            version.ui_krs = [
                {
                    "target": target,
                    "measurement": approved_measurements.get(
                        (target.indicator_id, target.fiscal_year)
                    ),
                }
                for target in version.indicator_targets.all()
            ]
            version.ui_projects = projects_by_objective.get(version.objective_id, [])
        revision.workflow = _workflow_actions(
            request.user,
            state=revision.state,
            reviewer=revision.reviewer,
            review_state=GuidingDocumentRevisionState.REVIEW,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=item.unit_id,
            can_edit=(
                revision.state
                in {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.RETURNED,
                }
                and has_role(
                    request.user,
                    CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                    unit_id=str(item.unit_id or ""),
                )
            ),
            can_submit=(
                revision.state
                in {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.RETURNED,
                }
                and has_role(
                    request.user,
                    CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                    unit_id=str(item.unit_id or ""),
                )
            ),
            exclude_user_ids={revision.created_by_id, revision.submitted_by_id or request.user.pk},
        )
    return render(
        request,
        "management/guiding_document_detail.html",
        {
            "item": item,
            "revisions": revisions,
            "can_manage": has_role(
                request.user,
                CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                unit_id=str(item.unit_id or ""),
            ),
            "can_publish": has_role(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                unit_id=str(item.unit_id or ""),
            ),
        },
    )


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def guiding_document_revision_edit(request: HttpRequest, document_pk, pk=None) -> HttpResponse:
    document = _guiding_document_for_user(request, document_pk, manage=True)
    creating = pk is None
    revision = None if creating else get_object_or_404(document.revisions, pk=pk)
    editable_states = {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}
    if revision and revision.state not in editable_states:
        raise PermissionDenied("Somente revisões editáveis podem ser alteradas.")
    if (
        revision is None
        and document.revisions.filter(
            state__in=[
                GuidingDocumentRevisionState.DRAFT,
                GuidingDocumentRevisionState.REVIEW,
                GuidingDocumentRevisionState.RETURNED,
            ]
        ).exists()
    ):
        messages.error(request, "O documento já possui uma revisão em andamento.")
        return redirect("management:guiding-document-detail", pk=document.pk)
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
            "source_kind": GuidingDocumentSourceKind.LINK,
        }
    if revision is None:
        revision = GuidingDocumentRevision(
            document=document,
            revision=(
                document.revisions.order_by("-revision").values_list("revision", flat=True).first() or 0
            )
            + 1,
            created_by=request.user,
        )
    form = GuidingDocumentRevisionForm(
        request.POST or None,
        request.FILES or None,
        instance=revision,
        initial=initial,
    )
    form.fields["approval_body"].queryset = GovernanceBody.objects.filter(
        Q(unit__isnull=True) | Q(unit_id=document.unit_id), active=True
    )
    if request.method == "POST" and form.is_valid():
        upload = request.FILES.get("file")
        inspected_pdf = None
        if upload:
            try:
                inspected_pdf = inspect_guiding_document_pdf(upload)
            except ValidationError as exc:
                form.add_error("file", exc)
        if not form.errors:
            with transaction.atomic():
                if creating:
                    document = GuidingDocument.objects.select_for_update().get(pk=document.pk)
                    if document.revisions.filter(
                        state__in=[
                            GuidingDocumentRevisionState.DRAFT,
                            GuidingDocumentRevisionState.REVIEW,
                            GuidingDocumentRevisionState.RETURNED,
                        ]
                    ).exists():
                        messages.error(request, "O documento já possui uma revisão em andamento.")
                        return redirect("management:guiding-document-detail", pk=document.pk)
                else:
                    locked_state = (
                        GuidingDocumentRevision.objects.select_for_update()
                        .values_list("state", flat=True)
                        .get(pk=revision.pk)
                    )
                    if locked_state not in editable_states:
                        raise PermissionDenied("Somente revisões editáveis podem ser alteradas.")
                saved = form.save(commit=False)
                if creating:
                    saved.document = document
                    saved.revision = (
                        document.revisions.order_by("-revision").values_list("revision", flat=True).first()
                        or 0
                    ) + 1
                previous_file = (
                    document.revisions.filter(pk=revision.pk).values_list("file", flat=True).first()
                    if not creating
                    else ""
                )
                previous_storage = GuidingDocumentRevision._meta.get_field("file").storage
                if saved.source_kind == GuidingDocumentSourceKind.FILE:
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
                if (
                    creating
                    and document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN
                    and document.current_revision_id
                ):
                    clone_institutional_content(document.current_revision, saved)
                if previous_file and saved.file.name != previous_file:
                    transaction.on_commit(lambda: previous_storage.delete(previous_file))
            messages.success(request, "Revisão do documento salva como rascunho.")
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Revisão de {document.code}",
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@login_required
@require_POST
def guiding_document_revision_submit(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids={request.user.pk, revision.created_by_id},
        )
        submit_revision(revision, request.user, reviewer)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão enviada para aprovação independente.")
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_return(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    try:
        return_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão do documento devolvida para correção.")
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_approve(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    try:
        approve_revision(revision, request.user)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão do documento aprovada.")
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@roles_required(Role.ADMIN)
@require_POST
def guiding_document_revision_reassign(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _check_unit(request.user, revision.document.unit_id, Role.ADMIN)
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids={revision.created_by_id, revision.submitted_by_id},
        )
        reassign_revision(revision, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor da revisão do documento alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_revoke(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    try:
        revoke_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão do documento revogada e publicação retirada.")
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
def guiding_document_revision_download(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    if not revision.file:
        raise Http404
    response = FileResponse(revision.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, revision.original_name or f"{revision.document.code}.pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def institutional_objective_version_edit(
    request: HttpRequest,
    revision_pk,
    pk=None,
) -> HttpResponse:
    revision = get_object_or_404(
        GuidingDocumentRevision.objects.select_related("document"),
        pk=revision_pk,
        document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(request, revision.document_id, manage=True)
    if revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied("Os OEIs desta revisão são imutáveis.")
    item = (
        get_object_or_404(
            InstitutionalObjectiveVersion,
            pk=pk,
            document_revision=revision,
        )
        if pk
        else None
    )
    form = InstitutionalObjectiveVersionForm(request.POST or None, instance=item)
    form.fields["theme"].queryset = revision.institutional_themes.order_by(
        "sort_order", "code"
    )
    if item is None:
        used_ids = revision.institutional_objective_versions.values_list(
            "objective_id", flat=True
        )
        form.fields["existing_objective"].queryset = (
            InstitutionalObjective.objects.filter(document=document)
            .exclude(pk__in=used_ids)
            .order_by("code")
        )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                saved = form.save(commit=False)
                if item is None:
                    objective = form.cleaned_data.get("existing_objective")
                    if objective is None:
                        objective = InstitutionalObjective.objects.create(
                            document=document,
                            code=form.cleaned_data["new_code"],
                        )
                    saved.objective = objective
                    saved.document_revision = revision
                saved.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Objetivo Estratégico Institucional salvo.")
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Objetivo Estratégico Institucional (OEI)",
            "cancel_url": reverse(
                "management:guiding-document-detail", args=[document.pk]
            ),
        },
    )


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
@require_POST
def institutional_objective_version_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalObjectiveVersion.objects.select_related(
            "document_revision__document"
        ),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request,
        item.document_revision.document_id,
        manage=True,
    )
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Objetivo Estratégico Institucional removido.")
    return redirect("management:guiding-document-detail", pk=document.pk)


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def institutional_theme_edit(request: HttpRequest, revision_pk, pk=None) -> HttpResponse:
    revision = get_object_or_404(
        GuidingDocumentRevision.objects.select_related("document"),
        pk=revision_pk,
        document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(request, revision.document_id, manage=True)
    if revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied("Os temas desta revisão são imutáveis.")
    item = (
        get_object_or_404(InstitutionalTheme, pk=pk, document_revision=revision)
        if pk
        else None
    )
    form = InstitutionalThemeForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.document_revision = revision
        try:
            saved.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Tema estratégico salvo.")
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Tema ou eixo estratégico do PEI",
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
@require_POST
def institutional_theme_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalTheme.objects.select_related("document_revision__document"),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request, item.document_revision.document_id, manage=True
    )
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    except ProtectedError:
        messages.error(
            request,
            "O tema possui OEIs vinculados; desvincule-os antes de excluir.",
        )
    else:
        messages.success(request, "Tema estratégico removido.")
    return redirect("management:guiding-document-detail", pk=document.pk)


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def institutional_indicator_target_edit(
    request: HttpRequest,
    version_pk,
    pk=None,
) -> HttpResponse:
    version = get_object_or_404(
        InstitutionalObjectiveVersion.objects.select_related(
            "document_revision__document", "objective"
        ),
        pk=version_pk,
        document_revision__document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(
        request, version.document_revision.document_id, manage=True
    )
    if version.document_revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied("As metas desta revisão são imutáveis.")
    item = (
        get_object_or_404(
            InstitutionalIndicatorTarget,
            pk=pk,
            institutional_objective_version=version,
        )
        if pk
        else None
    )
    form = InstitutionalIndicatorTargetForm(
        request.POST or None,
        instance=item,
        objective_version=version,
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.institutional_objective_version = version
        try:
            saved.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Meta anual do indicador salva.")
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Meta anual (KR) do OEI {version.objective.code}",
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@roles_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
@require_POST
def institutional_indicator_target_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalIndicatorTarget.objects.select_related(
            "institutional_objective_version__document_revision__document"
        ),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request,
        item.institutional_objective_version.document_revision.document_id,
        manage=True,
    )
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Meta anual do indicador removida.")
    return redirect("management:guiding-document-detail", pk=document.pk)


@login_required
def risk_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceRisk.objects.select_related("unit", "owner", "category").prefetch_related(
            "services", "processes", "contracts"
        ),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    probability = request.GET.get("probability", "").strip()
    impact = request.GET.get("impact", "").strip()
    if focus not in {"", "open", "high", "critical", "overdue"}:
        focus = ""
    if status not in {"", *RiskStatus.values}:
        status = ""
    if probability not in {"", "1", "2", "3", "4", "5"}:
        probability = ""
    if impact not in {"", "1", "2", "3", "4", "5"}:
        impact = ""
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(category__label__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if probability:
        queryset = queryset.filter(residual_probability=int(probability))
    if impact:
        queryset = queryset.filter(residual_impact=int(impact))
    if focus in {"open", "high", "critical", "overdue"}:
        queryset = queryset.exclude(status=RiskStatus.CLOSED)
    if focus in {"high", "critical"}:
        policy = RiskPolicy.current()
        threshold = (
            policy.critical_threshold if focus == "critical" else policy.high_threshold
        ) if policy else (20 if focus == "critical" else 12)
        queryset = [item for item in queryset if item.residual_score >= threshold]
    elif focus == "overdue":
        queryset = queryset.filter(next_review__lt=timezone.localdate())
    page = _page(request, queryset)
    labels = {
        "open": "riscos abertos",
        "high": "riscos abertos altos ou críticos",
        "critical": "riscos abertos críticos",
        "overdue": "riscos abertos com revisão vencida",
    }
    dimensions = []
    if probability:
        dimensions.append(f"probabilidade residual {probability}")
    if impact:
        dimensions.append(f"impacto residual {impact}")
    filters = list_filter_context(
        clear_url=reverse("management:risk-list"),
        total=page.paginator.count,
        filter_id="risk-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, risco, categoria ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("open", "Abertos"),
                    ("high", "Abertos altos ou críticos"),
                    ("critical", "Abertos críticos"),
                    ("overdue", "Abertos com revisão vencida"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                RiskStatus.choices,
                empty_label="Todas as situações",
            ),
            choice_filter(
                "probability",
                "Probabilidade residual",
                probability,
                [(str(value), str(value)) for value in range(1, 6)],
                empty_label="Todas",
            ),
            choice_filter(
                "impact",
                "Impacto residual",
                impact,
                [(str(value), str(value)) for value in range(1, 6)],
                empty_label="Todos",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(RiskStatus.choices).get(status),
            *dimensions,
        ],
    )
    return render(
        request,
        "management/risk_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            "probability": probability,
            "impact": impact,
            "risk_policy": RiskPolicy.current(),
            **filters,
        },
    )


@login_required
def risk_policy_list(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    policies = RiskPolicy.objects.select_related("created_by", "approved_by").order_by("-version")
    if query:
        condition = Q(notes__icontains=query)
        if query.isdigit():
            condition |= Q(version=int(query))
        policies = policies.filter(condition)
    if state:
        policies = policies.filter(state=state)
    page = _page(request, policies)
    filters = list_filter_context(
        clear_url=reverse("management:risk-policy-list"),
        total=page.paginator.count,
        filter_id="risk-policy-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Versão ou observações"),
            choice_filter(
                "state",
                "Estado",
                state,
                RiskPolicyState.choices,
                empty_label="Todos os estados",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            dict(RiskPolicyState.choices).get(state),
        ],
    )
    return render(
        request,
        "management/risk_policy_list.html",
        {
            "policies": page,
            "current_policy": RiskPolicy.current(),
            **filters,
        },
    )


@global_roles_required(CapabilityCode.GOVERNANCE_MANAGE)
def risk_policy_edit(request: HttpRequest, pk=None) -> HttpResponse:
    policy = get_object_or_404(RiskPolicy, pk=pk) if pk else None
    if policy and policy.state != RiskPolicyState.DRAFT:
        raise PermissionDenied("Políticas aprovadas ou substituídas são imutáveis.")
    form = RiskPolicyForm(request.POST or None, instance=policy)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                if item.created_by_id is None:
                    item.created_by = request.user
                item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Política de risco salva como rascunho.")
            return redirect("management:risk-policy-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Política de risco",
            "cancel_url": reverse("management:risk-policy-list"),
        },
    )


@global_roles_required(CapabilityCode.GOVERNANCE_MANAGE)
@require_POST
def risk_policy_approve(request: HttpRequest, pk) -> HttpResponse:
    policy = get_object_or_404(RiskPolicy, pk=pk)
    try:
        approve_risk_policy(policy, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Política de risco aprovada e versão anterior substituída.")
    return redirect("management:risk-policy-list")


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
    _limit_risk_controls(form, request, risk)
    if request.method == "POST" and form.is_valid():
        if risk is not None:
            # The bound ModelForm already applied cleaned_data onto ``risk``
            # during validation, so compare against the stored row instead.
            ensure_risk_treatment_owner(
                request.user,
                GovernanceRisk.objects.get(pk=risk.pk),
                {
                    field: form.cleaned_data[field]
                    for field in (
                        "residual_probability",
                        "residual_impact",
                        "response",
                        "treatment_plan",
                        "due_date",
                        "next_review",
                        "status",
                    )
                    if field in form.cleaned_data
                },
            )
        try:
            with transaction.atomic():
                item = form.save()
                set_risk_controls(
                    item,
                    request.user,
                    form.cleaned_data.get("program_control_ids", []),
                )
                record_risk_snapshot(
                    item,
                    request.user,
                    decision="INITIAL" if risk is None else "REASSESSMENT",
                    rationale=form.cleaned_data.get("rationale", ""),
                    accepted_until=form.cleaned_data.get("accepted_until"),
                )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Risco salvo e avaliação registrada.")
            return redirect("management:risk-detail", pk=item.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Risco de governança",
            "cancel_url": (
                reverse("management:risk-detail", args=[risk.pk])
                if risk
                else reverse("management:risk-list")
            ),
        },
    )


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
                "program_controls__control",
                "program_controls__baseline__program",
                "assessments__policy",
                "assessments__assessed_by",
            ),
            request,
        ),
        pk=pk,
    )
    return render(
        request,
        "management/risk_detail.html",
        {
            "risk": risk,
            "risk_policy": RiskPolicy.current(),
            "risk_history": risk.assessments.all(),
            "risk_posture": risk_control_posture(risk),
        },
    )


@login_required
def indicator_list(request: HttpRequest) -> HttpResponse:
    base_queryset = _scoped(
        PerformanceIndicator.objects.select_related(
            "unit", "owner", "unit_of_measure", "institutional_objective"
        ),
        request,
    )
    matrix_counts = {
        (level, nature): total
        for level, nature, total in base_queryset.filter(active=True)
        .values("management_level", "nature")
        .annotate(total=Count("pk"))
        .values_list("management_level", "nature", "total")
    }
    matrix = [
        {
            "code": level,
            "label": label,
            "cells": [
                {
                    "code": nature,
                    "label": nature_label,
                    "count": matrix_counts.get((level, nature), 0),
                    "url": (
                        f"{reverse('management:indicator-list')}?focus=active"
                        f"&level={level}&nature={nature}"
                    ),
                }
                for nature, nature_label in IndicatorNature.choices
            ],
        }
        for level, label in IndicatorManagementLevel.choices
    ]
    queryset = _with_indicator_result(
        base_queryset,
        request.user,
        (
            None
            if globally_scoped(request.user, GOVERNANCE_READ_CAPABILITIES)
            else permitted_unit_ids(request.user, GOVERNANCE_READ_CAPABILITIES)
        ),
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    result = request.GET.get("result", "").strip()
    level = request.GET.get("level", "").strip()
    nature = request.GET.get("nature", "").strip()
    if focus not in {"", "active", "inactive", "attention", "measured"}:
        focus = ""
    if result not in {"", *MeasurementResult.values, "NO_DATA"}:
        result = ""
    if level not in {"", *IndicatorManagementLevel.values}:
        level = ""
    if nature not in {"", *IndicatorNature.values}:
        nature = ""
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
            | Q(service__name__icontains=query)
            | Q(process__code__icontains=query)
            | Q(process__name__icontains=query)
            | Q(contract__number__icontains=query)
            | Q(contract__object__icontains=query)
            | Q(objective__code__icontains=query)
        )
    if focus in {"active", "attention", "measured"}:
        queryset = queryset.filter(active=True)
    elif focus == "inactive":
        queryset = queryset.filter(active=False)
    if focus == "attention":
        queryset = queryset.filter(
            _dashboard_result__in=[MeasurementResult.WARNING, MeasurementResult.MISSED]
        )
    elif focus == "measured":
        queryset = queryset.exclude(_dashboard_result="NO_DATA")
    if result:
        queryset = queryset.filter(_dashboard_result=result)
    if level:
        queryset = queryset.filter(management_level=level)
    if nature:
        queryset = queryset.filter(nature=nature)
    page = _page(request, queryset)
    result_labels = {**dict(MeasurementResult.choices), "NO_DATA": "Sem medição aprovada"}
    for item in page:
        item.dashboard_actual = item._dashboard_actual
        item.dashboard_period_end = item._dashboard_period_end
        item.dashboard_result = item._dashboard_result
        item.dashboard_result_label = result_labels[item._dashboard_result]
    labels = {
        "active": "indicadores ativos",
        "inactive": "indicadores inativos",
        "attention": "indicadores ativos em atenção",
        "measured": "indicadores ativos com medição aprovada",
    }
    filters = list_filter_context(
        clear_url=reverse("management:indicator-list"),
        total=page.paginator.count,
        filter_id="indicator-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, indicador ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Ativos"),
                    ("inactive", "Inativos"),
                    ("attention", "Ativos em atenção"),
                    ("measured", "Ativos com medição aprovada"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "result",
                "Resultado",
                result,
                [*MeasurementResult.choices, ("NO_DATA", "Sem medição aprovada")],
                empty_label="Todos os resultados",
            ),
            choice_filter(
                "level",
                "Nível",
                level,
                IndicatorManagementLevel.choices,
                empty_label="Todos os níveis",
            ),
            choice_filter(
                "nature",
                "Natureza",
                nature,
                IndicatorNature.choices,
                empty_label="Todas as naturezas",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            result_labels.get(result),
            dict(IndicatorManagementLevel.choices).get(level),
            dict(IndicatorNature.choices).get(nature),
        ],
    )
    return render(
        request,
        "management/indicator_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "result": result,
            "level": level,
            "nature": nature,
            "matrix": matrix,
            "nature_choices": IndicatorNature.choices,
            **filters,
        },
    )


@roles_required(*INDICATOR_WRITE_ROLES)
def indicator_edit(request: HttpRequest, pk=None) -> HttpResponse:
    indicator = get_object_or_404(PerformanceIndicator, pk=pk) if pk else None
    if indicator:
        _check_unit(request.user, indicator.unit_id, *INDICATOR_WRITE_ROLES)
    form = PerformanceIndicatorForm(request.POST or None, instance=indicator)
    _limit_form_units(form, request.user, *INDICATOR_WRITE_ROLES)
    _limit_linked_choices(form, request, *INDICATOR_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        _check_unit(
            request.user,
            form.cleaned_data["unit"].pk if form.cleaned_data.get("unit") else None,
            *INDICATOR_WRITE_ROLES,
        )
        if indicator and indicator.measurements.filter(state=MeasurementState.APPROVED).exists():
            protected = {
                "unit",
                "service",
                "process",
                "contract",
                "objective",
                "institutional_objective",
                "direction",
                "target_value",
                "warning_value",
                "unit_of_measure",
                "periodicity",
                "calculation_method",
            }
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
    return render(
        request,
        "management/indicator_form.html",
        {
            "form": form,
            "title": "Indicador",
            "cancel_url": (
                reverse("management:indicator-detail", args=[indicator.pk])
                if indicator
                else reverse("management:indicator-list")
            ),
            "indicator": indicator,
        },
    )


@login_required
def indicator_detail(request: HttpRequest, pk) -> HttpResponse:
    indicator = get_object_or_404(
        _scoped(
            PerformanceIndicator.objects.select_related(
                "unit",
                "owner",
                "unit_of_measure",
                "service",
                "process",
                "contract",
                "objective",
                "institutional_objective",
            ),
            request,
        ),
        pk=pk,
    )
    measurements = list(
        visible_indicator_measurements(
            indicator.measurements.select_related(
                "measured_by",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
                "source_monitoring_period",
            ),
            request.user,
        )
    )
    for measurement in measurements:
        measurement.workflow = _workflow_actions(
            request.user,
            state=measurement.state,
            reviewer=measurement.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id="" if indicator.unit_id is None else indicator.unit_id,
            can_edit=(
                not measurement.source_monitoring_period_id
                and
                measurement.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and measurement.measured_by_id == request.user.pk
            ),
            can_submit=(
                not measurement.source_monitoring_period_id
                and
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
            "commitments": visible_indicator_commitments(
                indicator.planning_commitments.select_related(
                    "indicator",
                    "objective",
                    "plan_revision__plan__cycle",
                ),
                request.user,
            ),
            "can_publish": has_role(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                unit_id="" if indicator.unit_id is None else str(indicator.unit_id),
            ),
        },
    )


@roles_required(*INDICATOR_WRITE_ROLES)
def measurement_create(request: HttpRequest, pk, measurement_pk=None) -> HttpResponse:
    indicator = get_object_or_404(PerformanceIndicator, pk=pk)
    if measurement_pk is None and not indicator.active:
        raise PermissionDenied("Não é possível medir um indicador inativo.")
    _check_unit(request.user, indicator.unit_id, *INDICATOR_WRITE_ROLES)
    measurement = (
        get_object_or_404(IndicatorMeasurement, pk=measurement_pk, indicator=indicator)
        if measurement_pk
        else None
    )
    if measurement:
        if measurement.source_monitoring_period_id:
            raise PermissionDenied("Medições originadas no planejamento são editadas no período.")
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
            "indicator": indicator,
            "measurement": measurement,
            "navigation_measurement_label": (
                f"Medição {measurement.period_start:%d/%m/%Y}–{measurement.period_end:%d/%m/%Y}"
                if measurement
                else ""
            ),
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
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "action-required"}:
        focus = ""
    if status not in {"", *ChangeStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(external_reference__icontains=query)
            | Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(change_type__label__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if focus == "action-required":
        queryset = queryset.filter(status=ChangeStatus.ASSESSED)
    page = _page(request, queryset)
    focus_label = "mudanças aguardando decisão" if focus else None
    filters = list_filter_context(
        clear_url=reverse("management:change-list"),
        total=page.paginator.count,
        filter_id="change-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Referência, mudança, tipo ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [("action-required", "Aguardando decisão")],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                ChangeStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            focus_label,
            dict(ChangeStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/change_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Avaliação de mudança",
            "cancel_url": (
                reverse("management:change-detail", args=[change.pk])
                if change
                else reverse("management:change-list")
            ),
        },
    )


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
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "active", "attention", "overdue"}:
        focus = ""
    if status not in {"", *ContinuityPlanStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(service__name__icontains=query)
            | Q(process__code__icontains=query)
            | Q(process__name__icontains=query)
            | Q(strategy__label__icontains=query)
            | Q(unit__code__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if focus in {"active", "attention", "overdue"}:
        queryset = queryset.filter(
            status__in=[ContinuityPlanStatus.APPROVED, ContinuityPlanStatus.REVIEW_REQUIRED]
        )
    if focus == "attention":
        queryset = queryset.filter(
            Q(next_review__lt=timezone.localdate())
            | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
        )
    elif focus == "overdue":
        queryset = queryset.filter(next_review__lt=timezone.localdate())
    page = _page(request, queryset)
    labels = {
        "active": "planos de continuidade vigentes",
        "attention": "planos de continuidade em atenção",
        "overdue": "planos de continuidade com revisão vencida",
    }
    filters = list_filter_context(
        clear_url=reverse("management:continuity-list"),
        total=page.paginator.count,
        filter_id="continuity-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, plano, escopo, estratégia ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Vigentes"),
                    ("attention", "Em atenção"),
                    ("overdue", "Revisão vencida"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                ContinuityPlanStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(ContinuityPlanStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/continuity_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Plano de continuidade",
            "cancel_url": (
                reverse("management:continuity-detail", args=[plan.pk])
                if plan
                else reverse("management:continuity-list")
            ),
            "plan": plan,
        },
    )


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
            "plan": plan,
            "exercise": exercise,
            "navigation_exercise_label": (
                f"Exercício {exercise.scheduled_for:%d/%m/%Y}" if exercise else ""
            ),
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
            "plan": exercise.plan,
            "exercise": exercise,
            "navigation_exercise_label": f"Exercício {exercise.scheduled_for:%d/%m/%Y}",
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
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    state = request.GET.get("state", "").strip()
    if focus not in {"", "action-required", "overdue", "latest-approved"}:
        focus = ""
    if state not in {"", *EvaluationState.values}:
        state = ""
    if query:
        queryset = queryset.filter(
            Q(supplier__legal_name__icontains=query)
            | Q(supplier__trade_name__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
            | Q(evaluator__first_name__icontains=query)
            | Q(evaluator__last_name__icontains=query)
            | Q(evaluator__username__icontains=query)
        )
    if state:
        queryset = queryset.filter(state=state)
    if focus == "latest-approved":
        latest = SupplierEvaluation.objects.filter(
            supplier_id=OuterRef("supplier_id"),
            unit_id=OuterRef("unit_id"),
            state=EvaluationState.APPROVED,
        ).order_by("-period_end", "-approved_at", "-pk")
        queryset = queryset.filter(
            state=EvaluationState.APPROVED,
            pk=Subquery(latest.values("pk")[:1]),
        )
    elif focus in {"action-required", "overdue"}:
        queryset = queryset.filter(
            state=EvaluationState.APPROVED,
            action_completed_at__isnull=True,
        ).exclude(action_plan="")
        if focus == "overdue":
            queryset = queryset.filter(action_due__lt=timezone.localdate())
    score_rows = list(
        queryset.values_list(
            "quality_score",
            "timeliness_score",
            "support_score",
            "compliance_score",
        )
    ) if focus == "latest-approved" else []
    average_score = (
        sum(sum(values) / 4 for values in score_rows) / len(score_rows)
        if score_rows
        else None
    )
    page = _page(request, queryset)
    labels = {
        "action-required": "avaliações aprovadas com ação pendente",
        "overdue": "ações de fornecedores vencidas",
        "latest-approved": "última avaliação aprovada por fornecedor e unidade",
    }
    filters = list_filter_context(
        clear_url=reverse("management:supplier-evaluation-list"),
        total=page.paginator.count,
        filter_id="supplier-evaluation-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Fornecedor, unidade ou avaliador",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("action-required", "Ação pendente"),
                    ("overdue", "Ação vencida"),
                    ("latest-approved", "Última aprovada por fornecedor e unidade"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "state",
                "Situação",
                state,
                EvaluationState.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
            dict(EvaluationState.choices).get(state),
        ],
    )
    return render(
        request,
        "management/supplier_evaluation_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "state": state,
            "filter_summary": average_score,
            "filter_summary_label": "Nota média do conjunto",
            "filter_summary_format": "decimal",
            "has_filter_summary": focus == "latest-approved",
            **filters,
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Avaliação de fornecedor",
            "cancel_url": (
                reverse("management:supplier-evaluation-detail", args=[evaluation.pk])
                if evaluation
                else reverse("management:supplier-evaluation-list")
            ),
        },
    )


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
    units = OrganizationUnit.objects.select_related("parent")
    query = request.GET.get("q", "").strip()
    active = request.GET.get("active", "").strip()
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        units = units.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(parent__code__icontains=query)
            | Q(parent__name__icontains=query)
        )
    if active:
        units = units.filter(active=active == "yes")
    page = _page(request, units)
    filters = list_filter_context(
        clear_url=reverse("management:unit-list"),
        total=page.paginator.count,
        filter_id="unit-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, unidade ou unidade superior",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativas"), ("no", "Inativas")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            {"yes": "unidades ativas", "no": "unidades inativas"}.get(active),
        ],
    )
    return render(
        request,
        "management/unit_list.html",
        {"units": page, "page": page, "query": query, "active": active, **filters},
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Unidade organizacional",
            "cancel_url": reverse("management:unit-list"),
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Usuário",
            "cancel_url": (
                reverse("management:user-detail", args=[responsible.pk])
                if responsible
                else reverse("management:user-list")
            ),
        },
    )


@global_roles_required(Role.ADMIN)
def access_role_list(request: HttpRequest) -> HttpResponse:
    roles = AccessRole.objects.annotate(assignment_count=Count("assignments")).prefetch_related(
        "capabilities"
    )
    query = request.GET.get("q", "").strip()
    role_type = request.GET.get("type", "").strip()
    active = request.GET.get("active", "").strip()
    if role_type not in {"", "protected", "custom"}:
        role_type = ""
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        roles = roles.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(capabilities__name__icontains=query)
        ).distinct()
    if role_type:
        roles = roles.filter(protected=role_type == "protected")
    if active:
        roles = roles.filter(active=active == "yes")
    roles = roles.order_by("name", "code")
    page = _page(request, roles)
    filters = list_filter_context(
        clear_url=reverse("management:access-role-list"),
        total=page.paginator.count,
        filter_id="access-role-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, papel, descrição ou capacidade",
            ),
            choice_filter(
                "type",
                "Tipo",
                role_type,
                [("protected", "Padrão protegido"), ("custom", "Personalizado")],
                empty_label="Todos os tipos",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativos"), ("no", "Inativos")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            {"protected": "papéis padrão protegidos", "custom": "papéis personalizados"}.get(
                role_type
            ),
            {"yes": "papéis ativos", "no": "papéis inativos"}.get(active),
        ],
    )
    return render(
        request,
        "management/access_role_list.html",
        {
            "roles": page,
            "page": page,
            "query": query,
            "role_type": role_type,
            "active": active,
            **filters,
        },
    )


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
        {
            "form": form,
            "title": "Papel de acesso",
            "description": "Combine capacidades de negócio e aplique o papel por escopo.",
            "cancel_url": (
                reverse("management:access-role-detail", args=[role.code])
                if role
                else reverse("management:access-role-list")
            ),
        },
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Clonar papel",
            "cancel_url": reverse("management:access-role-detail", args=[source.code]),
        },
    )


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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Atribuição de papel",
            "cancel_url": (
                reverse("management:user-detail", args=[assignment.user_id])
                if assignment
                else reverse("management:user-list")
            ),
        },
    )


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
    try:
        with transaction.atomic():
            assignment.delete()
            AuditEvent.append(
                action="settings.role-assignment.removed",
                object_type="RoleAssignment",
                object_id=str(pk),
                actor=request.user,
                before=before,
            )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:user-detail", pk=user_id)
    messages.success(request, "Atribuição local removida.")
    return redirect("management:user-detail", pk=user_id)


@global_roles_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_list(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    active = request.GET.get("active", "").strip()
    if kind not in {"", *ReferenceValueKind.values}:
        kind = ""
    if active not in {"", "yes", "no"}:
        active = ""
    queryset = ReferenceValue.objects.all()
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(label__icontains=query)
            | Q(description__icontains=query)
        )
    if kind:
        queryset = queryset.filter(kind=kind)
    if active:
        queryset = queryset.filter(active=active == "yes")
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:reference-value-list"),
        total=page.paginator.count,
        filter_id="reference-value-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, rótulo ou descrição",
            ),
            choice_filter(
                "kind",
                "Lista",
                kind,
                ReferenceValueKind.choices,
                empty_label="Todas as listas",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativos"), ("no", "Inativos")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            dict(ReferenceValueKind.choices).get(kind),
            {"yes": "valores ativos", "no": "valores inativos"}.get(active),
        ],
    )
    return render(
        request,
        "management/reference_value_list.html",
        {"page": page, "query": query, "kind": kind, "active": active, **filters},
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
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Valor de seleção",
            "cancel_url": reverse("management:reference-value-list"),
        },
    )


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
def topology_inventory_list(request: HttpRequest) -> HttpResponse:
    inventory_type = request.GET.get("type", "nodes").strip()
    query = request.GET.get("q", "").strip()
    if inventory_type not in {"nodes", "relations"}:
        inventory_type = "nodes"
    visible_nodes = scoped_topology_nodes(
        request.user,
        TopologyNode.objects.select_related("unit", "service", "process", "contract", "supplier"),
    )
    visible_node_ids = visible_nodes.order_by().values("pk")
    if inventory_type == "nodes":
        records = visible_nodes.filter(active=True)
        if query:
            records = records.filter(
                Q(label__icontains=query)
                | Q(external_id__icontains=query)
                | Q(external_source__icontains=query)
            )
    else:
        records = TopologyEdge.objects.filter(
            source_id__in=visible_node_ids,
            target_id__in=visible_node_ids,
        ).select_related("source__unit", "target__unit")
        if query:
            records = records.filter(
                Q(source__label__icontains=query)
                | Q(target__label__icontains=query)
                | Q(notes__icontains=query)
            )
    page = _page(request, records)
    filters = list_filter_context(
        clear_url=reverse("management:topology-inventory-list"),
        total=page.paginator.count,
        filter_id="topology-inventory-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Rótulo, origem, identificador ou observação",
            ),
            choice_filter(
                "type",
                "Tipo",
                inventory_type,
                [("nodes", "Nós ativos"), ("relations", "Relações visíveis")],
                empty_label="Nós ativos",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            "relações visíveis" if inventory_type == "relations" else None,
        ],
    )
    return render(
        request,
        "management/topology_inventory_list.html",
        {
            "page": page,
            "inventory_type": inventory_type,
            "query": query,
            **filters,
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
                    neutralize_spreadsheet_cell(item.ancestor.get_kind_display()),
                    neutralize_spreadsheet_cell(item.ancestor.label),
                    neutralize_spreadsheet_cell(item.descendant.get_kind_display()),
                    neutralize_spreadsheet_cell(item.descendant.label),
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
        {
            "form": form,
            "title": f"Definir unidade de {node.label}",
            "cancel_url": f"{reverse('management:topology')}?root={node.pk}",
        },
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
            "cancel_url": (
                f"{reverse('management:topology')}?root={edge.source_id}"
                if edge
                else reverse("management:topology")
            ),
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
    PublicationResource.GUIDING_DOCUMENT: GuidingDocument,
    PublicationResource.INDICATOR: PerformanceIndicator,
    PublicationResource.PLAN: ICTPlan,
}


@login_required
def publication_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_publications(request.user).select_related("updated_by", "submitted_by")
    state = request.GET.get("state", "").strip()
    query = request.GET.get("q", "").strip()
    if state not in {"", *PublicationState.values}:
        state = ""
    if state:
        queryset = queryset.filter(state=state)
    if query:
        queryset = queryset.filter(title__icontains=query)
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:publication-list"),
        total=page.paginator.count,
        filter_id="publication-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Título da publicação"),
            choice_filter(
                "state",
                "Situação",
                state,
                PublicationState.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            dict(PublicationState.choices).get(state),
        ],
    )
    return render(
        request,
        "management/publication_list.html",
        {
            "page": page,
            "state": state,
            "query": query,
            **filters,
        },
    )


def _publication_source_title(resource) -> str:
    if isinstance(resource, GuidingDocument):
        revision = resource.current_revision
        return f"{resource.code} — {revision.title}" if revision else resource.code
    if isinstance(resource, PerformanceIndicator):
        return f"{resource.code} — {resource.name}"
    if isinstance(resource, ICTPlan):
        return f"{resource.code} — {resource.title}"
    if isinstance(resource, Contract):
        return f"{resource.display_number} — {resource.supplier.legal_name}"
    if isinstance(resource, ITProcess):
        return f"{resource.code} — {resource.name}"
    return str(resource)


def _publication_source_units(resource) -> tuple[list[str], str]:
    if isinstance(resource, ICTPlan):
        if resource.cycle.scope == "INSTITUTIONAL":
            return ["global"], "Institucional"
        units = list(resource.cycle.covered_units.all())
        return [str(unit.pk) for unit in units], ", ".join(unit.code for unit in units)
    unit = getattr(resource, "unit", None)
    if unit is None:
        return ["global"], "Institucional"
    return [str(unit.pk)], f"{unit.code} — {unit.name}"


@roles_required(CapabilityCode.PUBLICATIONS_PREPARE)
def publication_source_list(request: HttpRequest) -> HttpResponse:
    selected_type = request.GET.get("type", "").strip()
    query = request.GET.get("q", "").strip()
    selected_unit = request.GET.get("unit", "").strip()
    if selected_type not in PublicationResource.values:
        selected_type = ""

    source_querysets = {
        PublicationResource.SERVICE: Service.objects.select_related("unit"),
        PublicationResource.PROCESS: ITProcess.objects.select_related("unit", "category"),
        PublicationResource.SUPPLIER: Supplier.objects.select_related("category"),
        PublicationResource.CONTRACT: Contract.objects.select_related(
            "unit", "supplier"
        ).prefetch_related("instruments"),
        PublicationResource.PAGE: InstitutionalPage.objects.all(),
        PublicationResource.GUIDING_DOCUMENT: GuidingDocument.objects.select_related(
            "unit", "current_revision"
        ),
        PublicationResource.INDICATOR: PerformanceIndicator.objects.select_related(
            "unit",
            "unit_of_measure",
            "service",
            "process",
            "contract",
            "objective",
        ).filter(measurements__state=MeasurementState.APPROVED).distinct(),
        PublicationResource.PLAN: ICTPlan.objects.select_related(
            "cycle", "current_revision"
        ).prefetch_related("cycle__covered_units", "current_revision__artifacts"),
    }
    type_labels = dict(PublicationResource.choices)
    candidates = []
    unit_options: dict[str, str] = {}
    for resource_type, queryset in source_querysets.items():
        if selected_type and resource_type != selected_type:
            continue
        for resource in queryset.iterator(chunk_size=200):
            if not can_prepare_resource(request.user, resource):
                continue
            title = _publication_source_title(resource)
            if query and query.casefold() not in title.casefold():
                continue
            try:
                resource_payload(resource)
            except ValidationError:
                continue
            unit_ids, unit_label = _publication_source_units(resource)
            for unit_id in unit_ids:
                if unit_id == "global":
                    unit_options[unit_id] = "Institucional / sem unidade"
                else:
                    unit = next(
                        (
                            candidate
                            for candidate in (
                                [getattr(resource, "unit", None)]
                                if not isinstance(resource, ICTPlan)
                                else list(resource.cycle.covered_units.all())
                            )
                            if candidate and str(candidate.pk) == unit_id
                        ),
                        None,
                    )
                    if unit:
                        unit_options[unit_id] = f"{unit.code} — {unit.name}"
            candidates.append(
                {
                    "resource_type": resource_type,
                    "type_label": type_labels[resource_type],
                    "resource_id": resource.pk,
                    "title": title,
                    "unit_ids": unit_ids,
                    "unit_label": unit_label,
                }
            )

    if selected_unit and selected_unit not in unit_options:
        selected_unit = ""
    if selected_unit:
        candidates = [item for item in candidates if selected_unit in item["unit_ids"]]

    existing = {
        (publication.resource_type, publication.resource_id): publication
        for publication in Publication.objects.filter(
            resource_id__in=[item["resource_id"] for item in candidates]
        )
    }
    for item in candidates:
        item["publication"] = existing.get((item["resource_type"], item["resource_id"]))
    candidates.sort(key=lambda item: (item["type_label"].casefold(), item["title"].casefold()))
    ordered_units = sorted(
        unit_options.items(),
        key=lambda item: (item[0] != "global", item[1].casefold()),
    )
    return render(
        request,
        "management/publication_source_list.html",
        {
            "page": _page(request, candidates, per_page=25),
            "query": query,
            "selected_type": selected_type,
            "selected_unit": selected_unit,
            "type_choices": PublicationResource.choices,
            "unit_options": ordered_units,
        },
    )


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
        if isinstance(resource, GuidingDocument):
            return redirect("management:guiding-document-detail", pk=resource.pk)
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
    if publication.resource_type == PublicationResource.PLAN:
        can_override_owner = has_publication_capability(request.user, Role.ADMIN, publication)
    if request.method == "POST":
        can_prepare = has_publication_capability(
            request.user,
            CapabilityCode.PUBLICATIONS_PREPARE,
            publication,
        )
        if publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED} or not can_prepare:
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
    if publication.resource_type == PublicationResource.PLAN:
        workflow["reviewer_choices"] = [
            user
            for user in get_user_model().objects.filter(is_active=True).exclude(
                pk=publication.submitted_by_id or request.user.pk
            )
            if has_publication_capability(
                user,
                CapabilityCode.PUBLICATIONS_REVIEW,
                publication,
            )
        ]
        workflow["can_decide"] = bool(
            publication.state == PublicationState.REVIEW
            and publication.reviewer_id == request.user.pk
            and has_publication_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_REVIEW,
                publication,
            )
        )
        workflow["can_reassign"] = bool(
            publication.state == PublicationState.REVIEW
            and has_publication_capability(request.user, Role.ADMIN, publication)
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
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = get_object_or_404(
                get_user_model().objects.filter(is_active=True), pk=request.POST.get("reviewer")
            )
        else:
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
    if publication.resource_type == PublicationResource.PLAN:
        if not has_publication_capability(request.user, Role.ADMIN, publication):
            raise PermissionDenied
    else:
        _check_unit(request.user, publication_unit_id(publication), Role.ADMIN)
    try:
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = get_object_or_404(
                get_user_model().objects.filter(is_active=True), pk=request.POST.get("reviewer")
            )
            reason = _posted_reason(request)
        else:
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
        status_labels["PROCESSING"] = "Processando / importando"
    if status not in {"", *status_labels}:
        status = ""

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
    if can_view_contract_imports and import_type in {"", "contract"}:
        contract_imports = ImportBatch.objects.all()
        if query:
            contract_imports = contract_imports.filter(
                Q(original_name__icontains=query)
                | Q(uploaded_by__username__icontains=query)
                | Q(uploaded_by__first_name__icontains=query)
                | Q(uploaded_by__last_name__icontains=query)
            )
        if status:
            contract_imports = contract_imports.filter(status=status)
        projections.append(
            contract_imports.annotate(
                import_kind=Value("contract", output_field=CharField()),
                import_type=Value("Contratos", output_field=CharField()),
                import_version=Value("", output_field=CharField()),
                uploaded_by_name=F("uploaded_by__username"),
            )
            .values(*projection_fields)
            .order_by()
        )
    if can_view_scf_imports and import_type in {"", "scf"}:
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
            scf_imports = scf_imports.filter(status=status)
        projections.append(
            scf_imports.annotate(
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

    type_choices = [
        (value, label)
        for value, label in [("contract", "Contratos"), ("scf", "Catálogo SCF")]
        if value in available_types
    ]
    filters = list_filter_context(
        clear_url=reverse("management:import-list"),
        total=page.paginator.count,
        filter_id="import-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Arquivo, versão ou usuário",
            ),
            choice_filter(
                "type",
                "Tipo",
                import_type,
                type_choices,
                empty_label="Todos os tipos",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                status_labels.items(),
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            dict(type_choices).get(import_type),
            status_labels.get(status),
        ],
    )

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
            "query": query,
            "import_type": import_type,
            "status": status,
            **filters,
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
    source = request.GET.get("source", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()
    source_choices = list(
        AuditEvent.objects.order_by().values_list("source", "source").distinct()
    )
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
    if query:
        queryset = queryset.filter(
            Q(action__icontains=query)
            | Q(object_type__icontains=query)
            | Q(object_id__icontains=query)
            | Q(actor_identifier__icontains=query)
            | Q(request_id__icontains=query)
        )
    if source:
        queryset = queryset.filter(source=source)
    if date_from:
        queryset = queryset.filter(occurred_at__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(occurred_at__date__lte=date_to)
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:audit-list"),
        total=page.paginator.count,
        filter_id="audit-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Ação, objeto, usuário ou request ID",
            ),
            choice_filter(
                "source",
                "Origem",
                source,
                source_choices,
                empty_label="Todas as origens",
            ),
            date_filter("date_from", "Data inicial", date_from),
            date_filter("date_to", "Data final", date_to),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            f"origem: {source}" if source else None,
            f"a partir de {date.fromisoformat(date_from):%d/%m/%Y}" if date_from else None,
            f"até {date.fromisoformat(date_to):%d/%m/%Y}" if date_to else None,
        ],
    )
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
            "description": "Selecione a versão e informe as credenciais exigidas pelas APIs do GLPI.",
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
        client.test_connection()
    except Exception as exc:
        connection.last_error = str(exc)[:8000]
        connection.save(update_fields=["last_error", "updated_at"])
        messages.error(request, "Não foi possível autenticar ou consultar o GLPI.")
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


def _planning_cycle_tab_url(cycle_pk, tab: str) -> str:
    return f"{reverse('management:planning-cycle-detail', args=[cycle_pk])}?tab={tab}"


@login_required
def planning_list(request: HttpRequest) -> HttpResponse:
    focus = request.GET.get("focus", "").strip()
    query = request.GET.get("q", "").strip()
    if focus not in {"", "approved-plans", "attention-cycles"}:
        focus = ""
    cycles = scoped_planning_cycles(request.user).annotate(
        plan_count=Count("plans", distinct=True),
        foundation_count=Count("foundation_revisions", distinct=True),
    ).order_by("-active", "code")
    if query and focus != "approved-plans":
        cycles = cycles.filter(Q(code__icontains=query) | Q(title__icontains=query))
    plans = None
    if focus == "approved-plans":
        plans = ICTPlan.objects.filter(
            cycle_id__in=cycles.order_by().values("pk"),
            current_revision__isnull=False,
        ).select_related("cycle", "current_revision")
        if query:
            plans = plans.filter(
                Q(code__icontains=query)
                | Q(title__icontains=query)
                | Q(cycle__code__icontains=query)
                | Q(cycle__title__icontains=query)
            )
        page = _page(request, plans)
    elif focus == "attention-cycles":
        review_horizon = timezone.localdate() + timedelta(days=30)
        candidates = list(
            cycles.prefetch_related(
                "foundation_revisions",
                "plans__revisions",
                "plans__current_revision",
            )
        )
        candidates = [
            cycle
            for cycle in candidates
            if any(
                foundation.state
                in {
                    PlanningFoundationState.PREPARATION_REVIEW,
                    PlanningFoundationState.PREPARATION_RETURNED,
                    PlanningFoundationState.INVENTORY_REVIEW,
                    PlanningFoundationState.INVENTORY_RETURNED,
                }
                for foundation in cycle.foundation_revisions.all()
            )
            or any(
                revision.state in {ICTPlanRevisionState.REVIEW, ICTPlanRevisionState.RETURNED}
                for plan in cycle.plans.all()
                for revision in plan.revisions.all()
            )
            or any(
                plan.current_revision
                and plan.current_revision.next_review <= review_horizon
                for plan in cycle.plans.all()
            )
        ]
        page = _page(request, candidates)
    else:
        page = _page(request, cycles)
    labels = {
        "approved-plans": "planos aprovados vigentes",
        "attention-cycles": "ciclos que requerem atenção",
    }
    filters = list_filter_context(
        clear_url=reverse("management:planning-list"),
        total=page.paginator.count,
        filter_id="planning-filters",
        controls=[
            search_filter("q", "Pesquisar", query, placeholder="Código ou título"),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("approved-plans", "Planos aprovados vigentes"),
                    ("attention-cycles", "Ciclos que requerem atenção"),
                ],
                empty_label="Todos os ciclos",
            ),
        ],
        active_labels=[
            f'busca: “{query}”' if query else None,
            labels.get(focus),
        ],
    )
    return render(
        request,
        "management/planning_list.html",
        {
            "cycles": page if plans is None else [],
            "plans": page if plans is not None else None,
            "plan_mode": plans is not None,
            "page": page,
            "focus": focus,
            "query": query,
            "can_create": has_role(request.user, CapabilityCode.PLANNING_MANAGE),
            **filters,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_cycle_edit(request: HttpRequest, pk=None) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=pk) if pk else None
    if cycle:
        ensure_cycle_manager(request.user, cycle)
    form = PlanningCycleForm(request.POST or None, instance=cycle)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                if cycle is not None:
                    locked_cycle = PlanningCycle.objects.select_for_update(of=("self",)).get(
                        pk=cycle.pk
                    )
                    ensure_cycle_update_scope(
                        request.user,
                        locked_cycle,
                        requested_scope=form.cleaned_data["scope"],
                        requested_units=form.cleaned_data["covered_units"],
                        requested_owner=form.cleaned_data["owner"],
                    )
                item = form.save(commit=False)
                if item._state.adding:
                    item.created_by = request.user
                item.save()
                form.save_m2m()
                if cycle is None:
                    initialize_cycle(item, request.user)
            messages.success(request, "Ciclo de planejamento salvo.")
            return redirect("management:planning-cycle-detail", pk=item.pk)
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Novo ciclo de planejamento" if cycle is None else "Editar ciclo",
            "cancel_url": (
                reverse("management:planning-cycle-detail", args=[cycle.pk])
                if cycle
                else reverse("management:planning-list")
            ),
            "navigation_cycle": cycle,
        },
    )


def _planning_visible_items(queryset, user, cycle):
    if can_view_cycle(user, cycle, restricted=True):
        return queryset
    return queryset.exclude(visibility=PlanningVisibility.RESTRICTED)


@login_required
def planning_cycle_detail(request: HttpRequest, pk) -> HttpResponse:
    cycle = get_object_or_404(scoped_planning_cycles(request.user), pk=pk)
    foundations = list(
        cycle.foundation_revisions.select_related("predecessor", "submitted_by").prefetch_related(
            "decisions", "priority_criteria"
        )
    )
    foundation = next(
        (item for item in foundations if item.state != PlanningFoundationState.READY),
        cycle.current_foundation,
    )
    plans = list(
        cycle.plans.select_related("current_revision").prefetch_related(
            "revisions__artifacts", "revisions__decisions", "revisions__monitoring_periods"
        )
    )
    for plan in plans:
        plan.ui_revisions = list(plan.revisions.all())
        plan.ui_has_open = any(
            revision.state
            in {
                ICTPlanRevisionState.DRAFT,
                ICTPlanRevisionState.REVIEW,
                ICTPlanRevisionState.RETURNED,
            }
            for revision in plan.ui_revisions
        )
        for revision in plan.ui_revisions:
            revision.ui_themes = list(
                _planning_visible_items(
                    PlanningStrategicTheme.objects.filter(plan_revision=revision),
                    request.user,
                    cycle,
                )
            )
            revision.ui_objectives = list(
                _planning_visible_items(
                    ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision).select_related(
                        "objective"
                    ).prefetch_related(
                        "institutional_alignments__institutional_objective_version__objective"
                    ),
                    request.user,
                    cycle,
                )
            )
            revision.ui_indicators = list(
                _planning_visible_items(
                    PlanningIndicatorCommitment.objects.filter(
                        plan_revision=revision
                    ).select_related("indicator", "objective"),
                    request.user,
                    cycle,
                )
            )
            commitment_measurements = _latest_approved_measurements_by_year(
                [item.indicator_id for item in revision.ui_indicators]
            )
            for item in revision.ui_indicators:
                item.ui_last_measurement = None
                for year in range(revision.start_date.year, revision.end_date.year + 1):
                    measurement = commitment_measurements.get(
                        (item.indicator_id, year)
                    )
                    if measurement is not None and (
                        item.ui_last_measurement is None
                        or measurement.period_end > item.ui_last_measurement.period_end
                    ):
                        item.ui_last_measurement = measurement
            revision.ui_goals = list(
                _planning_visible_items(
                    PlanningGoal.objects.filter(plan_revision=revision),
                    request.user,
                    cycle,
                )
            )
            revision.ui_actions = list(
                _planning_visible_items(
                    PlanningAction.objects.filter(plan_revision=revision),
                    request.user,
                    cycle,
                )
            )
            revision.ui_budgets = list(
                _planning_visible_items(
                    PlanningBudgetItem.objects.filter(plan_revision=revision),
                    request.user,
                    cycle,
                )
            )
            revision.ui_risks = list(
                _planning_visible_items(
                    PlanningRisk.objects.filter(plan_revision=revision),
                    request.user,
                    cycle,
                )
            )
    needs = PlanningNeed.objects.none()
    campaign = None
    if foundation:
        campaign = getattr(foundation, "need_campaign", None)
        if campaign:
            needs = _planning_visible_items(
                campaign.needs.select_related("unit", "requester", "merged_into").prefetch_related(
                    "scores__criterion",
                    "institutional_alignments__institutional_objective_version__objective",
                ),
                request.user,
                cycle,
            )
    return render(
        request,
        "management/planning_cycle_detail.html",
        {
            "cycle": cycle,
            "foundation": foundation,
            "foundations": foundations,
            "plans": plans,
            "campaign": campaign,
            "needs": needs,
            "tab": request.GET.get("tab", "overview"),
            "can_manage": _planning_can_manage(request.user, cycle),
            "can_approve": _planning_has_scope(
                request.user, cycle, CapabilityCode.PLANNING_APPROVE
            ),
            "can_monitor": _planning_has_scope(
                request.user, cycle, CapabilityCode.PLANNING_MONITOR
            ),
            "can_publish": _planning_has_scope(
                request.user, cycle, CapabilityCode.PUBLICATIONS_PREPARE
            ),
            "can_view_restricted": can_view_cycle(request.user, cycle, restricted=True),
            "team_members": _planning_visible_items(
                cycle.team_memberships.filter(active=True).select_related("user", "unit"),
                request.user,
                cycle,
            ),
            "references": (
                _planning_visible_items(
                    PlanningReferenceDocument.objects.filter(foundation=foundation),
                    request.user,
                    cycle,
                )
                if foundation
                else []
            ),
            "guiding_documents": (
                _planning_visible_items(
                    PlanningGuidingDocument.objects.filter(foundation=foundation)
                    .select_related("document_revision__document")
                    .prefetch_related(
                        "document_revision__institutional_objective_versions__objective"
                    ),
                    request.user,
                    cycle,
                )
                if foundation
                else []
            ),
            "principles": (
                _planning_visible_items(
                    PlanningPrinciple.objects.filter(foundation=foundation),
                    request.user,
                    cycle,
                )
                if foundation
                else []
            ),
            "swot_items": (
                _planning_visible_items(
                    PlanningSWOTItem.objects.filter(foundation=foundation),
                    request.user,
                    cycle,
                )
                if foundation
                else []
            ),
            "criteria": (
                _planning_visible_items(
                    PlanningPriorityCriterion.objects.filter(foundation=foundation),
                    request.user,
                    cycle,
                )
                if foundation
                else []
            ),
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_team_member_edit(request: HttpRequest, cycle_pk, pk=None) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=cycle_pk)
    ensure_cycle_manager(request.user, cycle)
    member = get_object_or_404(PlanningTeamMember, pk=pk, cycle=cycle) if pk else None
    unit_queryset = (
        cycle.covered_units.filter(active=True)
        if cycle.scope != "INSTITUTIONAL"
        else OrganizationUnit.objects.filter(active=True)
    )
    form = PlanningTeamMemberForm(
        request.POST or None,
        instance=member,
        user_queryset=get_user_model().objects.filter(is_active=True),
        unit_queryset=unit_queryset,
    )
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.cycle = cycle
        try:
            item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Participação na equipe de planejamento salva.")
            return redirect(_planning_cycle_tab_url(cycle.pk, "preparation"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Integrante da equipe de planejamento",
            "cancel_url": _planning_cycle_tab_url(cycle.pk, "preparation"),
            "navigation_cycle": cycle,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_foundation_edit(request: HttpRequest, cycle_pk, pk=None) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=cycle_pk)
    ensure_cycle_manager(request.user, cycle)
    foundation = (
        get_object_or_404(PlanningFoundationRevision, pk=pk, cycle=cycle) if pk else None
    )
    if foundation is None and cycle.foundation_revisions.exclude(
        state=PlanningFoundationState.READY
    ).exists():
        raise PermissionDenied("O ciclo já possui uma base em elaboração.")
    form = PlanningFoundationForm(request.POST or None, instance=foundation)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                if foundation is None:
                    item.cycle = cycle
                    item.revision = (
                        cycle.foundation_revisions.aggregate(value=Max("revision"))["value"] or 0
                    ) + 1
                    item.predecessor = cycle.current_foundation
                    item.created_by = request.user
                item.save()
            messages.success(request, "Base comum do planejamento salva.")
            return redirect(_planning_cycle_tab_url(cycle.pk, "preparation"))
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Preparação e diagnóstico",
            "cancel_url": _planning_cycle_tab_url(cycle.pk, "preparation"),
            "navigation_cycle": cycle,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_campaign_edit(request: HttpRequest, foundation_pk) -> HttpResponse:
    foundation = get_object_or_404(
        PlanningFoundationRevision.objects.select_related("cycle"), pk=foundation_pk
    )
    ensure_cycle_manager(request.user, foundation.cycle)
    campaign = getattr(foundation, "need_campaign", None)
    if campaign and campaign.state != PlanningNeedCampaignState.DRAFT:
        raise PermissionDenied("Somente a campanha em rascunho pode ser editada.")
    form = PlanningNeedCampaignForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.foundation = foundation
        if campaign is None:
            item.created_by = request.user
        try:
            item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Campanha de necessidades salva.")
            return redirect(_planning_cycle_tab_url(foundation.cycle_id, "needs"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Campanha de necessidades",
            "cancel_url": _planning_cycle_tab_url(foundation.cycle_id, "needs"),
            "navigation_cycle": foundation.cycle,
        },
    )


_PLANNING_CONTENT = {
    "documento-direcionador": (
        PlanningGuidingDocument,
        "foundation",
        "Documento direcionador institucional",
    ),
    "referencia": (PlanningReferenceDocument, "foundation", "Documento de referência"),
    "principio": (PlanningPrinciple, "foundation", "Princípio ou diretriz"),
    "swot": (PlanningSWOTItem, "foundation", "Item da análise SWOT"),
    "secao-base": (PlanningFoundationSection, "foundation", "Seção narrativa da base"),
    "criterio": (PlanningPriorityCriterion, "foundation", "Critério de priorização"),
    "tema": (PlanningStrategicTheme, "plan_revision", "Tema estratégico"),
    "objetivo": (
        ICTStrategicObjectiveVersion,
        "plan_revision",
        "Objetivo Estratégico de TIC (OETIC)",
    ),
    "indicador": (
        PlanningIndicatorCommitment,
        "plan_revision",
        "Compromisso de indicador",
    ),
    "meta": (PlanningGoal, "plan_revision", "Meta do plano"),
    "acao": (PlanningAction, "plan_revision", "Ação do plano"),
    "marco": (PlanningMilestone, "plan_revision", "Marco da ação"),
    "pessoal": (PlanningPersonnelAction, "plan_revision", "Ação de pessoal"),
    "orcamento": (PlanningBudgetItem, "plan_revision", "Item orçamentário"),
    "fator-critico": (
        PlanningCriticalSuccessFactor,
        "plan_revision",
        "Fator crítico de sucesso",
    ),
    "risco": (PlanningRisk, "plan_revision", "Risco do plano"),
    "secao-plano": (PlanningPlanSection, "plan_revision", "Seção narrativa do plano"),
}

_PLANNING_CONTENT_TABS = {
    "documento-direcionador": "preparation",
    "referencia": "preparation",
    "principio": "preparation",
    "swot": "preparation",
    "secao-base": "preparation",
    "criterio": "needs",
    "tema": "strategy",
    "objetivo": "strategy",
    "indicador": "strategy",
    "secao-plano": "strategy",
    "meta": "actions",
    "acao": "actions",
    "marco": "actions",
    "pessoal": "actions",
    "orcamento": "actions",
    "fator-critico": "actions",
    "risco": "actions",
}


def _limit_planning_content_form(form, parent, parent_field: str, request) -> None:
    if parent_field == "foundation":
        if "document_revision" in form.fields:
            today = timezone.localdate()
            current_ids = GuidingDocument.objects.filter(
                kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
                current_revision__state=GuidingDocumentRevisionState.APPROVED,
                current_revision__effective_from__lte=today,
            ).filter(
                Q(current_revision__effective_to__isnull=True)
                | Q(current_revision__effective_to__gte=today)
            ).values("current_revision_id")
            form.fields["document_revision"].queryset = (
                GuidingDocumentRevision.objects.filter(pk__in=current_ids)
                .select_related("document")
                .order_by("document__code")
            )
        if "template_section" in form.fields:
            form.fields["template_section"].queryset = parent.cycle.template.optional_sections.filter(
                active=True
            )
        return
    strategic_revision = parent.strategic_plan_revision or parent
    querysets = {
        "theme": PlanningStrategicTheme.objects.filter(plan_revision=parent),
        "objective": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=parent.strategic_plan_revision or parent
        ),
        "strategic_objective": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=strategic_revision
        ),
        "goal": PlanningGoal.objects.filter(plan_revision=parent),
        "action": PlanningAction.objects.filter(plan_revision=parent),
        "needs": PlanningNeed.objects.filter(
            campaign__foundation=parent.foundation,
            state=PlanningNeedState.ACCEPTED,
        ),
        "indicator_commitments": PlanningIndicatorCommitment.objects.filter(
            plan_revision__in=[parent, strategic_revision]
        ),
        "template_section": parent.plan.cycle.template.optional_sections.filter(active=True),
    }
    for field, queryset in querysets.items():
        if field in form.fields:
            form.fields[field].queryset = queryset
    if "indicator" in form.fields:
        current_indicator_id = getattr(form.instance, "indicator_id", None)
        indicators = PerformanceIndicator.objects.filter(
            periodicity=parent.plan.cycle.monitoring_cadence,
        ).filter(
            Q(active=True) | Q(pk=current_indicator_id)
        )
        if parent.plan.kind == "PETI":
            indicators = indicators.filter(
                management_level=IndicatorManagementLevel.STRATEGIC
            )
        elif parent.plan.kind == "PDTI":
            indicators = indicators.filter(
                management_level__in=[
                    IndicatorManagementLevel.TACTICAL,
                    IndicatorManagementLevel.OPERATIONAL,
                ]
            )
        if parent.plan.cycle.scope != "INSTITUTIONAL":
            indicators = indicators.filter(
                Q(unit__isnull=True)
                | Q(unit__in=parent.plan.cycle.covered_units.all())
            )
        form.fields["indicator"].queryset = indicators.select_related(
            "unit", "unit_of_measure"
        )
    for field, model in (("services", Service), ("processes", ITProcess), ("contracts", Contract)):
        if field in form.fields:
            form.fields[field].queryset = _scoped(model.objects.all(), request)


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_content_edit(request: HttpRequest, kind: str, parent_pk, pk=None) -> HttpResponse:
    if kind not in _PLANNING_CONTENT:
        raise Http404
    model, parent_field, title = _PLANNING_CONTENT[kind]
    parent_model = PlanningFoundationRevision if parent_field == "foundation" else ICTPlanRevision
    parent = get_object_or_404(parent_model, pk=parent_pk)
    cycle = parent.cycle if parent_field == "foundation" else parent.plan.cycle
    parent_url = _planning_cycle_tab_url(cycle.pk, _PLANNING_CONTENT_TABS[kind])
    ensure_cycle_manager(request.user, cycle)
    item = get_object_or_404(model, pk=pk, **{parent_field: parent}) if pk else None
    exclude = [parent_field]
    if model is PlanningAction:
        exclude.append("predecessor_action")
    if model is ICTStrategicObjectiveVersion:
        form_class = ICTStrategicObjectiveVersionForm
    elif model is PlanningGuidingDocument:
        form_class = PlanningGuidingDocumentForm
    else:
        form_class = modelform_factory(model, form=StyledModelForm, exclude=exclude)
    initial = {}
    if model is ICTStrategicObjectiveVersion and item is None:
        initial = {"start_date": parent.start_date, "target_date": parent.end_date}
    form = form_class(request.POST or None, instance=item, initial=initial)
    if model is ICTStrategicObjectiveVersion and item is None:
        mode = request.GET.get("mode")
        if mode == "new":
            form.fields.pop("existing_objective")
            form.fields["new_code"].required = True
        elif mode == "existing":
            form.fields.pop("new_code")
            form.fields.pop("new_unit")
            form.fields["existing_objective"].required = True
    _limit_planning_content_form(form, parent, parent_field, request)
    if model is PlanningGuidingDocument and item is None:
        selected_ids = PlanningGuidingDocument.objects.filter(
            foundation=parent
        ).values_list("document_revision_id", flat=True)
        form.fields["document_revision"].queryset = form.fields[
            "document_revision"
        ].queryset.exclude(pk__in=selected_ids)
    if model is ICTStrategicObjectiveVersion and item is None:
        available = objective_catalog(request.user)
        covered_ids = set(parent.plan.cycle.covered_units.values_list("pk", flat=True))
        if parent.plan.cycle.scope != "INSTITUTIONAL":
            available = [
                objective
                for objective in available
                if objective.unit_id is None or objective.unit_id in covered_ids
            ]
            if "new_unit" in form.fields:
                form.fields["new_unit"].queryset = parent.plan.cycle.covered_units.filter(active=True)
        elif "new_unit" in form.fields:
            form.fields["new_unit"].queryset = scope_queryset(
                OrganizationUnit.objects.filter(active=True),
                request.user,
                roles=(CapabilityCode.PLANNING_MANAGE,),
            )
        linked_ids = ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=parent
        ).values_list("objective_id", flat=True)
        if "existing_objective" in form.fields:
            form.fields["existing_objective"].queryset = ICTStrategicObjective.objects.filter(
                pk__in=[objective.pk for objective in available]
            ).exclude(pk__in=linked_ids)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        setattr(saved, parent_field, parent)
        try:
            with transaction.atomic():
                if model is ICTStrategicObjectiveVersion and item is None:
                    objective = form.cleaned_data.get("existing_objective")
                    if objective is None:
                        objective = ICTStrategicObjective.objects.create(
                            code=form.cleaned_data["new_code"],
                            unit=form.cleaned_data.get("new_unit"),
                        )
                    saved.objective = objective
                    saved.origin = "PLANNING"
                saved.save()
                form.save_m2m()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, f"{title} salvo.")
            return redirect(parent_url)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": title,
            "cancel_url": parent_url,
            "navigation_cycle": cycle,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_content_delete(request: HttpRequest, kind: str, pk) -> HttpResponse:
    if kind not in _PLANNING_CONTENT:
        raise Http404
    model, parent_field, _title = _PLANNING_CONTENT[kind]
    item = get_object_or_404(model, pk=pk)
    parent = getattr(item, parent_field)
    cycle = parent.cycle if parent_field == "foundation" else parent.plan.cycle
    ensure_cycle_manager(request.user, cycle)
    try:
        item.delete()
        messages.success(request, "Conteúdo removido.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_planning_cycle_tab_url(cycle.pk, _PLANNING_CONTENT_TABS[kind]))


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_indicator_commitment_sync(request: HttpRequest, pk) -> HttpResponse:
    commitment = get_object_or_404(
        PlanningIndicatorCommitment.objects.select_related(
            "plan_revision__plan__cycle", "indicator"
        ),
        pk=pk,
    )
    try:
        sync_indicator_commitment(commitment, request.user)
        messages.success(request, "Definição atual do indicador aceita na minuta.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(
        _planning_cycle_tab_url(commitment.plan_revision.plan.cycle_id, "strategy")
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_ict_alignment_edit(
    request: HttpRequest,
    objective_pk,
    pk=None,
) -> HttpResponse:
    objective = get_object_or_404(
        ICTStrategicObjectiveVersion.objects.select_related(
            "plan_revision__plan__cycle", "objective"
        ),
        pk=objective_pk,
    )
    cycle = objective.plan_revision.plan.cycle
    ensure_cycle_manager(request.user, cycle)
    item = (
        get_object_or_404(
            ICTObjectiveAlignment,
            pk=pk,
            ict_objective_version=objective,
        )
        if pk
        else None
    )
    form = ICTObjectiveAlignmentForm(request.POST or None, instance=item)
    queryset = InstitutionalObjectiveVersion.objects.filter(
        document_revision__planning_sources__foundation=objective.plan_revision.foundation
    ).select_related("objective", "document_revision__document")
    if item is None:
        queryset = queryset.exclude(
            pk__in=objective.institutional_alignments.values_list(
                "institutional_objective_version_id", flat=True
            )
        )
    form.fields["institutional_objective_version"].queryset = queryset.order_by(
        "document_revision__document__code", "sort_order", "objective__code"
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.ict_objective_version = objective
        try:
            saved.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Alinhamento OEI → OETIC salvo.")
            return redirect(_planning_cycle_tab_url(cycle.pk, "strategy"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Alinhamento institucional do OETIC {objective.code}",
            "cancel_url": _planning_cycle_tab_url(cycle.pk, "strategy"),
            "navigation_cycle": cycle,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_ict_alignment_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        ICTObjectiveAlignment.objects.select_related(
            "ict_objective_version__plan_revision__plan__cycle"
        ),
        pk=pk,
    )
    cycle = item.ict_objective_version.plan_revision.plan.cycle
    ensure_cycle_manager(request.user, cycle)
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Alinhamento OEI → OETIC removido.")
    return redirect(_planning_cycle_tab_url(cycle.pk, "strategy"))


@login_required
def planning_need_alignment_edit(
    request: HttpRequest,
    need_pk,
    pk=None,
) -> HttpResponse:
    need = get_object_or_404(
        PlanningNeed.objects.select_related(
            "campaign__foundation__cycle", "unit", "requester"
        ),
        pk=need_pk,
    )
    cycle = need.campaign.foundation.cycle
    ensure_need_contributor(request.user, need.campaign, need.unit)
    if need.requester_id != request.user.pk or need.state not in {
        PlanningNeedState.DRAFT,
        PlanningNeedState.RETURNED,
    }:
        raise PermissionDenied("O alinhamento da necessidade não está editável por você.")
    item = (
        get_object_or_404(PlanningNeedAlignment, pk=pk, need=need) if pk else None
    )
    form = PlanningNeedAlignmentForm(request.POST or None, instance=item)
    queryset = InstitutionalObjectiveVersion.objects.filter(
        document_revision__planning_sources__foundation=need.campaign.foundation
    ).select_related("objective", "document_revision__document")
    if item is None:
        queryset = queryset.exclude(
            pk__in=need.institutional_alignments.values_list(
                "institutional_objective_version_id", flat=True
            )
        )
    form.fields["institutional_objective_version"].queryset = queryset.order_by(
        "document_revision__document__code", "sort_order", "objective__code"
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.need = need
        try:
            ensure_need_campaign_collecting(need.campaign)
            saved.save()
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(
                None,
                _error_message(exc) if isinstance(exc, ValidationError) else str(exc),
            )
        else:
            messages.success(request, "Alinhamento da necessidade ao OEI salvo.")
            return redirect(_planning_cycle_tab_url(cycle.pk, "needs"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Alinhamento institucional da necessidade {need.code}",
            "cancel_url": _planning_cycle_tab_url(cycle.pk, "needs"),
            "navigation_cycle": cycle,
        },
    )


@login_required
@require_POST
def planning_need_alignment_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        PlanningNeedAlignment.objects.select_related(
            "need__campaign__foundation__cycle", "need__unit", "need__requester"
        ),
        pk=pk,
    )
    need = item.need
    cycle = need.campaign.foundation.cycle
    ensure_need_contributor(request.user, need.campaign, need.unit)
    if need.requester_id != request.user.pk:
        raise PermissionDenied
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Alinhamento da necessidade removido.")
    return redirect(_planning_cycle_tab_url(cycle.pk, "needs"))


@login_required
def planning_need_edit(request: HttpRequest, campaign_pk, pk=None) -> HttpResponse:
    campaign = get_object_or_404(
        PlanningNeedCampaign.objects.select_related("foundation__cycle"), pk=campaign_pk
    )
    need = get_object_or_404(PlanningNeed, pk=pk, campaign=campaign) if pk else None
    if need:
        ensure_need_contributor(request.user, campaign, need.unit)
        if need.requester_id != request.user.pk or need.state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise PermissionDenied("A necessidade não está editável por você.")
    allowed_units = need_contributor_units(request.user, campaign)
    if not request.user.is_superuser and not allowed_units.exists():
        raise PermissionDenied("Você não pode contribuir nesta campanha.")
    form = PlanningNeedForm(request.POST or None, instance=need)
    form.fields["unit"].queryset = allowed_units
    form.fields["services"].queryset = Service.objects.filter(unit__in=allowed_units)
    form.fields["processes"].queryset = ITProcess.objects.filter(unit__in=allowed_units)
    form.fields["contracts"].queryset = Contract.objects.filter(unit__in=allowed_units)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.campaign = campaign
        if need is None:
            item.requester = request.user
        try:
            ensure_need_campaign_collecting(campaign)
            ensure_need_contributor(request.user, campaign, item.unit)
            item.save()
            form.save_m2m()
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, "Necessidade salva como rascunho.")
            return redirect(
                _planning_cycle_tab_url(campaign.foundation.cycle_id, "needs")
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Necessidade de TIC",
            "cancel_url": _planning_cycle_tab_url(
                campaign.foundation.cycle_id, "needs"
            ),
            "navigation_cycle": campaign.foundation.cycle,
        },
    )


@login_required
@require_POST
def planning_need_action(request: HttpRequest, pk, action: str) -> HttpResponse:
    need = get_object_or_404(
        PlanningNeed.objects.select_related("campaign__foundation__cycle", "unit"), pk=pk
    )
    cycle = need.campaign.foundation.cycle
    try:
        if action == "submit":
            submit_need(need, request.user)
        elif action in {"return", "accept", "merge", "reject"}:
            states = {
                "return": PlanningNeedState.RETURNED,
                "accept": PlanningNeedState.ACCEPTED,
                "merge": PlanningNeedState.MERGED,
                "reject": PlanningNeedState.REJECTED,
            }
            merged = (
                get_object_or_404(PlanningNeed, pk=request.POST.get("merged_into"))
                if action == "merge"
                else None
            )
            triage_need(
                need,
                request.user,
                outcome=states[action],
                reason=request.POST.get("reason", ""),
                merged_into=merged,
            )
        elif action == "score":
            values = {
                item.code: (
                    int(request.POST.get(f"score_{item.code}", -1)),
                    request.POST.get(f"rationale_{item.code}", ""),
                )
                for item in need.campaign.foundation.priority_criteria.all()
            }
            score_need(need, request.user, values)
        elif action == "rank":
            override_need_rank(
                need,
                request.user,
                rank=int(request.POST.get("rank", 0)),
                reason=request.POST.get("reason", ""),
            )
        else:
            raise Http404
        messages.success(request, "Necessidade atualizada.")
    except (ValidationError, ValueError) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    return redirect(f"{reverse('management:planning-cycle-detail', args=[cycle.pk])}?tab=needs")


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_foundation_action(request: HttpRequest, pk, action: str) -> HttpResponse:
    foundation = get_object_or_404(
        PlanningFoundationRevision.objects.select_related("cycle"), pk=pk
    )
    ensure_cycle_manager(request.user, foundation.cycle)
    try:
        if action in {"submit-work", "submit-inventory"}:
            form = PlanningRecorderForm(
                request.POST,
                queryset=get_user_model().objects.filter(is_active=True).exclude(pk=request.user.pk),
            )
            if not form.is_valid():
                raise ValidationError(_form_error_message(form))
            service = submit_work_plan if action == "submit-work" else submit_inventory
            service(foundation, request.user, form.cleaned_data["recorder"])
        elif action == "open-campaign":
            open_need_campaign(foundation.need_campaign, request.user)
        elif action == "close-campaign":
            close_need_campaign(foundation.need_campaign, request.user)
        elif action == "consolidate-campaign":
            consolidate_need_campaign(foundation.need_campaign, request.user)
        else:
            raise Http404
        messages.success(request, "Etapa do planejamento atualizada.")
    except (ValidationError, PlanningNeedCampaign.DoesNotExist) as exc:
        message = _error_message(exc) if isinstance(exc, ValidationError) else "Cadastre a campanha."
        messages.error(request, message)
    destination_tab = {
        "submit-work": "preparation",
        "submit-inventory": "approvals",
        "open-campaign": "needs",
        "close-campaign": "needs",
        "consolidate-campaign": "needs",
    }[action]
    return redirect(_planning_cycle_tab_url(foundation.cycle_id, destination_tab))


@login_required
def planning_foundation_decide(request: HttpRequest, pk, gate: str) -> HttpResponse:
    foundation = get_object_or_404(
        PlanningFoundationRevision.objects.select_related("cycle"), pk=pk
    )
    if not _planning_has_scope(request.user, foundation.cycle, CapabilityCode.PLANNING_APPROVE):
        raise PermissionDenied
    if gate not in {"work", "inventory"}:
        raise Http404
    parent_url = _planning_cycle_tab_url(
        foundation.cycle_id,
        "preparation" if gate == "work" else "approvals",
    )
    form = PlanningDecisionForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        service = decide_work_plan if gate == "work" else decide_inventory
        values = form.cleaned_data
        try:
            service(
                foundation,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Deliberação registrada e bloqueada para edição.")
            return redirect(parent_url)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Registrar deliberação",
            "cancel_url": parent_url,
            "navigation_cycle": foundation.cycle,
            "multipart": True,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_plan_revision_edit(request: HttpRequest, plan_pk, pk=None) -> HttpResponse:
    plan = get_object_or_404(ICTPlan.objects.select_related("cycle__current_foundation"), pk=plan_pk)
    ensure_cycle_manager(request.user, plan.cycle)
    revision = get_object_or_404(ICTPlanRevision, pk=pk, plan=plan) if pk else None
    if revision and revision.state not in {
        ICTPlanRevisionState.DRAFT,
        ICTPlanRevisionState.RETURNED,
    }:
        raise PermissionDenied("A revisão não está editável.")
    form = ICTPlanRevisionForm(request.POST or None, instance=revision)
    form.fields["strategic_plan_revision"].queryset = ICTPlanRevision.objects.filter(
        plan__cycle=plan.cycle,
        plan__kind="PETI",
        state=ICTPlanRevisionState.APPROVED,
    )
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        if revision is None:
            item.plan = plan
            item.foundation = plan.cycle.current_foundation
            item.predecessor = plan.current_revision
            item.revision = (plan.revisions.aggregate(value=Max("revision"))["value"] or 0) + 1
            item.created_by = request.user
        try:
            item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Revisão do plano salva.")
            return redirect(_planning_cycle_tab_url(plan.cycle_id, "strategy"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Revisão de {plan.code}",
            "cancel_url": _planning_cycle_tab_url(plan.cycle_id, "strategy"),
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_plan_submit(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk)
    form = PlanningRecorderForm(
        request.POST,
        queryset=get_user_model().objects.filter(is_active=True).exclude(pk=request.user.pk),
    )
    try:
        if not form.is_valid():
            raise ValidationError(_form_error_message(form))
        submit_plan_revision(revision, request.user, form.cleaned_data["recorder"])
        messages.success(request, "Minuta enviada para deliberação.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_planning_cycle_tab_url(revision.plan.cycle_id, "approvals"))


@login_required
def planning_plan_decide(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk)
    if not _planning_has_scope(request.user, revision.plan.cycle, CapabilityCode.PLANNING_APPROVE):
        raise PermissionDenied
    form = PlanningDecisionForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            decide_plan_revision(
                revision,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Deliberação da minuta registrada.")
            return redirect(
                _planning_cycle_tab_url(revision.plan.cycle_id, "approvals")
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Deliberação de {revision.plan.code}",
            "cancel_url": _planning_cycle_tab_url(
                revision.plan.cycle_id, "approvals"
            ),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
            "multipart": True,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_clone_annual(request: HttpRequest, pk) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=pk)
    try:
        clone_annual_cycle(cycle, request.user)
        messages.success(request, "Revisão anual clonada com a linhagem preservada.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:planning-cycle-detail", pk=cycle.pk)


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_legacy_plan_register(request: HttpRequest, plan_pk) -> HttpResponse:
    plan = get_object_or_404(ICTPlan.objects.select_related("cycle__final_body"), pk=plan_pk)
    ensure_cycle_manager(request.user, plan.cycle)
    form = PlanningLegacyPlanForm(
        request.POST or None,
        request.FILES or None,
        recorder_queryset=plan.cycle.final_body.members.filter(is_active=True).exclude(
            pk=request.user.pk
        ),
        strategic_queryset=ICTPlanRevision.objects.filter(
            plan__cycle=plan.cycle,
            plan__kind="PETI",
            state=ICTPlanRevisionState.APPROVED,
        ),
    )
    if plan.kind != "PDTI":
        form.fields["strategic_plan_revision"].widget = form.fields[
            "strategic_plan_revision"
        ].hidden_widget()
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            register_legacy_plan(
                plan,
                request.user,
                recorder=values["recorder"],
                start_date=values["start_date"],
                end_date=values["end_date"],
                next_review=values["next_review"],
                presentation=values["presentation"],
                introduction=values["introduction"],
                strategic_plan_revision=values.get("strategic_plan_revision"),
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                decision_upload=values.get("decision_evidence"),
                decision_evidence_url=values.get("decision_evidence_url", ""),
                signed_upload=values["signed_pdf"],
                public=values["public"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Plano histórico registrado com conteúdo imutável.")
            return redirect(
                f"{reverse('management:planning-cycle-detail', args=[plan.cycle_id])}?tab=versions"
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": f"Registrar histórico de {plan.code}",
            "cancel_url": (
                f"{reverse('management:planning-cycle-detail', args=[plan.cycle_id])}?tab=versions"
            ),
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
            "multipart": True,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
def planning_artifact_upload(request: HttpRequest, revision_pk) -> HttpResponse:
    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan__cycle"), pk=revision_pk
    )
    form = PlanningSignedArtifactForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            upload_signed_artifact(
                revision,
                request.user,
                kind=form.cleaned_data["kind"],
                upload=form.cleaned_data["file"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Contraparte assinada anexada.")
            return redirect(_planning_cycle_tab_url(revision.plan.cycle_id, "versions"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Anexar plano assinado",
            "cancel_url": _planning_cycle_tab_url(
                revision.plan.cycle_id, "versions"
            ),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
            "multipart": True,
        },
    )


@roles_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_artifact_withdraw(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(
        PlanningArtifact.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    try:
        withdraw_artifact(artifact, request.user, reason=request.POST.get("reason", ""))
        messages.success(request, "Artefato retirado; os bytes e o checksum foram preservados.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(
        _planning_cycle_tab_url(artifact.plan_revision.plan.cycle_id, "versions")
    )


@login_required
def planning_artifact_download(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(
        PlanningArtifact.objects.select_related("plan_revision__plan__cycle"),
        pk=pk,
        state="READY",
    )
    cycle = artifact.plan_revision.plan.cycle
    if not can_view_cycle(request.user, cycle):
        raise PermissionDenied
    if artifact.kind in {
        PlanningArtifactKind.GENERATED_INTERNAL,
        PlanningArtifactKind.SIGNED_INTERNAL,
    } and not can_view_cycle(request.user, cycle, restricted=True):
        raise PermissionDenied("O PDF interno completo contém itens restritos.")
    response = FileResponse(artifact.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(True, artifact.filename)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def planning_monitoring_detail(request: HttpRequest, pk) -> HttpResponse:
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related(
            "plan_revision__plan__cycle"
        ).prefetch_related("decisions"),
        pk=pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(request.user),
    )
    restricted = can_view_cycle(
        request.user,
        period.plan_revision.plan.cycle,
        restricted=True,
    )
    objective_updates = period.objective_updates.select_related(
        "objective_version__objective"
    )
    action_updates = period.action_updates.select_related("action")
    indicator_updates = period.indicator_measurements.select_related(
        "commitment__indicator__unit_of_measure", "measurement"
    )
    budget_updates = period.budget_updates.select_related("budget_item")
    risk_updates = period.risk_updates.select_related("risk")
    if not restricted:
        objective_updates = objective_updates.exclude(
            objective_version__visibility=PlanningVisibility.RESTRICTED
        )
        action_updates = action_updates.exclude(
            action__visibility=PlanningVisibility.RESTRICTED
        )
        indicator_updates = indicator_updates.exclude(
            commitment__visibility=PlanningVisibility.RESTRICTED
        )
        budget_updates = budget_updates.exclude(
            budget_item__visibility=PlanningVisibility.RESTRICTED
        )
        risk_updates = risk_updates.exclude(
            risk__visibility=PlanningVisibility.RESTRICTED
        )
    return render(
        request,
        "management/planning_monitoring_detail.html",
        {
            "period": period,
            "navigation_period_label": f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}",
            "objective_updates": objective_updates,
            "action_updates": action_updates,
            "indicator_updates": indicator_updates,
            "budget_updates": budget_updates,
            "risk_updates": risk_updates,
            "can_update": can_update_monitoring_item(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=request.user.pk,
            ),
            "can_monitor": _planning_has_scope(
                request.user, period.plan_revision.plan.cycle, CapabilityCode.PLANNING_MONITOR
            ),
            "can_approve": _planning_has_scope(
                request.user, period.plan_revision.plan.cycle, CapabilityCode.PLANNING_APPROVE
            ),
        },
    )


_MONITORING_FORMS = {
    "objective": (
        PlanningObjectiveUpdate,
        PlanningObjectiveUpdateForm,
        "objective_version",
    ),
    "action": (PlanningActionUpdate, PlanningActionUpdateForm, "action"),
    "indicator": (
        PlanningIndicatorMeasurement,
        PlanningIndicatorMeasurementForm,
        "commitment",
    ),
    "budget": (PlanningBudgetExecution, PlanningBudgetExecutionForm, "budget_item"),
    "risk": (PlanningRiskUpdate, PlanningRiskUpdateForm, "risk"),
}


@roles_required(
    CapabilityCode.PLANNING_MONITOR,
    CapabilityCode.PLANNING_CONTRIBUTE,
)
def planning_monitoring_update(request: HttpRequest, period_pk, kind: str, pk=None) -> HttpResponse:
    if kind not in _MONITORING_FORMS:
        raise Http404
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"),
        pk=period_pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(request.user),
    )
    model, form_class, target_field = _MONITORING_FORMS[kind]
    item = get_object_or_404(model, pk=pk, period=period) if pk else None
    revision = period.plan_revision
    if item is not None:
        target = getattr(item, target_field)
        if (
            target.visibility == PlanningVisibility.RESTRICTED
            and not can_view_cycle(request.user, revision.plan.cycle, restricted=True)
        ):
            raise PermissionDenied("O item de acompanhamento é restrito.")
        owner_id = getattr(target, "owner_id", None)
        if target_field == "budget_item" and target.action_id:
            owner_id = target.action.owner_id
        if target_field == "commitment":
            owner_id = target.indicator.owner_id
        ensure_monitor_contributor(
            request.user,
            revision.plan.cycle,
            owner_id=owner_id,
        )
    if kind == "indicator":
        commitments = applicable_indicator_commitments(revision).select_related(
            "indicator", "indicator__unit_of_measure"
        )
        if not can_view_cycle(request.user, revision.plan.cycle, restricted=True):
            commitments = commitments.exclude(visibility=PlanningVisibility.RESTRICTED)
        initial = None
        if item is not None:
            initial = {
                "commitment": item.commitment,
                "narrative": item.narrative,
            }
            if item.measurement.state == MeasurementState.APPROVED:
                initial["existing_measurement"] = item.measurement
            else:
                initial.update(
                    {
                        "actual_value": item.measurement.actual_value,
                        "deduction_amount": item.measurement.deduction_amount,
                        "source_reference": item.measurement.source_reference,
                        "evidence_url": item.measurement.evidence_url,
                        "notes": item.measurement.notes,
                    }
                )
        form = form_class(request.POST or None, initial=initial)
        form.fields["commitment"].queryset = commitments
        if item is not None:
            form.fields["commitment"].disabled = True
        existing_measurements = visible_indicator_measurements(
            IndicatorMeasurement.objects.filter(
                indicator_id__in=commitments.values("indicator_id"),
                period_start=period.period_start,
                period_end=period.period_end,
                state=MeasurementState.APPROVED,
            ),
            request.user,
        )
        if item is not None and item.measurement.state == MeasurementState.APPROVED:
            existing_measurements = IndicatorMeasurement.objects.filter(
                Q(pk__in=existing_measurements.values("pk"))
                | Q(pk=item.measurement_id)
            )
        form.fields["existing_measurement"].queryset = existing_measurements.select_related(
            "indicator", "indicator__unit_of_measure"
        )
        if request.method == "POST" and form.is_valid():
            values = form.cleaned_data
            try:
                set_planning_indicator_measurement(
                    period,
                    request.user,
                    commitment=values["commitment"],
                    existing_link=item,
                    existing_measurement=values.get("existing_measurement"),
                    actual_value=values.get("actual_value"),
                    deduction_amount=values.get("deduction_amount") or 0,
                    source_reference=values.get("source_reference", ""),
                    evidence_url=values.get("evidence_url", ""),
                    notes=values.get("notes", ""),
                    narrative=values.get("narrative", ""),
                )
            except (ValidationError, PermissionDenied) as exc:
                form.add_error(
                    None,
                    _error_message(exc) if isinstance(exc, ValidationError) else str(exc),
                )
            else:
                messages.success(request, "Medição do acompanhamento registrada.")
                return redirect("management:planning-monitoring-detail", pk=period.pk)
        return render(
            request,
            "management/form.html",
            {
                "form": form,
                "title": "Medição de indicador",
                "cancel_url": reverse(
                    "management:planning-monitoring-detail", args=[period.pk]
                ),
                "navigation_cycle": revision.plan.cycle,
                "navigation_period": period,
                "navigation_period_label": (
                    f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}"
                ),
            },
        )
    form = form_class(request.POST or None, instance=item)
    form.instance.period = period
    target_querysets = {
        "objective_version": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=revision
        ),
        "action": PlanningAction.objects.filter(plan_revision=revision),
        "budget_item": PlanningBudgetItem.objects.filter(plan_revision=revision),
        "risk": PlanningRisk.objects.filter(plan_revision=revision),
    }
    if not can_view_cycle(request.user, revision.plan.cycle, restricted=True):
        target_querysets = {
            key: queryset.exclude(visibility=PlanningVisibility.RESTRICTED)
            for key, queryset in target_querysets.items()
        }
    form.fields[target_field].queryset = target_querysets[target_field]
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.period = period
        saved.updated_by = request.user
        target = form.cleaned_data[target_field]
        owner_id = getattr(target, "owner_id", None)
        if target_field == "budget_item" and target.action_id:
            owner_id = target.action.owner_id
        try:
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=owner_id,
            )
            saved.save()
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, "Atualização provisória registrada.")
            return redirect("management:planning-monitoring-detail", pk=period.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Atualização de acompanhamento",
            "cancel_url": reverse("management:planning-monitoring-detail", args=[period.pk]),
            "navigation_cycle": period.plan_revision.plan.cycle,
            "navigation_period": period,
            "navigation_period_label": f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}",
        },
    )


@roles_required(CapabilityCode.PLANNING_MONITOR)
@require_POST
def planning_monitoring_submit(request: HttpRequest, pk) -> HttpResponse:
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    form = PlanningRecorderForm(
        request.POST,
        queryset=get_user_model().objects.filter(is_active=True).exclude(pk=request.user.pk),
    )
    try:
        if not form.is_valid():
            raise ValidationError(_form_error_message(form))
        submit_monitoring_period(period, request.user, form.cleaned_data["recorder"])
        messages.success(request, "Relatório consolidado enviado ao comitê.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:planning-monitoring-detail", pk=period.pk)


@login_required
def planning_monitoring_decide(request: HttpRequest, pk) -> HttpResponse:
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    if not _planning_has_scope(
        request.user, period.plan_revision.plan.cycle, CapabilityCode.PLANNING_APPROVE
    ):
        raise PermissionDenied
    form = PlanningDecisionForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            decide_monitoring_period(
                period,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Deliberação do acompanhamento registrada.")
            return redirect("management:planning-monitoring-detail", pk=period.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Deliberação do acompanhamento",
            "cancel_url": reverse("management:planning-monitoring-detail", args=[period.pk]),
            "navigation_cycle": period.plan_revision.plan.cycle,
            "navigation_period": period,
            "navigation_period_label": f"{period.period_start:%m/%Y}–{period.period_end:%m/%Y}",
            "multipart": True,
        },
    )
