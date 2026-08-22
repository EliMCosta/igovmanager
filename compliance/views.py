from __future__ import annotations

from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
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
    FindingForm,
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
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ControlAssessment,
    ControlException,
    ControlResponsibility,
    EvidenceArtifact,
    FindingStatus,
    ProgramControl,
    ReportStatus,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.permissions import (
    COMPLIANCE_ROLES,
    can_download_evidence,
    can_import_catalog,
    can_manage_program,
    can_review_program,
    ensure_program_access,
    scoped_assessments,
    scoped_evidence,
    scoped_programs,
)
from compliance.services.catalog import create_catalog_import
from compliance.services.dashboard import compliance_posture
from compliance.services.evidence import create_evidence, delete_evidence
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    baseline_diff,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    inherited_result,
    move_finding,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, BackgroundJob, JobStatus, Role
from core.permissions import has_role


def _error_message(exc: ValidationError) -> str:
    return "; ".join(exc.messages)


def compliance_access(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if has_role(request.user, *COMPLIANCE_ROLES):
            return view(request, *args, **kwargs)
        if ControlAssessment.objects.filter(Q(executor=request.user) | Q(reviewer=request.user)).exists():
            return view(request, *args, **kwargs)
        raise PermissionDenied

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


@compliance_access
def dashboard(request: HttpRequest) -> HttpResponse:
    programs = scoped_programs(request.user)
    assessments = scoped_assessments(request.user)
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
        "open_findings": ComplianceFinding.objects.filter(assessment__campaign__program__in=programs)
        .exclude(status=FindingStatus.CLOSED)
        .count(),
        "late_remediations": ComplianceFinding.objects.filter(
            assessment__campaign__program__in=programs,
            due_date__lt=timezone.localdate(),
        )
        .exclude(status=FindingStatus.CLOSED)
        .count(),
        "my_assessments": assessments.filter(executor=request.user)
        .exclude(state=AssessmentState.APPROVED)
        .order_by("-program_control__control__weight", "due_date")[:8],
        "programs": programs[:8],
    }
    return render(request, "compliance/dashboard.html", context)


@compliance_access
def catalog_list(request: HttpRequest) -> HttpResponse:
    releases = SCFCatalogRelease.objects.all()
    return render(
        request,
        "compliance/catalog_list.html",
        {"releases": releases, "can_import": can_import_catalog(request.user)},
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
    return render(
        request,
        "compliance/program_list.html",
        {
            "programs": scoped_programs(request.user),
            "can_manage": has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER),
        },
    )


@login_required
def program_edit(request: HttpRequest, pk=None) -> HttpResponse:
    instance = get_object_or_404(ComplianceProgram, pk=pk) if pk else None
    if instance:
        ensure_program_access(request.user, instance, manage=True)
    elif not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER):
        raise PermissionDenied
    form = ProgramForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        candidate = form.save(commit=False)
        unit_id = "" if candidate.unit_id is None else str(candidate.unit_id)
        if not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=unit_id):
            raise PermissionDenied
        candidate.full_clean()
        candidate.save()
        messages.success(request, "Programa salvo.")
        return redirect("compliance:program-detail", pk=candidate.pk)
    return render(
        request,
        "compliance/form.html",
        {"form": form, "title": "Programa de conformidade", "cancel_url": reverse("compliance:program-list")},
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
            "can_decide_exceptions": has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=""),
            "exceptions": exceptions,
            "draft": baselines.filter(state=BaselineState.DRAFT).first(),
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
    if not has_role(request.user, Role.ADMIN, Role.GOVERNANCE_MANAGER, unit_id=""):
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
    return render(request, "compliance/campaign_list.html", {"campaigns": campaigns})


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
        },
    )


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
        },
    )


@compliance_access
def assessment_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_assessments(request.user)
    state = request.GET.get("state", "")
    if state:
        queryset = queryset.filter(state=state)
    return render(
        request,
        "compliance/assessment_list.html",
        {"assessments": queryset, "state": state, "states": AssessmentState.choices},
    )


@compliance_access
def evidence_list(request: HttpRequest) -> HttpResponse:
    evidence = scoped_evidence(request.user)
    return render(request, "compliance/evidence_list.html", {"evidence": evidence})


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
            and assessment.state
            in {
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.RETURNED,
            },
            "can_review": can_review_program(request.user, assessment.campaign.program)
            and assessment.executor_id != request.user.pk,
            "evidence_form": EvidenceForm(assessment=assessment),
            "review_form": ReviewForm(),
        },
    )


@login_required
def assessment_execute(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if assessment.executor_id != request.user.pk or assessment.state in {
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
        messages.success(request, "Avaliação submetida para revisão independente.")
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
    if assessment.executor_id != request.user.pk or assessment.state not in {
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
    evidence = get_object_or_404(EvidenceArtifact.objects.select_related("program", "assessment"), pk=pk)
    if not can_download_evidence(request.user, evidence) or not evidence.file:
        raise Http404
    response = FileResponse(
        evidence.file.open("rb"), content_type=evidence.mime_type or "application/octet-stream"
    )
    response["Content-Disposition"] = content_disposition_header(True, evidence.original_name)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@compliance_access
def finding_list(request: HttpRequest) -> HttpResponse:
    programs = scoped_programs(request.user)
    findings = ComplianceFinding.objects.filter(assessment__campaign__program__in=programs).select_related(
        "assessment__program_control__control", "owner"
    )
    return render(request, "compliance/finding_list.html", {"findings": findings})


@compliance_access
def finding_detail(request: HttpRequest, pk) -> HttpResponse:
    finding = get_object_or_404(
        ComplianceFinding.objects.select_related(
            "assessment__campaign__program", "assessment__program_control__control", "owner", "verified_by"
        ).prefetch_related("risks"),
        pk=pk,
    )
    ensure_program_access(request.user, finding.assessment.campaign.program)
    return render(
        request,
        "compliance/finding_detail.html",
        {
            "finding": finding,
            "can_manage": can_manage_program(request.user, finding.assessment.campaign.program),
            "can_verify": can_review_program(request.user, finding.assessment.campaign.program),
            "risk_form": RiskLinkForm(program=finding.assessment.campaign.program),
        },
    )


@login_required
def finding_edit(request: HttpRequest, pk) -> HttpResponse:
    finding = get_object_or_404(
        ComplianceFinding.objects.select_related("assessment__campaign__program"), pk=pk
    )
    ensure_program_access(request.user, finding.assessment.campaign.program, manage=True)
    form = FindingForm(request.POST or None, instance=finding)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Triagem e plano de remediação salvos.")
        return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Tratar achado",
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
        },
    )


@login_required
@require_POST
def finding_move(request: HttpRequest, pk, target: str) -> HttpResponse:
    finding = get_object_or_404(
        ComplianceFinding.objects.select_related("assessment__campaign__program"), pk=pk
    )
    program = finding.assessment.campaign.program
    if target == FindingStatus.CLOSED:
        ensure_program_access(request.user, program, review=True)
    else:
        ensure_program_access(request.user, program, manage=True)
    try:
        move_finding(finding, request.user, target, notes=request.POST.get("notes", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, "Situação do achado atualizada.")
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
@require_POST
def finding_link_risks(request: HttpRequest, pk) -> HttpResponse:
    finding = get_object_or_404(
        ComplianceFinding.objects.select_related("assessment__campaign__program"), pk=pk
    )
    program = finding.assessment.campaign.program
    ensure_program_access(request.user, program, manage=True)
    form = RiskLinkForm(request.POST, program=program)
    if form.is_valid():
        finding.risks.set(form.cleaned_data["risks"])
        messages.success(request, "Vínculos explícitos com riscos atualizados.")
    else:
        messages.error(request, "Selecione riscos do mesmo escopo.")
    return redirect("compliance:finding-detail", pk=finding.pk)


@compliance_access
def report_list(request: HttpRequest) -> HttpResponse:
    reports = ComplianceReport.objects.filter(program__in=scoped_programs(request.user)).select_related(
        "program", "campaign", "requested_by"
    )
    return render(request, "compliance/report_list.html", {"reports": reports})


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
        messages.success(request, "Relatório enviado para geração assíncrona.")
        return redirect("compliance:report-list")
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": "Gerar relatório de conformidade",
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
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
