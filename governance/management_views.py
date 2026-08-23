from __future__ import annotations

from datetime import timedelta
from functools import wraps

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import CharField, F, Prefetch, Q, Value
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from compliance.models import CatalogImportStatus, SCFCatalogImport
from compliance.permissions import can_import_catalog
from core.models import (
    AssignmentSource,
    AuditEvent,
    BackgroundJob,
    JobStatus,
    Notification,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.permissions import globally_scoped, has_role, permitted_unit_ids, scope_queryset
from governance.forms import (
    ChangeAssessmentForm,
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
    RoleAssignmentForm,
    ServiceForm,
    SupplierEvaluationForm,
    SupplierForm,
    TopologyEdgeForm,
    TopologyNodeScopeForm,
)
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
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
    ImportStatus,
    IndicatorMeasurement,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    NodeKind,
    NormativeInstrument,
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
    TopologyNode,
)
from governance.services.contracts import scoped_suppliers
from governance.services.dashboard import build_management_dashboard, build_personal_tasks, rasci_gap_count
from governance.services.imports import create_import_upload
from governance.services.normatives import (
    approve_revision,
    inspect_normative_pdf,
    revoke_revision,
    submit_revision,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    decide_change,
)
from governance.services.publication import (
    approve,
    prepare_draft,
    publication_unit_id,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.topology import (
    dependency_matrix,
    graph_payload,
    impacted_business_services,
    impacted_it_processes,
    process_services,
    scoped_topology_nodes,
)
from integrations.models import ExternalMapping, GLPIConnection, SyncState


def _error_message(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return "; ".join(message for messages_list in exc.message_dict.values() for message in messages_list)
    return "; ".join(exc.messages)


def roles_required(*roles: str):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not has_role(request.user, Role.ADMIN, *roles):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def global_roles_required(*roles: str):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not has_role(request.user, Role.ADMIN, *roles, unit_id=""):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def _page(request: HttpRequest, queryset, per_page: int = 30):
    return Paginator(queryset, per_page).get_page(request.GET.get("page"))


def _limit_form_units(form, user, *roles: str) -> None:
    write_roles = (Role.ADMIN, *roles)
    if "unit" not in form.fields or globally_scoped(user, write_roles):
        return
    form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
        id__in=permitted_unit_ids(user, write_roles)
    )


def _check_unit(user, unit_id, *roles: str) -> None:
    if not has_role(user, Role.ADMIN, *roles, unit_id=str(unit_id)):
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
    )
    context["page"] = _page(request, context.pop("tasks"))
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


@global_roles_required(Role.ADMIN, Role.AUDITOR)
def job_list(request: HttpRequest) -> HttpResponse:
    queryset = BackgroundJob.objects.filter(status__in=[JobStatus.DEAD, JobStatus.RETRY])
    return render(request, "management/job_list.html", {"page": _page(request, queryset)})


@global_roles_required(Role.ADMIN)
@require_POST
def job_retry(request: HttpRequest, pk) -> HttpResponse:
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
            metadata={"job_type": job.job_type},
        )
    messages.success(request, "Trabalho devolvido à fila.")
    return redirect("management:job-list")


@login_required
def service_list(request: HttpRequest) -> HttpResponse:
    queryset = scope_queryset(Service.objects.select_related("unit", "owner"), request.user)
    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(Q(name__icontains=query) | Q(description__icontains=query))
    return render(request, "management/service_list.html", {"page": _page(request, queryset), "query": query})


@roles_required(Role.SERVICE_ARCHITECT)
def service_create(request: HttpRequest) -> HttpResponse:
    form = ServiceForm(request.POST or None)
    _limit_form_units(form, request.user, Role.SERVICE_ARCHITECT)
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


@roles_required(Role.SERVICE_ARCHITECT)
def service_edit(request: HttpRequest, pk) -> HttpResponse:
    service = get_object_or_404(Service, pk=pk)
    _check_unit(request.user, service.unit_id, Role.SERVICE_ARCHITECT)
    form = ServiceForm(request.POST or None, instance=service)
    _limit_form_units(form, request.user, Role.SERVICE_ARCHITECT)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Serviço atualizado.")
        return redirect("management:service-detail", pk=service.pk)
    return render(request, "management/form.html", {"form": form, "title": f"Editar {service.name}"})


def _process_form(request: HttpRequest, instance: ITProcess | None = None) -> ITProcessForm:
    role_scope = (Role.ADMIN, Role.SERVICE_ARCHITECT)
    writable_services = scope_queryset(Service.objects.all(), request.user, roles=role_scope)
    writable_processes = scope_queryset(ITProcess.objects.all(), request.user, roles=role_scope)
    form = ITProcessForm(
        request.POST or None,
        instance=instance,
        services_queryset=writable_services,
        processes_queryset=writable_processes,
    )
    _limit_form_units(form, request.user, Role.SERVICE_ARCHITECT)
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


@roles_required(Role.SERVICE_ARCHITECT)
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


@roles_required(Role.SERVICE_ARCHITECT)
def process_edit(request: HttpRequest, pk) -> HttpResponse:
    process = get_object_or_404(ITProcess, pk=pk)
    _check_unit(request.user, process.unit_id, Role.SERVICE_ARCHITECT)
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


@global_roles_required(Role.EDITOR, Role.PUBLISHER, Role.AUDITOR)
def page_list(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "management/page_list.html",
        {"pages": InstitutionalPage.objects.all()},
    )


@login_required
def page_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if not has_role(request.user, Role.ADMIN, Role.EDITOR, unit_id=""):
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


@global_roles_required(Role.CONTRACT_MANAGER)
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


@global_roles_required(Role.CONTRACT_MANAGER)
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
        BackgroundJob.enqueue(
            "export.generate",
            {"export_id": str(export.pk)},
            unique_key=f"export:{export.pk}",
            priority=60,
        )
    messages.success(request, "Exportação colocada na fila.")
    return redirect("management:export-detail", pk=export.pk)


@login_required
def export_detail(request: HttpRequest, pk) -> HttpResponse:
    export = get_object_or_404(ExportRequest, pk=pk)
    if export.requested_by_id != request.user.pk and not has_role(
        request.user, Role.ADMIN, Role.AUDITOR, unit_id=""
    ):
        raise PermissionDenied
    return render(request, "management/export_detail.html", {"export": export})


@login_required
def export_download(request: HttpRequest, pk) -> HttpResponse:
    export = get_object_or_404(ExportRequest, pk=pk)
    if export.requested_by_id != request.user.pk and not has_role(
        request.user, Role.ADMIN, Role.AUDITOR, unit_id=""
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


@roles_required(Role.CONTRACT_MANAGER)
def contract_create(request: HttpRequest) -> HttpResponse:
    form = ContractForm(request.POST or None)
    _limit_form_units(form, request.user, Role.CONTRACT_MANAGER)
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
                "performance_reviews__approved_by",
                "performance_reviews__measurements",
            ),
            request.user,
        ),
        pk=pk,
    )
    return render(
        request,
        "management/contract_detail.html",
        {"contract": contract, "quality_issues": contract.quality_issues()},
    )


@roles_required(Role.CONTRACT_MANAGER)
def contract_edit(request: HttpRequest, pk) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, Role.CONTRACT_MANAGER)
    form = ContractForm(request.POST or None, instance=contract)
    _limit_form_units(form, request.user, Role.CONTRACT_MANAGER)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Contrato atualizado.")
        return redirect("management:contract-detail", pk=contract.pk)
    return render(
        request, "management/form.html", {"form": form, "title": f"Editar {contract.display_number}"}
    )


def _contract_child(request, pk, form_class, success_message: str):
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
    form = form_class(request.POST or None)
    if request.method == "POST" and form.is_valid():
        child = form.save(commit=False)
        child.contract = contract
        child.full_clean()
        child.save()
        messages.success(request, success_message)
        return redirect("management:contract-detail", pk=contract.pk)
    return render(request, "management/form.html", {"form": form, "title": success_message})


@roles_required(Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
def instrument_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractInstrumentForm, "Instrumento adicionado")


@roles_required(Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
def assignment_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractAssignmentForm, "Responsável adicionado")


@roles_required(Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
def financial_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, FinancialEntryForm, "Lançamento adicionado")


@roles_required(Role.CONTRACT_MANAGER, Role.CONTRACT_INSPECTOR)
def obligation_create(request: HttpRequest, pk) -> HttpResponse:
    return _contract_child(request, pk, ContractObligationForm, "Obrigação adicionada")


CONTRACT_REVIEW_ROLES = (
    Role.GOVERNANCE_MANAGER,
    Role.CONTRACT_MANAGER,
    Role.CONTRACT_INSPECTOR,
)


@roles_required(*CONTRACT_REVIEW_ROLES)
def contract_review_edit(request: HttpRequest, pk, review_pk=None) -> HttpResponse:
    contract = get_object_or_404(Contract, pk=pk)
    _check_unit(request.user, contract.unit_id, *CONTRACT_REVIEW_ROLES)
    review = (
        get_object_or_404(ContractPerformanceReview, pk=review_pk, contract=contract) if review_pk else None
    )
    if review and review.state == MeasurementState.APPROVED:
        raise PermissionDenied("Fiscalizações aprovadas são imutáveis.")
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


GOVERNANCE_WRITE_ROLES = (Role.GOVERNANCE_MANAGER,)
INDICATOR_WRITE_ROLES = (
    Role.GOVERNANCE_MANAGER,
    Role.SERVICE_ARCHITECT,
    Role.CONTRACT_MANAGER,
    Role.CONTRACT_INSPECTOR,
)
CHANGE_WRITE_ROLES = (Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT)
CONTINUITY_WRITE_ROLES = (Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT)
SUPPLIER_EVALUATION_ROLES = (Role.GOVERNANCE_MANAGER, Role.CONTRACT_MANAGER)


def _scoped(queryset, request: HttpRequest, unit_field: str = "unit_id"):
    return scope_queryset(queryset, request.user, unit_field)


def _scoped_governance_records(queryset, user, *, roles=None):
    selected_roles = roles or [
        Role.ADMIN,
        Role.GOVERNANCE_MANAGER,
        Role.COMPLIANCE_MANAGER,
        Role.AUDITOR,
        Role.VIEWER,
        Role.EDITOR,
        Role.PUBLISHER,
    ]
    if globally_scoped(user, selected_roles):
        return queryset
    unit_ids = permitted_unit_ids(user, selected_roles)
    return queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))


def _scoped_normative_records(queryset, user):
    scoped = _scoped_governance_records(queryset, user)
    return queryset.filter(Q(pk__in=scoped.values("pk")) | Q(owner=user)).distinct()


def _limit_linked_choices(form, request: HttpRequest, *roles: str) -> None:
    role_scope = (Role.ADMIN, *roles)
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


@roles_required(Role.GOVERNANCE_MANAGER)
def governance_body_edit(request: HttpRequest, pk=None) -> HttpResponse:
    body = get_object_or_404(GovernanceBody, pk=pk) if pk else None
    if body and not has_role(
        request.user,
        Role.ADMIN,
        Role.GOVERNANCE_MANAGER,
        unit_id=str(body.unit_id or ""),
    ):
        raise PermissionDenied
    form = GovernanceBodyForm(request.POST or None, instance=body)
    _limit_form_units(form, request.user, Role.GOVERNANCE_MANAGER)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_role(
            request.user,
            Role.ADMIN,
            Role.GOVERNANCE_MANAGER,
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
    return render(
        request,
        "management/normative_list.html",
        {
            "page": _page(request, queryset),
            "query": query,
            "kind": kind,
            "status_filter": status_filter,
            "kinds": NormativeInstrument._meta.get_field("kind").choices,
            "states": NormativeRevisionState.choices,
        },
    )


def _normative_for_user(request, pk, *, manage=False):
    queryset = NormativeInstrument.objects.select_related("unit", "owner", "current_revision")
    if manage:
        item = get_object_or_404(queryset, pk=pk)
        if not has_role(
            request.user,
            Role.ADMIN,
            Role.GOVERNANCE_MANAGER,
            unit_id=str(item.unit_id or ""),
        ):
            raise PermissionDenied
        return item
    return get_object_or_404(_scoped_normative_records(queryset, request.user), pk=pk)


@roles_required(Role.GOVERNANCE_MANAGER)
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
    _limit_form_units(form, request.user, Role.GOVERNANCE_MANAGER)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_role(
            request.user,
            Role.ADMIN,
            Role.GOVERNANCE_MANAGER,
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
    revisions = item.revisions.select_related(
        "catalog_release", "approval_body", "created_by", "submitted_by", "approved_by"
    ).prefetch_related("controls")
    return render(
        request,
        "management/normative_detail.html",
        {
            "item": item,
            "revisions": revisions,
            "can_manage": has_role(
                request.user,
                Role.ADMIN,
                Role.GOVERNANCE_MANAGER,
                unit_id=str(item.unit_id or ""),
            ),
            "can_publish": has_role(
                request.user,
                Role.ADMIN,
                Role.EDITOR,
                unit_id=str(item.unit_id or ""),
            ),
        },
    )


@roles_required(Role.GOVERNANCE_MANAGER)
def normative_revision_edit(request: HttpRequest, instrument_pk, pk=None) -> HttpResponse:
    instrument = _normative_for_user(request, instrument_pk, manage=True)
    creating = pk is None
    revision = None if creating else get_object_or_404(instrument.revisions, pk=pk)
    if revision and revision.state != NormativeRevisionState.DRAFT:
        raise PermissionDenied("Somente revisões em rascunho podem ser alteradas.")
    if revision is None and instrument.revisions.filter(state=NormativeRevisionState.DRAFT).exists():
        messages.error(request, "O normativo já possui uma revisão em rascunho.")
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
                    instrument = NormativeInstrument.objects.select_for_update().get(
                        pk=instrument.pk
                    )
                    if instrument.revisions.filter(
                        state=NormativeRevisionState.DRAFT
                    ).exists():
                        messages.error(request, "O normativo já possui uma revisão em rascunho.")
                        return redirect("management:normative-detail", pk=instrument.pk)
                else:
                    locked_state = (
                        NormativeRevision.objects.select_for_update()
                        .values_list("state", flat=True)
                        .get(pk=revision.pk)
                    )
                    if locked_state != NormativeRevisionState.DRAFT:
                        raise PermissionDenied("Somente revisões em rascunho podem ser alteradas.")
                saved = form.save(commit=False)
                if creating:
                    saved.instrument = instrument
                    saved.revision = (
                        instrument.revisions.order_by("-revision")
                        .values_list("revision", flat=True)
                        .first()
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
        submit_revision(revision, request.user)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, "Revisão enviada para aprovação independente.")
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


@login_required
@require_POST
def normative_revision_revoke(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(NormativeRevision.objects.select_related("instrument"), pk=pk)
    try:
        revoke_revision(revision, request.user)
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
            ).prefetch_related("measurements__measured_by", "measurements__approved_by"),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/indicator_detail.html", {"indicator": indicator})


@roles_required(*INDICATOR_WRITE_ROLES)
def measurement_create(request: HttpRequest, pk) -> HttpResponse:
    indicator = get_object_or_404(PerformanceIndicator, pk=pk, active=True)
    _check_unit(request.user, indicator.unit_id, *INDICATOR_WRITE_ROLES)
    form = IndicatorMeasurementForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        measurement = form.save(commit=False)
        measurement.indicator = indicator
        measurement.measured_by = request.user
        measurement.full_clean()
        measurement.save()
        messages.success(request, "Medição registrada como rascunho.")
        return redirect("management:indicator-detail", pk=indicator.pk)
    return render(request, "management/form.html", {"form": form, "title": "Nova medição"})


@roles_required(*INDICATOR_WRITE_ROLES)
@require_POST
def measurement_approve(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_unit(request.user, measurement.indicator.unit_id, *INDICATOR_WRITE_ROLES)
    try:
        approve_measurement(measurement, request.user)
        messages.success(request, "Medição aprovada e bloqueada para edição.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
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
        if change.status != ChangeStatus.DRAFT:
            raise PermissionDenied(
                "A avaliação já foi capturada; crie uma nova mudança para alterar o escopo."
            )
    form = ChangeAssessmentForm(request.POST or None, instance=change)
    _limit_form_units(form, request.user, *CHANGE_WRITE_ROLES)
    form.fields["target_nodes"].queryset = scoped_topology_nodes(
        request.user, roles=(Role.ADMIN, *CHANGE_WRITE_ROLES)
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
                "unit", "owner", "requester", "change_type", "assessed_by", "decision_by"
            ).prefetch_related("target_nodes"),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/change_detail.html", {"change": change})


@roles_required(*CHANGE_WRITE_ROLES)
@require_POST
def change_assess(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, *CHANGE_WRITE_ROLES)
    try:
        assess_change(change, request.user)
        messages.success(request, "Impacto capturado em snapshot e risco calculado.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)


@roles_required(Role.GOVERNANCE_MANAGER)
@require_POST
def change_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    if decision not in {"approve", "reject"}:
        raise Http404
    change = get_object_or_404(ChangeAssessment, pk=pk)
    _check_unit(request.user, change.unit_id, Role.GOVERNANCE_MANAGER)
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
                "unit", "service", "process", "owner", "strategy", "approved_by"
            ).prefetch_related("exercises__exercise_type", "exercises__led_by"),
            request,
        ),
        pk=pk,
    )
    return render(request, "management/continuity_detail.html", {"plan": plan})


@roles_required(*CONTINUITY_WRITE_ROLES)
def continuity_exercise_create(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, *CONTINUITY_WRITE_ROLES)
    form = ContinuityExerciseForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        exercise = form.save(commit=False)
        exercise.plan = plan
        exercise.full_clean()
        exercise.save()
        messages.success(request, "Exercício de continuidade registrado.")
        return redirect("management:continuity-detail", pk=plan.pk)
    return render(request, "management/form.html", {"form": form, "title": "Exercício de continuidade"})


@roles_required(Role.GOVERNANCE_MANAGER)
@require_POST
def continuity_approve(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_unit(request.user, plan.unit_id, Role.GOVERNANCE_MANAGER)
    try:
        approve_continuity_plan(plan, request.user)
        messages.success(request, "Plano aprovado.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:continuity-detail", pk=pk)


@login_required
def supplier_evaluation_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        SupplierEvaluation.objects.select_related("unit", "supplier", "evaluator", "approved_by"),
        request,
    )
    return render(request, "management/supplier_evaluation_list.html", {"page": _page(request, queryset)})


@roles_required(*SUPPLIER_EVALUATION_ROLES)
def supplier_evaluation_edit(request: HttpRequest, pk=None) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk) if pk else None
    if evaluation:
        _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_ROLES)
        if evaluation.state == EvaluationState.APPROVED:
            raise PermissionDenied("Avaliações aprovadas são imutáveis.")
    form = SupplierEvaluationForm(request.POST or None, instance=evaluation)
    _limit_form_units(form, request.user, *SUPPLIER_EVALUATION_ROLES)
    form.fields["supplier"].queryset = scoped_suppliers(request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Avaliação de fornecedor salva como rascunho.")
        return redirect("management:supplier-evaluation-list")
    return render(request, "management/form.html", {"form": form, "title": "Avaliação de fornecedor"})


@roles_required(*SUPPLIER_EVALUATION_ROLES)
@require_POST
def supplier_evaluation_approve(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(SupplierEvaluation, pk=pk)
    _check_unit(request.user, evaluation.unit_id, *SUPPLIER_EVALUATION_ROLES)
    try:
        approve_supplier_evaluation(evaluation, request.user)
        messages.success(request, "Avaliação aprovada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:supplier-evaluation-list")


@global_roles_required(Role.ADMIN)
def reference_data(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "management/reference_data.html",
        {
            "units": OrganizationUnit.objects.select_related("parent"),
            "responsibles": get_user_model().objects.order_by("first_name", "last_name", "username"),
            "assignments": RoleAssignment.objects.select_related("user", "unit"),
            "values": ReferenceValue.objects.all(),
        },
    )


@global_roles_required(Role.ADMIN)
def unit_edit(request: HttpRequest, pk=None) -> HttpResponse:
    unit = get_object_or_404(OrganizationUnit, pk=pk) if pk else None
    form = OrganizationUnitForm(request.POST or None, instance=unit)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Unidade salva.")
        return redirect("management:reference-data")
    return render(request, "management/form.html", {"form": form, "title": "Unidade organizacional"})


@global_roles_required(Role.ADMIN)
def responsible_edit(request: HttpRequest, pk=None) -> HttpResponse:
    responsible = get_object_or_404(get_user_model(), pk=pk) if pk else None
    if responsible and responsible.is_superuser:
        raise PermissionDenied("A conta administrativa de contingência não pode ser alterada aqui.")
    form = ResponsibleForm(request.POST or None, instance=responsible)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Responsável salvo e disponível nos campos de seleção.")
        return redirect("management:reference-data")
    return render(request, "management/form.html", {"form": form, "title": "Responsável"})


@global_roles_required(Role.ADMIN)
def role_assignment_edit(request: HttpRequest, pk=None) -> HttpResponse:
    assignment = get_object_or_404(RoleAssignment, pk=pk) if pk else None
    if assignment and assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied("Papéis sincronizados pelo LDAP devem ser alterados no diretório.")
    form = RoleAssignmentForm(request.POST or None, instance=assignment)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.source = AssignmentSource.LOCAL
        item.full_clean()
        item.save()
        messages.success(request, "Papel atribuído.")
        return redirect("management:reference-data")
    return render(request, "management/form.html", {"form": form, "title": "Atribuição de papel"})


@global_roles_required(Role.ADMIN)
def reference_value_edit(request: HttpRequest, pk=None) -> HttpResponse:
    value = get_object_or_404(ReferenceValue, pk=pk) if pk else None
    form = ReferenceValueForm(request.POST or None, instance=value)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Valor de seleção salvo.")
        return redirect("management:reference-data")
    return render(request, "management/form.html", {"form": form, "title": "Valor de seleção"})


@login_required
def topology(request: HttpRequest) -> HttpResponse:
    nodes = scoped_topology_nodes(request.user, TopologyNode.objects.select_related("unit"))
    root_id = request.GET.get("root")
    root = nodes.filter(pk=root_id).first() if root_id else nodes.first()
    impacted_services = impacted_business_services(root, visible_nodes=nodes) if root else []
    impacted_processes = impacted_it_processes(root, visible_nodes=nodes) if root else []
    return render(
        request,
        "management/topology.html",
        {
            "nodes": nodes[:200],
            "root": root,
            "impacted_services": impacted_services,
            "impacted_processes": impacted_processes,
            "can_scope_node": bool(root and root.kind == NodeKind.CI and root.external_source),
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
    matrix = dependency_matrix(scoped_topology_nodes(request.user))
    return render(request, "management/topology_matrix.html", {"matrix": matrix})


@roles_required(Role.SERVICE_ARCHITECT)
def topology_node_scope(request: HttpRequest, pk) -> HttpResponse:
    node = get_object_or_404(
        scoped_topology_nodes(
            request.user,
            roles=(Role.ADMIN, Role.SERVICE_ARCHITECT),
        )
        .filter(kind=NodeKind.CI)
        .exclude(external_source=""),
        pk=pk,
    )
    form = TopologyNodeScopeForm(request.POST or None, instance=node)
    _limit_form_units(form, request.user, Role.SERVICE_ARCHITECT)
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if unit and not has_role(
            request.user,
            Role.ADMIN,
            Role.SERVICE_ARCHITECT,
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


@roles_required(Role.SERVICE_ARCHITECT)
def edge_create(request: HttpRequest) -> HttpResponse:
    form = TopologyEdgeForm(request.POST or None)
    allowed_nodes = scoped_topology_nodes(
        request.user,
        roles=(Role.ADMIN, Role.SERVICE_ARCHITECT),
    )
    form.fields["source"].queryset = allowed_nodes
    form.fields["target"].queryset = allowed_nodes
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Relação adicionada à topologia.")
        return redirect("management:topology")
    return render(request, "management/form.html", {"form": form, "title": "Nova relação"})


RESOURCE_MODELS = {
    PublicationResource.SERVICE: Service,
    PublicationResource.PROCESS: ITProcess,
    PublicationResource.SUPPLIER: Supplier,
    PublicationResource.CONTRACT: Contract,
    PublicationResource.PAGE: InstitutionalPage,
    PublicationResource.NORMATIVE: NormativeInstrument,
}


@login_required
def publication_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_publications(request.user).select_related("updated_by", "submitted_by")
    return render(request, "management/publication_list.html", {"page": _page(request, queryset)})


@roles_required(Role.EDITOR)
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
    publication = get_object_or_404(scoped_publications(request.user).prefetch_related("snapshots"), pk=pk)
    form = PublicationDraftForm(request.POST or None, instance=publication)
    if request.method == "POST":
        if publication.state != PublicationState.DRAFT or not has_role(
            request.user,
            Role.EDITOR,
            Role.ADMIN,
            unit_id=publication_unit_id(publication),
        ):
            raise PermissionDenied
        if form.is_valid():
            item = form.save(commit=False)
            item.updated_by = request.user
            item.save()
            messages.success(request, "Rascunho atualizado.")
            return redirect("management:publication-detail", pk=publication.pk)
    return render(
        request,
        "management/publication_detail.html",
        {"publication": publication, "form": form},
    )


@roles_required(Role.EDITOR)
@require_POST
def publication_submit(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    try:
        submit_for_review(publication, request.user)
        messages.success(request, "Rascunho enviado para revisão.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@roles_required(Role.PUBLISHER)
@require_POST
def publication_approve(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(Publication, pk=pk)
    try:
        approve(publication, request.user)
        messages.success(request, "Versão aprovada e publicada.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@roles_required(Role.PUBLISHER)
@require_POST
def publication_withdraw(request: HttpRequest, pk) -> HttpResponse:
    withdraw(get_object_or_404(Publication, pk=pk), request.user)
    messages.success(request, "Publicação retirada do portal.")
    return redirect("management:publication-detail", pk=pk)


@global_roles_required(Role.CONTRACT_MANAGER)
def import_upload(request: HttpRequest) -> HttpResponse:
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
            messages.success(request, "Arquivo CSV recebido. A validação foi colocada na fila.")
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
        request.user, Role.ADMIN, Role.CONTRACT_MANAGER, Role.AUDITOR, unit_id=""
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
            "can_import_contracts": has_role(request.user, Role.ADMIN, Role.CONTRACT_MANAGER, unit_id=""),
            "can_import_scf": can_view_scf_imports,
            "page": page,
        },
    )


@global_roles_required(Role.CONTRACT_MANAGER, Role.AUDITOR)
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    batch = get_object_or_404(ImportBatch.objects.prefetch_related("rows"), pk=pk)
    return render(request, "management/import_detail.html", {"batch": batch, "rows": batch.rows.all()})


@global_roles_required(Role.CONTRACT_MANAGER)
@require_POST
def import_confirm(request: HttpRequest, pk) -> HttpResponse:
    batch = get_object_or_404(ImportBatch, pk=pk)
    if batch.status != ImportStatus.VALIDATED or batch.rows.filter(status="INVALID").exists():
        messages.error(request, "O lote não está validado ou contém linhas inválidas.")
    else:
        BackgroundJob.enqueue(
            "contract.import_batch",
            {"batch_id": str(batch.pk)},
            unique_key=f"contract-import:{batch.pk}",
            priority=30,
        )
        messages.success(request, "Importação colocada na fila. A página será atualizada pelo worker.")
    return redirect("management:import-detail", pk=pk)


@global_roles_required(Role.AUDITOR)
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


@global_roles_required(Role.ADMIN)
def integration_list(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "management/integration_list.html",
        {
            "connections": GLPIConnection.objects.all(),
            "conflicts": ExternalMapping.objects.filter(state=SyncState.CONFLICT).select_related(
                "connection"
            ),
        },
    )


@global_roles_required(Role.ADMIN)
def integration_edit(request: HttpRequest, pk=None) -> HttpResponse:
    connection = get_object_or_404(GLPIConnection, pk=pk) if pk else None
    form = GLPIConnectionForm(request.POST or None, instance=connection)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Conexão GLPI salva.")
        return redirect("management:integration-list")
    return render(request, "management/form.html", {"form": form, "title": "Conexão GLPI"})


@global_roles_required(Role.ADMIN)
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
    messages.success(request, f"Sincronização enfileirada ({job.pk}).")
    return redirect("management:integration-list")


@global_roles_required(Role.ADMIN)
@require_POST
def integration_reconcile(request: HttpRequest, pk, choice: str) -> HttpResponse:
    mapping = get_object_or_404(ExternalMapping, pk=pk, state=SyncState.CONFLICT)
    if choice not in {"local", "external"}:
        raise Http404
    job, _ = BackgroundJob.enqueue(
        "glpi.reconcile_mapping",
        {"mapping_id": str(mapping.pk), "choice": choice},
        unique_key=f"glpi-reconcile:{mapping.pk}:{mapping.updated_at.isoformat()}:{choice}",
        priority=15,
    )
    messages.success(request, f"Conciliação colocada na fila ({job.pk}).")
    return redirect("management:integration-list")
