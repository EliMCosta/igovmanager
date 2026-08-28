from __future__ import annotations

from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from compliance.forms import (
    AssessmentForm,
    BaselineCreateForm,
    BaselineDefaultsForm,
    BaselineRequirementForm,
    CampaignForm,
    CatalogUploadForm,
    ControlResponsibilityForm,
    ControlTestForm,
    DirectControlForm,
    EvidenceForm,
    ExceptionForm,
    ExternalAuditDiligenceArtifactForm,
    ExternalAuditDiligenceExtensionForm,
    ExternalAuditDiligenceForm,
    ExternalAuditEngagementForm,
    ExternalAuditReportForm,
    ExternalFindingForm,
    FindingActionCompletionForm,
    FindingActionEvidenceForm,
    FindingActionForm,
    FindingDeadlineExtensionForm,
    FindingForm,
    FindingResponseForm,
    FindingResponseReviewForm,
    FindingResponseSendForm,
    ProgramControlForm,
    ProgramForm,
    ReportRequestForm,
    ReviewForm,
    RiskLinkForm,
    TestExecutionFormSet,
)
from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    CatalogImportStatus,
    ComplianceProgram,
    ComplianceReport,
    ControlException,
    ControlResponsibility,
    EvidenceArtifact,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineExtension,
    FindingResponse,
    FindingResponseStatus,
    FindingStatus,
    ProgramControl,
    ProgramStatus,
    ReportStatus,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.permissions import (
    can_access_compliance,
    can_coordinate_findings,
    can_create_finding_action,
    can_download_evidence,
    can_edit_finding,
    can_handle_diligence,
    can_handle_finding_action,
    can_import_catalog,
    can_manage_external_audit,
    can_manage_program,
    can_prepare_diligence_response,
    can_register_external_report,
    can_review_program,
    can_view_program,
    ensure_program_access,
    scoped_assessments,
    scoped_evidence,
    scoped_external_audit_diligences,
    scoped_external_audit_engagements,
    scoped_findings,
    scoped_programs,
)
from compliance.services.catalog import create_catalog_import
from compliance.services.dashboard import compliance_posture
from compliance.services.diligences import (
    close_diligence,
    close_external_audit_engagement,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import (
    create_action_evidence,
    create_evidence,
    delete_evidence,
)
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding,
    transition_finding_action,
)
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    archive_program,
    baseline_diff,
    baseline_readiness,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.workflow import (
    approve_assessment,
    cancel_campaign,
    decide_exception,
    inherited_result,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, BackgroundJob, CapabilityCode, JobStatus
from core.permissions import has_role


def _error_message(exc: ValidationError) -> str:
    return "; ".join(exc.messages)


def _page(request: HttpRequest, items, per_page: int = 30, *, parameter: str = "page"):
    return Paginator(items, per_page).get_page(request.GET.get(parameter))


def _program_action_options(programs, route_name: str, *, show_baseline: bool = False) -> list[dict]:
    options = []
    for program in programs:
        scope = program.unit.code if program.unit_id else "Institucional"
        details = [scope]
        if show_baseline and program.current_baseline_id:
            details.append(f"baseline r{program.current_baseline.revision}")
        options.append(
            {
                "label": f"{program.code} — {program.name}",
                "description": " · ".join(details),
                "url": reverse(route_name, args=[program.pk]),
            }
        )
    return options


def compliance_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not can_access_compliance(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def _program_for_user(request, pk, *, manage=False, review=False):
    program = get_object_or_404(
        ComplianceProgram.objects.select_related(
            "unit", "parent", "current_baseline", "current_baseline__release"
        ),
        pk=pk,
    )
    ensure_program_access(request.user, program, manage=manage, review=review)
    return program


def _assessment_for_user(request, pk):
    return get_object_or_404(scoped_assessments(request.user), pk=pk)


def _finding_for_user(request, pk):
    return get_object_or_404(
        scoped_findings(request.user)
        .select_related(
            "program",
            "assessment__campaign",
            "assessment__program_control__control",
            "external_report__engagement",
            "owner",
            "completed_by",
            "externally_closed_by",
        )
        .prefetch_related(
            "risks",
            "actions__owner",
            "actions__evidence",
            "responses__prepared_by",
            "deadline_extensions__requested_by",
            "deadline_extensions__decided_by",
        ),
        pk=pk,
    )


def _external_audit_engagement_for_user(request, pk):
    visible_findings = scoped_findings(request.user)
    visible_reports = (
        ExternalAuditReport.objects.filter(
            Q(program__in=scoped_programs(request.user))
            | Q(findings__in=visible_findings)
        )
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct()
    )
    return get_object_or_404(
        scoped_external_audit_engagements(request.user).prefetch_related(
            Prefetch(
                "diligences",
                queryset=scoped_external_audit_diligences(request.user).select_related("owner"),
            ),
            Prefetch("reports", queryset=visible_reports),
        ),
        pk=pk,
    )


def _external_audit_diligence_for_user(request, pk):
    return get_object_or_404(
        scoped_external_audit_diligences(request.user).prefetch_related(
            "artifacts__uploaded_by",
            "responses__prepared_by",
            "responses__reviewed_by",
            "responses__sent_by",
            "deadline_extensions__requested_by",
            "deadline_extensions__decided_by",
        ),
        pk=pk,
    )


@compliance_access
def dashboard(request: HttpRequest) -> HttpResponse:
    programs = scoped_programs(request.user)
    assessments = scoped_assessments(request.user)
    findings = scoped_findings(request.user)
    diligences = scoped_external_audit_diligences(request.user)
    open_diligence_statuses = {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }
    posture = compliance_posture(programs)
    current_controls = ProgramControl.objects.filter(baseline__current_for_programs__in=programs)
    context = {
        "program_count": programs.count(),
        "control_count": posture["control_count"],
        "assessment_count": posture["control_count"],
        "approved_count": posture["evaluated_count"],
        "coverage": posture["coverage"],
        "overdue_count": assessments.exclude(state=AssessmentState.APPROVED)
        .filter(due_date__lt=timezone.localdate())
        .count(),
        "classification_rows": posture["classification_rows"],
        "source_rows": posture["source_rows"],
        "maturity": posture["maturity"],
        "controls_without_tests": current_controls.filter(tests__isnull=True).count(),
        "exceptions": ControlException.objects.filter(
            program_control__baseline__program__in=programs,
            status__in=["REQUESTED", "APPROVED"],
        ).count(),
        "open_findings": findings.exclude(
            status__in={FindingStatus.INTERNALLY_COMPLETED, FindingStatus.CLOSED}
        )
        .count(),
        "late_remediations": findings.filter(remediation_due_date__lt=timezone.localdate())
        .exclude(status__in={FindingStatus.INTERNALLY_COMPLETED, FindingStatus.CLOSED})
        .count(),
        "late_responses": findings.filter(
            external_report__isnull=False,
            response_due_date__lt=timezone.localdate(),
        )
        .exclude(responses__status=FindingResponseStatus.SENT)
        .distinct()
        .count(),
        "open_diligences": diligences.filter(status__in=open_diligence_statuses).count(),
        "late_diligences": diligences.filter(
            status__in=open_diligence_statuses,
            response_due_date__lt=timezone.localdate(),
        ).count(),
        "my_diligences": diligences.filter(
            owner=request.user,
            status__in=open_diligence_statuses,
        ).order_by("response_due_date", "reference")[:8],
        "my_assessments": assessments.filter(executor=request.user)
        .exclude(state=AssessmentState.APPROVED)
        .order_by("-program_control__control__weight", "due_date")[:8],
        "my_actions": FindingAction.objects.filter(finding__in=findings, owner=request.user)
        .exclude(status=FindingActionStatus.COMPLETED)
        .select_related("finding__program")
        .order_by("due_date", "title")[:8],
        "programs": programs[:8],
    }
    return render(request, "compliance/dashboard.html", context)


@compliance_access
def catalog_list(request: HttpRequest) -> HttpResponse:
    releases = SCFCatalogRelease.objects.all()
    page = _page(request, releases)
    return render(
        request,
        "compliance/catalog_list.html",
        {"releases": page, "page": page, "can_import": can_import_catalog(request.user)},
    )


@compliance_access
def catalog_detail(request: HttpRequest, pk) -> HttpResponse:
    release = get_object_or_404(SCFCatalogRelease, pk=pk)
    controls = release.controls.select_related("domain", "parent")
    query = request.GET.get("q", "").strip()
    domain = request.GET.get("domain", "")
    if query:
        controls = controls.filter(Q(code__icontains=query) | Q(title__icontains=query))
    if domain:
        controls = controls.filter(domain_id=domain)
    page = Paginator(controls, 50).get_page(request.GET.get("page"))
    return render(
        request,
        "compliance/catalog_detail.html",
        {
            "release": release,
            "page": page,
            "query": query,
            "domain": domain,
            "domains": release.domains.all(),
            "sources": release.reference_sources.filter(mapping_count__gt=0).order_by("name")[:100],
        },
    )


@compliance_access
def control_detail(request: HttpRequest, pk) -> HttpResponse:
    control = get_object_or_404(
        SCFControl.objects.select_related("release", "domain", "parent").prefetch_related(
            "children",
            "reference_mappings__reference__source",
            "evidence_requests",
            "risk_references",
            "threat_references",
        ),
        pk=pk,
    )
    return render(request, "compliance/control_detail.html", {"control": control})


@login_required
def import_upload(request: HttpRequest) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    form = CatalogUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            batch = create_catalog_import(upload.read(), upload.name, request.user)
        except ValidationError as exc:
            form.add_error("file", _error_message(exc))
        else:
            BackgroundJob.enqueue(
                "compliance.catalog.validate",
                {"batch_id": str(batch.pk)},
                unique_key=f"compliance-catalog-validate:{batch.pk}",
                priority=20,
            )
            messages.success(request, "CSV recebido. A validação foi enviada para a fila.")
            return redirect("management:scf-import-detail", pk=batch.pk)
    return render(
        request,
        "management/form.html",
        {
            "cancel_url": reverse("management:import-list"),
            "description": "Envie o CSV oficial para validação antes da importação atômica.",
            "eyebrow": "Operação · Importações",
            "form": form,
            "submit_label": "Enviar para validação",
            "title": "Importar catálogo SCF",
        },
    )


@login_required
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    batch = get_object_or_404(SCFCatalogImport.objects.select_related("uploaded_by"), pk=pk)
    confirmation_pending = batch.status == CatalogImportStatus.VALIDATED and BackgroundJob.objects.filter(
        unique_key=f"compliance-catalog-import:{batch.pk}",
        status__in=[JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RETRY],
    ).exists()
    return render(
        request,
        "management/scf_import_detail.html",
        {"batch": batch, "confirmation_pending": confirmation_pending},
    )


@login_required
@require_POST
def import_confirm(request: HttpRequest, pk) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    with transaction.atomic():
        batch = get_object_or_404(SCFCatalogImport.objects.select_for_update(), pk=pk)
        if batch.status != CatalogImportStatus.VALIDATED:
            messages.error(request, "A importação ainda não está validada.")
        else:
            job, created = BackgroundJob.enqueue(
                "compliance.catalog.import",
                {"batch_id": str(batch.pk)},
                unique_key=f"compliance-catalog-import:{batch.pk}",
                priority=10,
            )
            if not created and job.status == JobStatus.DEAD:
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
            messages.success(request, "Importação atômica enviada para a fila.")
    return redirect("management:scf-import-detail", pk=batch.pk)


@compliance_access
def program_list(request: HttpRequest) -> HttpResponse:
    page = _page(request, scoped_programs(request.user))
    manageable_program_ids = set(
        scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        )
        .filter(pk__in=[program.pk for program in page.object_list])
        .values_list("pk", flat=True)
    )
    for program in page.object_list:
        program.user_can_manage = (
            program.pk in manageable_program_ids and program.status != ProgramStatus.ARCHIVED
        )
        program.user_can_start_campaign = bool(
            program.user_can_manage
            and program.current_baseline_id
            and program.current_baseline.state == BaselineState.ACTIVE
        )
    return render(
        request,
        "compliance/program_list.html",
        {
            "programs": page,
            "page": page,
            "can_manage": has_role(request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE),
        },
    )


@login_required
def program_edit(request: HttpRequest, pk=None) -> HttpResponse:
    instance = get_object_or_404(ComplianceProgram, pk=pk) if pk else None
    if instance:
        ensure_program_access(request.user, instance, manage=True)
    elif not has_role(request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE):
        raise PermissionDenied
    form = ProgramForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        candidate = form.save(commit=False)
        unit_id = "" if candidate.unit_id is None else str(candidate.unit_id)
        if not has_role(request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, unit_id=unit_id):
            raise PermissionDenied
        candidate.full_clean()
        candidate.save()
        messages.success(request, "Programa salvo.")
        return redirect("compliance:program-detail", pk=candidate.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Programa de conformidade",
            "cancel_url": (
                reverse("compliance:program-detail", args=[instance.pk])
                if instance
                else reverse("compliance:program-list")
            ),
            "program": instance,
        },
    )


@compliance_access
def program_detail(request: HttpRequest, pk) -> HttpResponse:
    program = _program_for_user(request, pk)
    baselines = program.baselines.select_related("release", "parent_revision").all()
    exceptions = ControlException.objects.filter(program_control__baseline__program=program).select_related(
        "program_control__control"
    )
    return render(
        request,
        "compliance/program_detail.html",
        {
            "program": program,
            "baselines": baselines,
            "can_manage": can_manage_program(request.user, program),
            "can_register_external_report": can_register_external_report(request.user, program),
            "can_decide_exceptions": has_role(
                request.user,
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                unit_id="",
            ),
            "exceptions": exceptions,
            "draft": baselines.filter(state=BaselineState.DRAFT).first(),
            "active_campaign_count": program.campaigns.filter(
                status=CampaignStatus.ACTIVE
            ).count(),
        },
    )


@login_required
def baseline_create(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True)
    form = BaselineCreateForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        try:
            baseline, warnings = create_next_baseline(
                program,
                form.cleaned_data["release"],
                request.user,
                parent_revision=form.cleaned_data.get("parent_revision"),
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            for warning in warnings:
                messages.warning(request, warning)
            messages.success(request, "Revisão criada em rascunho para configuração e adoção explícita.")
            return redirect("compliance:baseline-detail", pk=baseline.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Nova revisão do baseline",
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@compliance_access
def baseline_detail(request: HttpRequest, pk) -> HttpResponse:
    baseline = get_object_or_404(
        BaselineRevision.objects.select_related("program__unit", "release", "parent_revision"), pk=pk
    )
    ensure_program_access(request.user, baseline.program)
    controls = baseline.controls.select_related("control", "owner").prefetch_related("responsibilities__user")
    query = request.GET.get("q", "").strip()
    if query:
        controls = controls.filter(Q(control__code__icontains=query) | Q(control__title__icontains=query))
    page = Paginator(controls, 50).get_page(request.GET.get("page"))
    for item in page.object_list:
        item.central_result = inherited_result(item)
        item.shared_evidence = (
            item.central_result.evidence.filter(shared_with_descendants=True) if item.central_result else []
        )
    readiness = (
        baseline_readiness(baseline)
        if baseline.state == BaselineState.DRAFT
        else []
    )
    return render(
        request,
        "compliance/baseline_detail.html",
        {
            "baseline": baseline,
            "page": page,
            "query": query,
            "diff": baseline_diff(baseline),
            "can_manage": can_manage_program(request.user, baseline.program),
            "requirement_form": BaselineRequirementForm(baseline=baseline),
            "direct_form": DirectControlForm(baseline=baseline),
            "defaults_form": BaselineDefaultsForm(baseline=baseline),
            "readiness": readiness,
            "baseline_ready": bool(readiness) and all(
                item["ready"] for item in readiness
            ),
        },
    )


def _draft_baseline(request, pk):
    baseline = get_object_or_404(BaselineRevision.objects.select_related("program", "release"), pk=pk)
    ensure_program_access(request.user, baseline.program, manage=True)
    if baseline.state != BaselineState.DRAFT:
        raise PermissionDenied("O baseline ativo é imutável.")
    return baseline


@login_required
@require_POST
def baseline_add_requirement(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk)
    form = BaselineRequirementForm(request.POST, baseline=baseline)
    if form.is_valid():
        try:
            add_normative_requirement(
                baseline,
                form.cleaned_data["source_revision"],
                classification=form.cleaned_data["classification"],
                rationale=form.cleaned_data["rationale"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Normativo adicionado e controles recalculados.")
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_add_direct(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk)
    form = DirectControlForm(request.POST, baseline=baseline)
    if form.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            item.baseline = baseline
            item.full_clean()
            item.save()
            rebuild_baseline_controls(baseline)
        messages.success(request, "Controle DSR adicionado.")
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_remove_requirement(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(BaselineRequirementSnapshot.objects.select_related("baseline__program"), pk=pk)
    baseline = _draft_baseline(request, item.baseline_id)
    with transaction.atomic():
        item.delete()
        rebuild_baseline_controls(baseline)
    messages.success(request, "Requisito removido e controles recalculados.")
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_remove_direct(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(BaselineDirectControl.objects.select_related("baseline__program"), pk=pk)
    baseline = _draft_baseline(request, item.baseline_id)
    with transaction.atomic():
        item.delete()
        rebuild_baseline_controls(baseline)
    messages.success(request, "Controle DSR removido e baseline recalculado.")
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_apply_defaults(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk)
    form = BaselineDefaultsForm(request.POST, baseline=baseline)
    if form.is_valid():
        updates = {
            "owner": form.cleaned_data["owner"],
            "target_maturity": form.cleaned_data["target_maturity"],
            "execution_mode": form.cleaned_data["execution_mode"],
        }
        if form.cleaned_data["cadence"]:
            updates["cadence"] = form.cleaned_data["cadence"]
        with transaction.atomic():
            baseline = BaselineRevision.objects.select_for_update().get(pk=baseline.pk)
            if baseline.state != BaselineState.DRAFT:
                raise PermissionDenied("O baseline ativo é imutável.")
            updated = baseline.controls.update(**updates, updated_at=timezone.now())
            ControlResponsibility.objects.filter(
                program_control__baseline=baseline,
                responsibility=ResponsibilityKind.ACCOUNTABLE,
            ).delete()
            responsibilities = []
            for control in baseline.controls.all():
                responsibilities.extend(
                    [
                        ControlResponsibility(
                            program_control=control,
                            user=updates["owner"],
                            responsibility=ResponsibilityKind.RESPONSIBLE,
                        ),
                        ControlResponsibility(
                            program_control=control,
                            user=updates["owner"],
                            responsibility=ResponsibilityKind.ACCOUNTABLE,
                        ),
                    ]
                )
            ControlResponsibility.objects.bulk_create(responsibilities, ignore_conflicts=True)
            AuditEvent.append(
                action="COMPLIANCE_BASELINE_DEFAULTS_APPLIED",
                object_type="compliance.baselinerevision",
                object_id=str(baseline.pk),
                actor=request.user,
                source="WEB",
                after={
                    "updated_controls": updated,
                    "owner": str(updates["owner"].pk),
                    "target_maturity": updates["target_maturity"],
                    "execution_mode": updates["execution_mode"],
                    "cadence": updates.get("cadence", ""),
                },
            )
        messages.success(request, "Configuração padrão aplicada aos controles do rascunho.")
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_activate(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk)
    try:
        activate_baseline(baseline, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Baseline ativado. A revisão tornou-se imutável.")
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
def program_control_edit(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True)
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied("Controles de baseline ativo são imutáveis.")
    form = ProgramControlForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Configuração local do controle salva.")
        return redirect("compliance:baseline-detail", pk=item.baseline_id)
    return render(
        request,
        "compliance/program_control_form.html",
        {
            "form": form,
            "title": f"Configurar {item.control.code}",
            "cancel_url": reverse("compliance:baseline-detail", args=[item.baseline_id]),
            "item": item,
            "responsibility_form": ControlResponsibilityForm(program_control=item),
        },
    )


@login_required
@require_POST
def control_responsibility_add(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True)
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied("A matriz RASCI de um baseline ativo é imutável.")
    form = ControlResponsibilityForm(request.POST, program_control=item)
    if form.is_valid():
        assignment = form.save(commit=False)
        assignment.program_control = item
        try:
            assignment.full_clean()
            assignment.save()
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Responsabilidade adicionada à matriz RASCI.")
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:program-control-edit", pk=item.pk)


@login_required
@require_POST
def control_responsibility_remove(request: HttpRequest, pk) -> HttpResponse:
    assignment = get_object_or_404(
        ControlResponsibility.objects.select_related("program_control__baseline__program"),
        pk=pk,
    )
    item = assignment.program_control
    ensure_program_access(request.user, item.baseline.program, manage=True)
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied("A matriz RASCI de um baseline ativo é imutável.")
    if assignment.responsibility == ResponsibilityKind.RESPONSIBLE and assignment.user_id == item.owner_id:
        messages.error(request, "O responsável operacional deve permanecer com o papel R.")
    else:
        assignment.delete()
        messages.success(request, "Responsabilidade removida da matriz RASCI.")
    return redirect("compliance:program-control-edit", pk=item.pk)


@login_required
def control_test_create(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True)
    form = ControlTestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        test = form.save(commit=False)
        test.program_control = item
        test.save()
        messages.success(request, "Teste reutilizável criado.")
        return redirect("compliance:baseline-detail", pk=item.baseline_id)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": f"Novo teste — {item.control.code}",
            "cancel_url": reverse("compliance:baseline-detail", args=[item.baseline_id]),
        },
    )


@login_required
def exception_create(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True)
    form = ExceptionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        exception = form.save(commit=False)
        exception.program_control = item
        exception.requested_by = request.user
        exception.full_clean()
        exception.save()
        messages.success(request, "Exceção enviada para decisão de outro gestor global.")
        return redirect("compliance:program-detail", pk=item.baseline.program_id)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": f"Solicitar exceção — {item.control.code}",
            "cancel_url": reverse("compliance:program-detail", args=[item.baseline.program_id]),
        },
    )


@login_required
@require_POST
def exception_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    exception = get_object_or_404(
        ControlException.objects.select_related("program_control__baseline__program"), pk=pk
    )
    if not has_role(request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, unit_id=""):
        raise PermissionDenied
    try:
        decide_exception(
            exception, request.user, approve=decision == "aprovar", notes=request.POST.get("notes", "")
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Decisão registrada.")
    return redirect("compliance:program-detail", pk=exception.program_control.baseline.program_id)


@compliance_access
def campaign_list(request: HttpRequest) -> HttpResponse:
    campaigns = AssessmentCampaign.objects.filter(program__in=scoped_programs(request.user)).select_related(
        "program", "baseline"
    )
    manageable_programs = list(
        scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        ).exclude(status=ProgramStatus.ARCHIVED)
    )
    eligible_programs = [
        program
        for program in manageable_programs
        if program.current_baseline_id and program.current_baseline.state == BaselineState.ACTIVE
    ]
    page = _page(request, campaigns)
    return render(
        request,
        "compliance/campaign_list.html",
        {
            "campaigns": page,
            "page": page,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:campaign-create",
                show_baseline=True,
            ),
            "has_manageable_programs": bool(manageable_programs),
            "can_create_program": has_role(
                request.user,
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            ),
        },
    )


@login_required
def campaign_create(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True)
    form = CampaignForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        try:
            campaign = start_campaign(
                program=program,
                name=form.cleaned_data["name"],
                starts_on=form.cleaned_data["starts_on"],
                due_date=form.cleaned_data["due_date"],
                actor=request.user,
                controls=form.selected_controls(),
                reviewer=form.cleaned_data["reviewer"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Campanha iniciada e executores notificados.")
            return redirect("compliance:campaign-detail", pk=campaign.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Nova campanha de avaliação",
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@login_required
def program_control_search(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True)
    if not program.current_baseline_id:
        return render(
            request,
            "management/_control_search_results.html",
            {"missing_release": True},
        )
    query = request.GET.get("q", "").strip()
    controls = program.current_baseline.controls.select_related("control__domain")
    if program.unit_id:
        controls = controls.filter(execution_mode="LOCAL")
    if query:
        controls = controls.filter(
            Q(control__code__icontains=query)
            | Q(control__title__icontains=query)
            | Q(control__domain__code__icontains=query)
            | Q(control__domain__name__icontains=query)
        )
    page = Paginator(
        controls.order_by("control__source_order", "control__code"),
        50,
    ).get_page(request.GET.get("page"))
    selected = set(request.GET.getlist("controls"))
    for item in page.object_list:
        item.selected = str(item.pk) in selected
        item.code = item.control.code
        item.title = item.control.title
        item.domain = str(item.control.domain)
    return render(
        request,
        "management/_control_search_results.html",
        {
            "page": page,
            "query": query,
            "search_url": reverse(
                "compliance:program-control-search",
                args=[program.pk],
            ),
            "release_id": "",
        },
    )


@login_required
@require_POST
def campaign_cancel(request: HttpRequest, pk) -> HttpResponse:
    campaign = get_object_or_404(
        AssessmentCampaign.objects.select_related("program"),
        pk=pk,
    )
    ensure_program_access(request.user, campaign.program, manage=True)
    try:
        cancel_campaign(
            campaign,
            request.user,
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Campanha cancelada com histórico preservado.")
    return redirect("compliance:campaign-detail", pk=pk)


@login_required
@require_POST
def program_archive(request: HttpRequest, pk) -> HttpResponse:
    program = _program_for_user(request, pk, manage=True)
    try:
        archive_program(
            program,
            request.user,
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Programa arquivado.")
    return redirect("compliance:program-detail", pk=pk)


@compliance_access
def campaign_detail(request: HttpRequest, pk) -> HttpResponse:
    campaign = get_object_or_404(AssessmentCampaign.objects.select_related("program", "baseline"), pk=pk)
    ensure_program_access(request.user, campaign.program)
    return render(
        request,
        "compliance/campaign_detail.html",
        {
            "campaign": campaign,
            "assessments": campaign.assessments.select_related(
                "program_control__control", "executor", "reviewer"
            ),
            "can_manage": can_manage_program(request.user, campaign.program),
        },
    )


@compliance_access
def assessment_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_assessments(request.user)
    state = request.GET.get("state", "")
    if state:
        queryset = queryset.filter(state=state)
    eligible_programs = [
        program
        for program in scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        )
        if program.current_baseline_id
        and program.status != ProgramStatus.ARCHIVED
        and program.current_baseline.state == BaselineState.ACTIVE
    ]
    page = _page(request, queryset)
    return render(
        request,
        "compliance/assessment_list.html",
        {
            "assessments": page,
            "page": page,
            "state": state,
            "states": AssessmentState.choices,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:campaign-create",
                show_baseline=True,
            ),
        },
    )


@compliance_access
def evidence_list(request: HttpRequest) -> HttpResponse:
    evidence = scoped_evidence(request.user)
    editable_assessments = scoped_assessments(request.user).filter(
        executor=request.user,
        campaign__status=CampaignStatus.ACTIVE,
        state__in={
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        },
    )
    creation_options = [
        {
            "label": (
                f"{assessment.program_control.control.code} — "
                f"{assessment.program_control.control.title}"
            ),
            "description": (
                f"{assessment.campaign.program.code} · {assessment.campaign.name}"
            ),
            "url": reverse("compliance:assessment-detail", args=[assessment.pk]),
        }
        for assessment in editable_assessments
    ]
    page = _page(request, evidence)
    return render(
        request,
        "compliance/evidence_list.html",
        {"evidence": page, "page": page, "creation_options": creation_options},
    )


@compliance_access
def assessment_detail(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    central = inherited_result(assessment.program_control)
    return render(
        request,
        "compliance/assessment_detail.html",
        {
            "assessment": assessment,
            "central_result": central,
            "can_execute": assessment.executor_id == request.user.pk
            and assessment.campaign.status == CampaignStatus.ACTIVE
            and assessment.state
            in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            },
            "can_review": can_review_program(request.user, assessment.campaign.program)
            and assessment.campaign.status == CampaignStatus.ACTIVE
            and assessment.executor_id != request.user.pk,
            "evidence_form": EvidenceForm(assessment=assessment),
            "review_form": ReviewForm(),
        },
    )


@login_required
def assessment_execute(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if assessment.campaign.status != CampaignStatus.ACTIVE or assessment.executor_id != request.user.pk or assessment.state in {
        AssessmentState.SUBMITTED,
        AssessmentState.APPROVED,
    }:
        raise PermissionDenied
    form = AssessmentForm(request.POST or None, instance=assessment)
    formset = TestExecutionFormSet(
        request.POST or None,
        queryset=assessment.test_runs.all(),
        prefix="tests",
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            item = form.save(commit=False)
            item.state = AssessmentState.IN_PROGRESS
            item.save()
            formset.save()
        messages.success(request, "Execução salva em rascunho.")
        return redirect("compliance:assessment-detail", pk=assessment.pk)
    return render(
        request,
        "compliance/assessment_execute.html",
        {"assessment": assessment, "form": form, "formset": formset},
    )


@login_required
@require_POST
def assessment_submit(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    try:
        submit_assessment(assessment, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Avaliação submetida para revisão de conformidade da 2ª linha.")
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@require_POST
def assessment_review(request: HttpRequest, pk, decision: str) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if not can_review_program(request.user, assessment.campaign.program):
        raise PermissionDenied
    form = ReviewForm(request.POST, required=decision == "devolver")
    if form.is_valid():
        try:
            if decision == "aprovar":
                approve_assessment(assessment, request.user, form.cleaned_data["notes"])
            else:
                return_assessment(assessment, request.user, form.cleaned_data["notes"])
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Revisão registrada.")
    else:
        messages.error(request, "Informe as observações obrigatórias.")
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@require_POST
def evidence_upload(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if assessment.campaign.status != CampaignStatus.ACTIVE or assessment.executor_id != request.user.pk or assessment.state not in {
        AssessmentState.DRAFT,
        AssessmentState.IN_PROGRESS,
        AssessmentState.RETURNED,
    }:
        raise PermissionDenied
    form = EvidenceForm(request.POST, request.FILES, assessment=assessment)
    if form.is_valid():
        try:
            create_evidence(
                actor=request.user,
                program=assessment.campaign.program,
                assessment=assessment,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
                url=form.cleaned_data["url"],
                erl_code=form.cleaned_data["erl_code"],
                shared=form.cleaned_data["shared_with_descendants"],
                supersedes=form.cleaned_data["supersedes"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Evidência registrada com hash SHA-256.")
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@require_POST
def evidence_remove(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(EvidenceArtifact.objects.select_related("assessment__executor"), pk=pk)
    if not evidence.assessment_id or evidence.assessment.executor_id != request.user.pk:
        raise PermissionDenied
    assessment_id = evidence.assessment_id
    try:
        delete_evidence(actor=request.user, evidence=evidence)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Evidência de rascunho excluída.")
    return redirect("compliance:assessment-detail", pk=assessment_id)


@login_required
def evidence_download(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(
        EvidenceArtifact.objects.select_related(
            "program",
            "assessment",
            "finding_action__finding__owner",
            "finding_action__owner",
        ),
        pk=pk,
    )
    if not can_download_evidence(request.user, evidence) or not evidence.file:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.evidenceartifact",
        object_id=str(evidence.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": evidence.original_name, "sha256": evidence.sha256},
    )
    response = FileResponse(
        evidence.file.open("rb"), content_type=evidence.mime_type or "application/octet-stream"
    )
    response["Content-Disposition"] = content_disposition_header(True, evidence.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@compliance_access
def external_audit_engagement_list(request: HttpRequest) -> HttpResponse:
    visible_findings = scoped_findings(request.user)
    visible_reports = ExternalAuditReport.objects.filter(
        Q(program__in=scoped_programs(request.user)) | Q(findings__in=visible_findings)
    ).distinct()
    engagements = scoped_external_audit_engagements(request.user).prefetch_related(
        Prefetch(
            "diligences",
            queryset=scoped_external_audit_diligences(request.user),
        ),
        Prefetch("reports", queryset=visible_reports),
    )
    eligible_programs = scoped_programs(
        request.user,
        capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
    )
    page = _page(request, engagements)
    return render(
        request,
        "compliance/external_audit_engagement_list.html",
        {
            "engagements": page,
            "page": page,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:external-audit-engagement-create",
            ),
        },
    )


@login_required
def external_audit_engagement_create(request: HttpRequest, program_pk) -> HttpResponse:
    program = get_object_or_404(
        scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        ),
        pk=program_pk,
    )
    if not can_manage_external_audit(request.user, program):
        raise PermissionDenied
    form = ExternalAuditEngagementForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        try:
            engagement = create_external_audit_engagement(
                program=program,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                audit_firm=form.cleaned_data["audit_firm"],
                scope=form.cleaned_data["scope"],
                starts_on=form.cleaned_data["starts_on"],
                expected_report_on=form.cleaned_data["expected_report_on"],
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Auditoria externa registrada.")
            return redirect("compliance:external-audit-engagement-detail", pk=engagement.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Registrar auditoria ou campanha externa",
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@compliance_access
def external_audit_engagement_detail(request: HttpRequest, pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, pk)
    return render(
        request,
        "compliance/external_audit_engagement_detail.html",
        {
            "engagement": engagement,
            "can_manage": can_manage_external_audit(request.user, engagement.program),
        },
    )


@login_required
@require_POST
def external_audit_engagement_close(request: HttpRequest, pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, pk)
    try:
        close_external_audit_engagement(engagement, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Auditoria externa encerrada.")
    return redirect("compliance:external-audit-engagement-detail", pk=engagement.pk)


@login_required
def external_audit_diligence_create(request: HttpRequest, engagement_pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, engagement_pk)
    if not can_manage_external_audit(request.user, engagement.program):
        raise PermissionDenied
    form = ExternalAuditDiligenceForm(request.POST or None, engagement=engagement)
    if request.method == "POST" and form.is_valid():
        try:
            diligence = create_external_audit_diligence(
                engagement=engagement,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                request_text=form.cleaned_data["request_text"],
                received_on=form.cleaned_data["received_on"],
                response_due_date=form.cleaned_data["response_due_date"],
                owner=form.cleaned_data["owner"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Diligência registrada e responsável notificado.")
            return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": f"Nova diligência · {engagement.reference}",
            "cancel_url": reverse(
                "compliance:external-audit-engagement-detail", args=[engagement.pk]
            ),
            "engagement": engagement,
        },
    )


@compliance_access
def external_audit_diligence_detail(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    can_manage = can_manage_external_audit(request.user, diligence.engagement.program)
    diligence_guidance = {
        ExternalAuditDiligenceStatus.RECEIVED: {
            "action": "Analisar a solicitação, reunir documentos e preparar a resposta.",
            "responsible": diligence.owner,
            "step": 1,
        },
        ExternalAuditDiligenceStatus.IN_PROGRESS: {
            "action": "Concluir a resposta e submetê-la à revisão da 2ª linha.",
            "responsible": diligence.owner,
            "step": 2,
        },
        ExternalAuditDiligenceStatus.UNDER_REVIEW: {
            "action": "Revisar a resposta; aprovar ou devolver com justificativa.",
            "responsible": "Gestor de conformidade da 2ª linha",
            "step": 3,
        },
        ExternalAuditDiligenceStatus.RESPONDED: {
            "action": "Confirmar o envio e registrar o encerramento da diligência.",
            "responsible": "Gestor de conformidade da 2ª linha",
            "step": 4,
        },
        ExternalAuditDiligenceStatus.CLOSED: {
            "action": "Fluxo concluído; documentos e decisões permanecem disponíveis para consulta.",
            "responsible": "Histórico encerrado",
            "step": 5,
        },
    }[diligence.status]
    return render(
        request,
        "compliance/external_audit_diligence_detail.html",
        {
            "diligence": diligence,
            "can_handle": can_handle_diligence(request.user, diligence),
            "can_respond": can_prepare_diligence_response(request.user, diligence),
            "can_manage": can_manage,
            "can_review": can_review_program(request.user, diligence.engagement.program),
            "artifact_form": ExternalAuditDiligenceArtifactForm(can_manage=can_manage),
            "response_form": FindingResponseForm(),
            "response_review_form": FindingResponseReviewForm(),
            "response_send_form": FindingResponseSendForm(),
            "next_action": diligence_guidance,
            "workflow_steps": [
                "Receber",
                "Preparar resposta",
                "Revisar",
                "Enviar",
                "Encerrar",
            ],
        },
    )


@login_required
@require_POST
def external_audit_diligence_artifact_upload(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    if not can_handle_diligence(request.user, diligence):
        raise PermissionDenied
    form = ExternalAuditDiligenceArtifactForm(
        request.POST,
        request.FILES,
        can_manage=can_manage_external_audit(request.user, diligence.engagement.program),
    )
    if form.is_valid():
        try:
            create_diligence_artifact(
                diligence=diligence,
                actor=request.user,
                direction=form.cleaned_data["direction"],
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
                url=form.cleaned_data["url"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Documento da diligência registrado.")
    else:
        messages.error(request, "Informe exatamente um arquivo ou link válido.")
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@login_required
def external_audit_diligence_artifact_download(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(
        ExternalAuditDiligenceArtifact.objects.select_related("diligence"),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    if not artifact.file:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.externalauditdiligenceartifact",
        object_id=str(artifact.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": artifact.original_name, "sha256": artifact.sha256},
    )
    response = FileResponse(
        artifact.file.open("rb"),
        content_type=artifact.mime_type or "application/octet-stream",
    )
    response["Content-Disposition"] = content_disposition_header(True, artifact.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_POST
def external_audit_diligence_response_submit(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    form = FindingResponseForm(request.POST)
    if form.is_valid():
        try:
            submit_diligence_response(
                diligence,
                request.user,
                response_text=form.cleaned_data["response_text"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Resposta submetida à revisão da 2ª linha.")
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@login_required
@require_POST
def external_audit_diligence_response_review(
    request: HttpRequest, pk, decision: str
) -> HttpResponse:
    response = get_object_or_404(
        ExternalAuditDiligenceResponse.objects.select_related(
            "diligence__engagement__program"
        ),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    form = FindingResponseReviewForm(request.POST, required=decision == "devolver")
    if form.is_valid():
        try:
            review_diligence_response(
                response,
                request.user,
                approve=decision == "aprovar",
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Revisão da resposta registrada.")
    return redirect(
        "compliance:external-audit-diligence-detail", pk=response.diligence_id
    )


@login_required
@require_POST
def external_audit_diligence_response_send(request: HttpRequest, pk) -> HttpResponse:
    response = get_object_or_404(
        ExternalAuditDiligenceResponse.objects.select_related(
            "diligence__engagement__program"
        ),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    form = FindingResponseSendForm(request.POST)
    if form.is_valid():
        try:
            send_diligence_response(
                response,
                request.user,
                delivery_reference=form.cleaned_data["delivery_reference"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Envio da resposta à diligência registrado.")
    return redirect(
        "compliance:external-audit-diligence-detail", pk=response.diligence_id
    )


@login_required
def external_audit_diligence_extension_request(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    if not can_handle_diligence(request.user, diligence):
        raise PermissionDenied
    form = ExternalAuditDiligenceExtensionForm(
        request.POST or None,
        diligence=diligence,
    )
    if request.method == "POST" and form.is_valid():
        try:
            request_diligence_extension(
                diligence,
                request.user,
                requested_due_date=form.cleaned_data["requested_due_date"],
                justification=form.cleaned_data["justification"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Solicitação de prorrogação registrada.")
            return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Solicitar prorrogação da diligência",
            "cancel_url": reverse(
                "compliance:external-audit-diligence-detail", args=[diligence.pk]
            ),
            "diligence": diligence,
        },
    )


@login_required
@require_POST
def external_audit_diligence_extension_decide(
    request: HttpRequest, pk, decision: str
) -> HttpResponse:
    extension = get_object_or_404(
        ExternalAuditDiligenceExtension.objects.select_related(
            "diligence__engagement__program"
        ),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    try:
        decide_diligence_extension(
            extension,
            request.user,
            approve=decision == "aprovar",
            notes=request.POST.get("notes", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Decisão sobre a prorrogação registrada.")
    return redirect(
        "compliance:external-audit-diligence-detail", pk=extension.diligence_id
    )


@login_required
@require_POST
def external_audit_diligence_close(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    try:
        close_diligence(diligence, request.user, notes=request.POST.get("notes", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Diligência encerrada.")
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@compliance_access
def external_report_list(request: HttpRequest) -> HttpResponse:
    visible_findings = scoped_findings(request.user)
    reports = (
        ExternalAuditReport.objects.filter(
            Q(program__in=scoped_programs(request.user)) | Q(findings__in=visible_findings)
        )
        .select_related("engagement", "program", "registered_by")
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct()
    )
    eligible_engagements = ExternalAuditEngagement.objects.filter(
        program__in=scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        )
    ).exclude(status=ExternalAuditEngagementStatus.CLOSED).select_related("program")
    creation_options = [
        {
            "label": f"{engagement.reference} — {engagement.title}",
            "description": f"{engagement.program.code} · {engagement.audit_firm}",
            "url": reverse("compliance:external-report-create", args=[engagement.pk]),
        }
        for engagement in eligible_engagements
    ]
    page = _page(request, reports)
    return render(
        request,
        "compliance/external_report_list.html",
        {"reports": page, "page": page, "creation_options": creation_options},
    )


@login_required
def external_report_create(request: HttpRequest, engagement_pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, engagement_pk)
    if not can_register_external_report(request.user, engagement.program):
        raise PermissionDenied
    form = ExternalAuditReportForm(
        request.POST or None,
        request.FILES or None,
        engagement=engagement,
    )
    if request.method == "POST" and form.is_valid():
        try:
            report = create_external_audit_report(
                engagement=engagement,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                issued_on=form.cleaned_data["issued_on"],
                received_on=form.cleaned_data["received_on"],
                response_due_date=form.cleaned_data["response_due_date"],
                upload=form.cleaned_data["file"],
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Relatório externo registrado com hash de integridade.")
            return redirect("compliance:external-report-detail", pk=report.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Registrar relatório de auditoria independente",
            "cancel_url": reverse(
                "compliance:external-audit-engagement-detail", args=[engagement.pk]
            ),
            "engagement": engagement,
        },
    )


def _external_report_for_user(request, pk):
    visible_findings = scoped_findings(request.user).select_related("owner")
    return get_object_or_404(
        ExternalAuditReport.objects.filter(
            Q(program__in=scoped_programs(request.user))
            | Q(findings__in=visible_findings)
        )
        .select_related("engagement", "program", "registered_by")
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct(),
        pk=pk,
    )


@compliance_access
def external_report_detail(request: HttpRequest, pk) -> HttpResponse:
    report = _external_report_for_user(request, pk)
    return render(
        request,
        "compliance/external_report_detail.html",
        {
            "report": report,
            "can_register": can_register_external_report(request.user, report.program)
            and report.engagement.status != ExternalAuditEngagementStatus.CLOSED,
            "can_download": can_view_program(request.user, report.program),
        },
    )


@login_required
def external_report_download(request: HttpRequest, pk) -> HttpResponse:
    report = _external_report_for_user(request, pk)
    if not can_view_program(request.user, report.program):
        raise PermissionDenied
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.externalauditreport",
        object_id=str(report.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": report.original_name, "sha256": report.sha256},
    )
    response = FileResponse(report.file.open("rb"), content_type=report.mime_type)
    response["Content-Disposition"] = content_disposition_header(True, report.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def external_finding_create(request: HttpRequest, report_pk) -> HttpResponse:
    report = _external_report_for_user(request, report_pk)
    if not can_register_external_report(request.user, report.program):
        raise PermissionDenied
    form = ExternalFindingForm(request.POST or None, report=report)
    if request.method == "POST" and form.is_valid():
        try:
            finding = create_external_finding(
                report=report,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                recommendation=form.cleaned_data["recommendation"],
                severity=form.cleaned_data["severity"],
                owner=form.cleaned_data["owner"],
                response_due_date=form.cleaned_data["response_due_date"],
                remediation_due_date=form.cleaned_data["remediation_due_date"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Achado externo registrado e atribuído.")
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": f"Novo achado · {report.reference}",
            "cancel_url": reverse("compliance:external-report-detail", args=[report.pk]),
            "report": report,
        },
    )


@compliance_access
def finding_list(request: HttpRequest) -> HttpResponse:
    eligible_reports = ExternalAuditReport.objects.filter(
        program__in=scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        ),
    ).exclude(
        engagement__status=ExternalAuditEngagementStatus.CLOSED,
    ).select_related("engagement", "program")
    creation_options = [
        {
            "label": f"{report.reference} — {report.title}",
            "description": f"{report.program.code} · {report.issuer}",
            "url": reverse("compliance:external-finding-create", args=[report.pk]),
        }
        for report in eligible_reports
    ]
    findings = scoped_findings(request.user).prefetch_related("responses")
    internal_findings = _page(
        request,
        findings.filter(assessment__isnull=False),
        parameter="internos",
    )
    external_findings = _page(
        request,
        findings.filter(external_report__isnull=False),
        parameter="externos",
    )
    return render(
        request,
        "compliance/finding_list.html",
        {
            "internal_findings": internal_findings,
            "external_findings": external_findings,
            "creation_options": creation_options,
        },
    )


@compliance_access
def finding_detail(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    for action in finding.actions.all():
        action.user_can_handle = can_handle_finding_action(request.user, action)
    can_respond = finding.owner_id == request.user.pk or can_coordinate_findings(
        request.user, finding.program
    )
    can_submit_conclusion = finding.owner_id == request.user.pk
    response_statuses = {response.status for response in finding.responses.all()}
    has_open_or_sent_response = bool(
        response_statuses
        & {
            FindingResponseStatus.SUBMITTED,
            FindingResponseStatus.APPROVED,
            FindingResponseStatus.SENT,
        }
    )
    deadline_extension_form = FindingDeadlineExtensionForm(finding=finding)
    can_edit = can_edit_finding(request.user, finding)
    finding_guidance = {
        FindingStatus.OPEN: {
            "action": "Definir o tratamento e iniciar as providências.",
            "responsible": finding.owner or "Coordenação do programa",
            "step": 1,
        },
        FindingStatus.REMEDIATING: {
            "action": "Concluir as providências, anexar evidências e submeter a síntese.",
            "responsible": finding.owner or "Responsável da 1ª linha",
            "step": 2,
        },
        FindingStatus.VERIFYING: {
            "action": "Validar a conclusão ou devolver à 1ª linha com justificativa.",
            "responsible": "Gestor de conformidade da 2ª linha",
            "step": 3,
        },
        FindingStatus.INTERNALLY_COMPLETED: {
            "action": (
                "Registrar o encerramento externo após o envio da resposta."
                if finding.external_report_id
                else "Tratamento concluído e preservado para acompanhamento."
            ),
            "responsible": (
                "Gestor de conformidade da 2ª linha"
                if finding.external_report_id
                else "Histórico interno"
            ),
            "step": 4,
        },
        FindingStatus.CLOSED: {
            "action": "Fluxo encerrado; respostas, evidências e decisões são somente leitura.",
            "responsible": "Histórico encerrado",
            "step": 5,
        },
    }[finding.status]
    return render(
        request,
        "compliance/finding_detail.html",
        {
            "finding": finding,
            "can_coordinate": can_coordinate_findings(request.user, finding.program),
            "can_edit": can_edit,
            "can_add_action": can_create_finding_action(request.user, finding),
            "can_respond": can_respond,
            "can_submit_conclusion": can_submit_conclusion,
            "can_submit_response": can_respond
            and finding.external_report_id is not None
            and finding.status != FindingStatus.CLOSED
            and not has_open_or_sent_response,
            "can_request_extension": can_respond
            and bool(deadline_extension_form.fields["kind"].choices),
            "can_review": can_review_program(request.user, finding.program),
            "has_sent_response": FindingResponseStatus.SENT in response_statuses,
            "risk_form": RiskLinkForm(program=finding.program, finding=finding),
            "response_form": FindingResponseForm(),
            "response_review_form": FindingResponseReviewForm(),
            "response_send_form": FindingResponseSendForm(),
            "action_evidence_form": FindingActionEvidenceForm(),
            "deadline_extension_form": deadline_extension_form,
            "next_action": finding_guidance,
            "workflow_steps": [
                "Triar",
                "Executar providências",
                "Validar",
                "Responder",
                "Encerrar",
            ],
        },
    )


@login_required
def finding_edit(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    if not can_edit_finding(request.user, finding):
        raise PermissionDenied
    form = FindingForm(request.POST or None, instance=finding, program=finding.program)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Responsável e prazos do achado atualizados.")
        return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Triar achado e definir prazos",
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_move(request: HttpRequest, pk, target: str) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    try:
        transition_finding(finding, request.user, target, notes=request.POST.get("notes", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Situação do achado atualizada.")
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
@require_POST
def finding_link_risks(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    if not can_edit_finding(request.user, finding):
        raise PermissionDenied
    form = RiskLinkForm(request.POST, program=finding.program, finding=finding)
    if form.is_valid():
        risks = form.cleaned_data["risks"]
        finding.risks.set(risks)
        finding.risk_disposition = "LINKED" if risks else "NOT_APPLICABLE"
        finding.risk_justification = form.cleaned_data["no_link_justification"].strip()
        finding.full_clean()
        finding.save(update_fields=["risk_disposition", "risk_justification", "updated_at"])
        messages.success(request, "Triagem de risco registrada.")
    else:
        messages.error(request, _error_message(ValidationError(form.errors.as_text())))
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
def finding_action_create(request: HttpRequest, finding_pk) -> HttpResponse:
    finding = _finding_for_user(request, finding_pk)
    if not can_create_finding_action(request.user, finding):
        raise PermissionDenied
    form = FindingActionForm(request.POST or None, finding=finding)
    if request.method == "POST" and form.is_valid():
        try:
            create_finding_action(
                finding=finding,
                actor=request.user,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                owner=form.cleaned_data["owner"],
                due_date=form.cleaned_data["due_date"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Providência adicionada ao achado.")
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Adicionar providência",
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_action_move(request: HttpRequest, pk, target: str) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(request.user, action):
        raise PermissionDenied
    form = FindingActionCompletionForm(request.POST) if target == FindingActionStatus.COMPLETED else None
    if form is not None and not form.is_valid():
        messages.error(request, "Registre a conclusão da providência.")
    else:
        try:
            transition_finding_action(
                action,
                request.user,
                target,
                completion_notes=form.cleaned_data["completion_notes"] if form else "",
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Situação da providência atualizada.")
    return redirect("compliance:finding-detail", pk=action.finding_id)


@login_required
@require_POST
def finding_action_evidence_upload(request: HttpRequest, pk) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(request.user, action):
        raise PermissionDenied
    form = FindingActionEvidenceForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            create_action_evidence(
                actor=request.user,
                action=action,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
                url=form.cleaned_data["url"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Evidência da providência adicionada.")
    else:
        messages.error(request, "Informe exatamente um arquivo ou link válido.")
    return redirect("compliance:finding-detail", pk=action.finding_id)


@login_required
@require_POST
def finding_action_evidence_remove(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(
        EvidenceArtifact.objects.select_related("finding_action__finding"), pk=pk
    )
    if not evidence.finding_action_id:
        raise PermissionDenied
    finding_id = evidence.finding_action.finding_id
    try:
        delete_evidence(actor=request.user, evidence=evidence)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Evidência da providência excluída.")
    return redirect("compliance:finding-detail", pk=finding_id)


@login_required
@require_POST
def finding_response_submit(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    form = FindingResponseForm(request.POST)
    if form.is_valid():
        try:
            submit_finding_response(
                finding, request.user, response_text=form.cleaned_data["response_text"]
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Nova versão da resposta submetida à 2ª linha.")
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
@require_POST
def finding_response_review(request: HttpRequest, pk, decision: str) -> HttpResponse:
    response = get_object_or_404(FindingResponse.objects.select_related("finding__program"), pk=pk)
    if not can_review_program(request.user, response.finding.program):
        raise PermissionDenied
    form = FindingResponseReviewForm(request.POST, required=decision == "devolver")
    if form.is_valid():
        try:
            review_finding_response(
                response,
                request.user,
                approve=decision == "aprovar",
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Revisão da resposta registrada.")
    else:
        messages.error(request, "Informe o motivo da devolução.")
    return redirect("compliance:finding-detail", pk=response.finding_id)


@login_required
@require_POST
def finding_response_send(request: HttpRequest, pk) -> HttpResponse:
    response = get_object_or_404(FindingResponse.objects.select_related("finding__program"), pk=pk)
    if not can_review_program(request.user, response.finding.program):
        raise PermissionDenied
    form = FindingResponseSendForm(request.POST)
    if form.is_valid():
        try:
            send_finding_response(
                response,
                request.user,
                delivery_reference=form.cleaned_data["delivery_reference"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, "Envio da resposta registrado.")
    else:
        messages.error(request, "Informe a referência de envio.")
    return redirect("compliance:finding-detail", pk=response.finding_id)


@login_required
def finding_deadline_extension_request(request: HttpRequest, finding_pk) -> HttpResponse:
    finding = _finding_for_user(request, finding_pk)
    if finding.owner_id != request.user.pk and not can_coordinate_findings(
        request.user, finding.program
    ):
        raise PermissionDenied
    form = FindingDeadlineExtensionForm(request.POST or None, finding=finding)
    if request.method == "POST" and form.is_valid():
        try:
            request_deadline_extension(
                finding,
                request.user,
                kind=form.cleaned_data["kind"],
                requested_due_date=form.cleaned_data["requested_due_date"],
                justification=form.cleaned_data["justification"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Solicitação de prorrogação registrada.")
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Solicitar prorrogação de prazo",
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_deadline_extension_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    extension = get_object_or_404(
        FindingDeadlineExtension.objects.select_related("finding__program"), pk=pk
    )
    if not can_review_program(request.user, extension.finding.program):
        raise PermissionDenied
    try:
        decide_deadline_extension(
            extension,
            request.user,
            approve=decision == "aprovar",
            notes=request.POST.get("notes", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Decisão sobre a prorrogação registrada.")
    return redirect("compliance:finding-detail", pk=extension.finding_id)


@compliance_access
def report_list(request: HttpRequest) -> HttpResponse:
    programs = list(scoped_programs(request.user))
    campaign_program_ids = set(
        AssessmentCampaign.objects.filter(program__in=programs).values_list(
            "program_id", flat=True
        )
    )
    eligible_programs = [
        program
        for program in programs
        if program.current_baseline_id or program.pk in campaign_program_ids
    ]
    reports = ComplianceReport.objects.filter(program__in=programs).select_related(
        "program", "campaign", "requested_by"
    )
    page = _page(request, reports)
    return render(
        request,
        "compliance/report_list.html",
        {
            "reports": page,
            "page": page,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:report-request",
                show_baseline=True,
            ),
        },
    )


@login_required
def report_request(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk)
    form = ReportRequestForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        report = form.save(commit=False)
        report.program = program
        report.requested_by = request.user
        report.save()
        BackgroundJob.enqueue(
            "compliance.report.generate",
            {"report_id": str(report.pk)},
            unique_key=f"compliance-report:{report.pk}",
            priority=60,
        )
        messages.success(request, "Exportação enviada para processamento.")
        return redirect("compliance:report-list")
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Exportar resultados de conformidade",
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@login_required
def report_download(request: HttpRequest, pk) -> HttpResponse:
    report = get_object_or_404(ComplianceReport.objects.select_related("program"), pk=pk)
    ensure_program_access(request.user, report.program)
    if report.status != ReportStatus.READY or not report.file:
        raise Http404
    content_type = "application/pdf" if report.format == "PDF" else "text/csv; charset=utf-8"
    response = FileResponse(report.file.open("rb"), content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, report.filename)
    response["X-Content-Type-Options"] = "nosniff"
    return response
