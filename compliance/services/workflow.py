from __future__ import annotations

import calendar
from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ControlTest,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceStatus,
    FindingAction,
    FindingActionStatus,
    FindingResponseStatus,
    ProgramControl,
    ProgramStatus,
    RequirementClass,
    RiskDisposition,
    TestExecution,
    TestResult,
)
from compliance.permissions import can_execute_assessment, can_manage_program, can_review_program
from compliance.services.procedures import test_snapshot
from core.models import (
    AuditEvent,
    BackgroundJob,
    CapabilityCode,
    Notification,
    NotificationSeverity,
)
from core.permissions import action_capability_candidates, has_action_capability


def _notify(recipient, *, key: str, title: str, message: str, link: str, severity=NotificationSeverity.INFO):
    if recipient is None:
        return None
    notification, created = Notification.objects.get_or_create(
        dedup_key=key,
        defaults={
            "recipient": recipient,
            "title": title,
            "message": message,
            "link": link,
            "severity": severity,
        },
    )
    if created:
        BackgroundJob.enqueue(
            "notification.email",
            {"notification_id": str(notification.pk)},
            unique_key=f"email:{key}",
        )
    return notification


def _program_reviewers(program):
    scope = Q(role_assignments__unit__isnull=True)
    if program.unit_id:
        scope |= Q(role_assignments__unit_id=program.unit_id)
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(
            role_assignments__role__active=True,
            role_assignments__role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"
            ),
        )
        .filter(scope)
        .distinct()
    )


def _without_effective_exceptions(queryset, on_date: date):
    effective_exception = ControlException.objects.filter(
        program_control_id=OuterRef("pk"),
        status=ExceptionStatus.APPROVED,
        valid_until__gte=on_date,
        program_control__classification=RequirementClass.DSR,
    )
    return queryset.annotate(has_effective_exception=Exists(effective_exception)).filter(
        has_effective_exception=False
    )


def assessment_snapshot(
    item: ProgramControl,
    *,
    executor=None,
    reviewer=None,
    starts_on: date | None = None,
    due_date: date | None = None,
) -> dict:
    return {
        "catalog_version": item.baseline.release.version,
        "baseline_id": str(item.baseline_id),
        "baseline_revision": item.baseline.revision,
        "baseline_hash": item.baseline.snapshot_hash,
        "control_id": str(item.control_id),
        "control_code": item.control.code,
        "control_title": item.control.title,
        "control_description": item.control.description,
        "control_question": item.control.question,
        "control_weight": item.control.weight,
        "maturity_criteria": item.control.maturity_criteria,
        "classification": item.classification,
        "origins": item.origins,
        "execution_mode": item.execution_mode,
        "target_maturity": item.target_maturity,
        "cadence": item.cadence,
        "implementation_guidance": item.implementation_guidance,
        "executor_id": str(getattr(executor, "pk", "") or item.owner_id or ""),
        "reviewer_id": str(getattr(reviewer, "pk", "") or ""),
        "starts_on": starts_on.isoformat() if starts_on else "",
        "due_date": due_date.isoformat() if due_date else "",
    }


@transaction.atomic
def start_campaign(
    *,
    program,
    name: str,
    starts_on: date,
    due_date: date,
    actor,
    controls=None,
    reviewer=None,
) -> AssessmentCampaign:
    program = (
        ComplianceProgram.objects.select_for_update(of=("self",))
        .select_related("current_baseline")
        .get(pk=program.pk)
    )
    if not can_manage_program(actor, program, action="create"):
        raise ValidationError("O usuário não pode iniciar campanhas neste escopo.")
    if program.status == "ARCHIVED":
        raise ValidationError("Programas arquivados não recebem novas campanhas.")
    baseline = program.current_baseline
    if not baseline or baseline.state != BaselineState.ACTIVE:
        raise ValidationError("O programa precisa possuir uma linha de base ativa.")
    if due_date < starts_on:
        raise ValidationError("O prazo deve ser posterior ao início.")
    from governance.services.pdca import require_baseline

    require_baseline(baseline, on_date=starts_on)
    queryset = baseline.controls.select_related("control", "owner").filter(owner__isnull=False)
    queryset = _without_effective_exceptions(queryset, starts_on)
    if program.unit_id:
        queryset = queryset.filter(execution_mode=ExecutionMode.LOCAL)
    if controls is not None:
        selected_ids = {item.pk for item in controls}
        eligible_ids = set(queryset.filter(pk__in=selected_ids).values_list("pk", flat=True))
        if eligible_ids != selected_ids:
            raise ValidationError(
                "Todos os controles selecionados devem estar disponíveis para execução nesta campanha."
            )
        queryset = queryset.filter(pk__in=selected_ids)
    items = list(queryset)
    if not items:
        raise ValidationError("Nenhum controle local foi selecionado para a campanha.")
    for item in items:
        if not item.tests.filter(active=True, approved_revision__state="APPROVED").exists():
            raise ValidationError(
                f"O controle {item.control.code} exige pelo menos um procedimento de teste aprovado."
            )
    if reviewer and (not reviewer.is_active or not can_review_program(reviewer, program)):
        raise ValidationError("O revisor deve possuir papel de Gestor de conformidade no escopo do programa.")
    if reviewer and any(item.owner_id == reviewer.pk for item in items):
        raise ValidationError("O revisor não pode ser executor de um controle da campanha.")
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name=name,
        starts_on=starts_on,
        due_date=due_date,
        status=CampaignStatus.ACTIVE,
        created_by=actor,
    )
    for item in items:
        assessment = ControlAssessment.objects.create(
            campaign=campaign,
            program_control=item,
            executor=item.owner,
            reviewer=reviewer,
            due_date=due_date,
            snapshot=assessment_snapshot(
                item,
                executor=item.owner,
                reviewer=reviewer,
                starts_on=starts_on,
                due_date=due_date,
            ),
        )
        for test in item.tests.filter(active=True, approved_revision__state="APPROVED"):
            TestExecution.objects.create(
                assessment=assessment,
                test=test,
                revision=test.approved_revision,
                test_snapshot=test_snapshot(test),
            )
        _notify(
            item.owner,
            key=f"compliance-assigned:{assessment.pk}",
            title=f"Avaliação atribuída: {item.control.code}",
            message=f"A campanha {campaign.name} vence em {due_date:%d/%m/%Y}.",
            link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
        )
    return campaign


@transaction.atomic
def cancel_campaign(
    campaign: AssessmentCampaign,
    actor,
    *,
    reason: str,
) -> AssessmentCampaign:
    campaign = (
        AssessmentCampaign.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=campaign.pk)
    )
    if not can_manage_program(actor, campaign.program, action="delete"):
        raise ValidationError("O usuário não pode cancelar esta campanha.")
    if campaign.status not in {CampaignStatus.DRAFT, CampaignStatus.ACTIVE}:
        raise ValidationError("Somente campanhas abertas podem ser canceladas.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo do cancelamento.")
    campaign.status = CampaignStatus.CANCELLED
    campaign.cancelled_by = actor
    campaign.cancelled_at = timezone.now()
    campaign.cancellation_reason = reason
    campaign.save(
        update_fields=[
            "status",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
            "updated_at",
        ]
    )
    AuditEvent.append(
        action="COMPLIANCE_CAMPAIGN_CANCELLED",
        object_type="compliance.assessmentcampaign",
        object_id=str(campaign.pk),
        actor=actor,
        after={"status": CampaignStatus.CANCELLED, "reason": reason},
    )
    return campaign


@transaction.atomic
def add_assessment_test(assessment: ControlAssessment, actor, test_id) -> TestExecution:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program")
        .get(pk=assessment.pk)
    )
    if assessment.executor_id != actor.pk and not can_manage_program(
        actor,
        assessment.campaign.program,
        action="create",
    ):
        raise ValidationError("Somente o executor ou gestor do programa pode adicionar testes.")
    if assessment.campaign.status != CampaignStatus.ACTIVE or assessment.state not in {
        AssessmentState.DRAFT,
        AssessmentState.IN_PROGRESS,
        AssessmentState.RETURNED,
    }:
        raise ValidationError("A avaliação não está disponível para adicionar testes.")
    if assessment.executor_id == actor.pk and not can_execute_assessment(actor, assessment):
        raise ValidationError("O executor não possui permissão para executar a avaliação neste escopo.")
    test = ControlTest.objects.filter(
        pk=test_id,
        program_control_id=assessment.program_control_id,
        active=True,
    ).first()
    if test is None:
        raise ValidationError("Selecione um teste ativo do controle desta avaliação.")
    if assessment.test_runs.filter(test=test).exists():
        raise ValidationError("Este teste já foi adicionado à avaliação.")
    return TestExecution.objects.create(
        assessment=assessment,
        test=test,
        revision=test.approved_revision,
        test_snapshot=test_snapshot(test),
    )


def assessment_submission_issues(assessment: ControlAssessment) -> list[str]:
    issues = []
    if not assessment.test_runs.exists():
        issues.append("Adicione pelo menos um teste e registre seu resultado antes de submeter a avaliação.")
    if assessment.result not in ConformityResult.values or assessment.actual_maturity is None:
        issues.append("Informe o resultado geral e a maturidade atual.")
    if (
        assessment.result in {ConformityResult.CONFORMS, ConformityResult.PARTIAL}
        and not assessment.evidence.exists()
    ):
        issues.append("Resultado conforme ou parcial exige ao menos uma evidência.")
    if assessment.result == ConformityResult.NOT_APPLICABLE and not assessment.justification.strip():
        issues.append("Resultado não aplicável exige justificativa.")
    if assessment.test_runs.filter(Q(result="") | Q(result__isnull=True)).exists():
        issues.append("Registre o resultado de todos os testes antes de submeter.")
    if (
        assessment.result == ConformityResult.CONFORMS
        and assessment.test_runs.exclude(result=TestResult.PASS).exists()
    ):
        issues.append("Resultado conforme exige que todos os testes tenham passado.")

    if (
        assessment.test_runs.exclude(result__in=TestResult.values)
        .exclude(Q(result="") | Q(result__isnull=True))
        .exists()
    ):
        issues.append("Selecione Passar ou Falhar para todos os testes antes de submeter.")
    if assessment.test_runs.filter(result=TestResult.FAIL).exists() and not assessment.risks.exists():
        issues.append("Há teste com falha. Vincule um ou mais riscos existentes ou novos antes de submeter.")
    return issues


def validate_assessment_result(assessment: ControlAssessment) -> None:
    issues = assessment_submission_issues(assessment)
    if issues:
        raise ValidationError(issues)


@transaction.atomic
def submit_assessment(assessment: ControlAssessment, actor) -> ControlAssessment:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "executor", "reviewer", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError("A campanha não está em execução.")
    if assessment.executor_id != actor.pk:
        raise ValidationError("Somente o executor designado pode submeter a avaliação.")
    if not can_execute_assessment(actor, assessment):
        raise ValidationError("O executor não possui permissão para executar a avaliação neste escopo.")
    if assessment.state not in {AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED}:
        raise ValidationError("A avaliação não está disponível para submissão.")
    validate_assessment_result(assessment)
    assessment.state = AssessmentState.SUBMITTED
    assessment.submitted_by = actor
    assessment.submitted_at = timezone.now()
    assessment.review_notes = ""
    assessment.save(update_fields=["state", "submitted_by", "submitted_at", "review_notes", "updated_at"])
    reviewers = (
        [assessment.reviewer] if assessment.reviewer_id else _program_reviewers(assessment.campaign.program)
    )
    for reviewer in reviewers:
        _notify(
            reviewer,
            key=(f"compliance-submitted:{assessment.pk}:{assessment.submitted_at.isoformat()}:{reviewer.pk}"),
            title=f"Avaliação submetida: {assessment.program_control.control.code}",
            message=f"{actor.get_username()} submeteu a avaliação para revisão.",
            link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
        )
    return assessment


@transaction.atomic
def return_assessment(assessment: ControlAssessment, actor, notes: str) -> ControlAssessment:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "executor", "reviewer", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError("A campanha não está em execução.")
    if assessment.state != AssessmentState.SUBMITTED:
        raise ValidationError("Somente avaliação submetida pode ser devolvida.")
    if actor.pk == assessment.executor_id:
        raise ValidationError("O executor não pode revisar a própria avaliação.")
    if not can_review_program(
        actor,
        assessment.campaign.program,
        action="review",
    ):
        raise ValidationError("O usuário não pode revisar avaliações neste escopo.")
    if assessment.reviewer_id and assessment.reviewer_id != actor.pk:
        raise ValidationError("A avaliação está atribuída a outro revisor.")
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "review",
        unit_id=str(assessment.campaign.program.unit_id or ""),
    ):
        raise ValidationError("O usuário não possui permissão para revisar avaliações neste escopo.")
    if not notes.strip():
        raise ValidationError("Informe o motivo da devolução.")
    assessment.state = AssessmentState.RETURNED
    assessment.review_notes = notes
    assessment.save(update_fields=["state", "review_notes", "updated_at"])
    _notify(
        assessment.executor,
        key=f"compliance-returned:{assessment.pk}:{assessment.updated_at.isoformat()}",
        title=f"Avaliação devolvida: {assessment.program_control.control.code}",
        message=notes,
        link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
        severity=NotificationSeverity.WARNING,
    )
    return assessment


@transaction.atomic
def approve_assessment(
    assessment: ControlAssessment,
    actor,
    notes: str = "",
    *,
    finding_details=None,
    action_details=None,
) -> ControlAssessment:
    from compliance.permissions import can_coordinate_findings
    from compliance.services.findings import create_finding_action

    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "executor", "reviewer", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError("A campanha não está em execução.")
    if assessment.state != AssessmentState.SUBMITTED:
        raise ValidationError("Somente avaliação submetida pode ser aprovada.")
    if actor.pk == assessment.executor_id:
        raise ValidationError("O executor não pode aprovar a própria avaliação.")
    if not can_review_program(
        actor,
        assessment.campaign.program,
        action="approve",
    ):
        raise ValidationError("O usuário não pode revisar avaliações neste escopo.")
    if assessment.reviewer_id and assessment.reviewer_id != actor.pk:
        raise ValidationError("A avaliação está atribuída a outro revisor.")
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "approve",
        unit_id=str(assessment.campaign.program.unit_id or ""),
    ):
        raise ValidationError("O usuário não possui permissão para aprovar avaliações neste escopo.")
    has_finding = (
        assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
        or assessment.test_runs.filter(result=TestResult.FAIL).exists()
    )
    if finding_details or action_details:
        if not has_finding or not can_coordinate_findings(
            actor,
            assessment.campaign.program,
            action="create",
        ):
            raise ValidationError(
                "O encaminhamento exige permissão para coordenar achados e uma avaliação com deficiência."
            )
        if finding_details and set(finding_details) - {"severity", "remediation_due_date"}:
            raise ValidationError("Campos inválidos para encaminhar o achado.")
    now = timezone.now()
    validate_assessment_result(assessment)
    assessment.state = AssessmentState.APPROVED
    assessment.approved_by = actor
    assessment.approved_at = now
    assessment.review_notes = notes
    assessment.save(update_fields=["state", "approved_by", "approved_at", "review_notes", "updated_at"])
    if has_finding:
        finding, created = ComplianceFinding.objects.get_or_create(
            assessment=assessment,
            defaults={
                "program": assessment.campaign.program,
                "title": f"{assessment.program_control.control.code} — {assessment.get_result_display()}",
                "description": assessment.justification or assessment.program_control.control.title,
                "owner": assessment.program_control.owner,
            },
        )
        from compliance.services.dispositions import create_pending

        create_pending(finding, actor)
        finding.risks.set(assessment.risks.all())
        from governance.services.institutional_risks import institutionalize

        for linked_risk in assessment.risks.all():
            institutionalize(linked_risk, actor, finding=finding)
        if finding.risks.exists():
            finding.risk_disposition = RiskDisposition.LINKED
            finding.save(update_fields=["risk_disposition", "updated_at"])
        if finding_details:
            for field, value in finding_details.items():
                setattr(finding, field, value)
            finding.full_clean()
            finding.save()
        if action_details:
            create_finding_action(finding=finding, actor=actor, **action_details)
        if created:
            _notify(
                finding.owner,
                key=f"compliance-finding-assigned:{finding.pk}:{finding.owner_id}",
                title=f"Achado do controle {assessment.program_control.control.code}",
                message="Como Dono do controle, tome ciência do achado e providencie sua solução.",
                link=f"/gestao/conformidade/achados/{finding.pk}/",
                severity=NotificationSeverity.WARNING,
            )
    item = assessment.program_control
    item.next_due = next_due_date(item.cadence, assessment.approved_at.date())
    item.save(update_fields=["next_due", "updated_at"])
    if not assessment.campaign.assessments.exclude(state=AssessmentState.APPROVED).exists():
        assessment.campaign.status = CampaignStatus.COMPLETED
        assessment.campaign.completed_at = now
        assessment.campaign.save(update_fields=["status", "completed_at", "updated_at"])
    _notify(
        assessment.executor,
        key=f"compliance-approved:{assessment.pk}",
        title=f"Avaliação aprovada: {assessment.program_control.control.code}",
        message="O resultado foi aprovado e tornou-se imutável.",
        link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
    )
    return assessment


def next_due_date(cadence: str, current: date) -> date | None:
    months = {
        ControlCadence.MONTHLY: 1,
        ControlCadence.QUARTERLY: 3,
        ControlCadence.SEMIANNUAL: 6,
        ControlCadence.ANNUAL: 12,
    }.get(cadence)
    if months is None:
        return None
    month_index = current.month - 1 + months
    year = current.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(current.day, calendar.monthrange(year, month)[1]))


def inherited_result(item: ProgramControl):
    if (
        not item.inherited
        or item.execution_mode != ExecutionMode.CENTRAL
        or not item.baseline.parent_revision_id
    ):
        return None
    if any(exception.effective for exception in item.exceptions.all()):
        return None
    return (
        ControlAssessment.objects.filter(
            program_control__baseline=item.baseline.parent_revision,
            program_control__control=item.control,
            state=AssessmentState.APPROVED,
        )
        .order_by("-approved_at")
        .first()
    )


@transaction.atomic
def decide_exception(
    exception: ControlException, actor, *, approve: bool, notes: str = ""
) -> ControlException:
    exception = (
        ControlException.objects.select_for_update(of=("self",))
        .select_related("requested_by", "program_control__baseline__program")
        .get(pk=exception.pk)
    )
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "approve",
        unit_id="",
    ):
        raise ValidationError("Somente outro Gestor de governança global pode decidir a exceção.")
    if exception.status != ExceptionStatus.REQUESTED:
        raise ValidationError("A exceção já foi decidida.")
    if actor.pk == exception.requested_by_id:
        raise ValidationError("O solicitante não pode decidir a própria exceção.")
    if approve and exception.program_control.classification == RequirementClass.MCR:
        raise ValidationError("Uma exceção não pode suspender a avaliação de MCR.")
    if approve and exception.valid_until < timezone.localdate():
        raise ValidationError("A validade da exceção já terminou; registre uma nova solicitação.")
    exception.status = ExceptionStatus.APPROVED if approve else ExceptionStatus.REJECTED
    exception.decided_by = actor
    exception.decided_at = timezone.now()
    exception.decision_notes = notes
    exception.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated_at"])
    _notify(
        exception.requested_by,
        key=f"compliance-exception:{exception.pk}:{exception.status}",
        title=f"Exceção {exception.get_status_display().lower()}",
        message=notes or f"A solicitação foi {exception.get_status_display().lower()}.",
        link=f"/gestao/conformidade/programas/{exception.program_control.baseline.program_id}/",
    )
    return exception


@transaction.atomic
def schedule_compliance_work() -> dict:
    today = timezone.localdate()
    created = 0
    expiring = list(
        ControlException.objects.select_related("requested_by", "program_control__control").filter(
            status=ExceptionStatus.APPROVED, valid_until__lt=today
        )
    )
    expired = 0
    for exception in expiring:
        exception.status = ExceptionStatus.EXPIRED
        exception.save(update_fields=["status", "updated_at"])
        expired += 1
        _notify(
            exception.requested_by,
            key=f"compliance-exception-expired:{exception.pk}",
            title=f"Exceção expirada: {exception.program_control.control.code}",
            message="O controle voltou a exigir avaliação.",
            link="/gestao/conformidade/avaliacoes/",
            severity=NotificationSeverity.WARNING,
        )
    open_diligence_statuses = {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }
    for diligence in ExternalAuditDiligence.objects.select_related("owner", "engagement__program").filter(
        status__in=open_diligence_statuses
    ):
        days = (diligence.response_due_date - today).days
        if days not in {7, 3, 1, 0} and days >= 0:
            continue
        overdue = days < 0
        _notify(
            diligence.owner,
            key=f"external-audit-diligence-due:{diligence.pk}:{today.isoformat()}",
            title=("Diligência atrasada" if overdue else "Prazo de diligência próximo")
            + f": {diligence.reference}",
            message=(
                f"O prazo venceu em {diligence.response_due_date:%d/%m/%Y}."
                if overdue
                else f"A resposta vence em {diligence.response_due_date:%d/%m/%Y}."
            ),
            link=f"/gestao/conformidade/diligencias/{diligence.pk}/",
            severity=NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING,
        )
        if overdue:
            for reviewer in _program_reviewers(diligence.engagement.program):
                _notify(
                    reviewer,
                    key=(
                        "external-audit-diligence-escalation:"
                        f"{diligence.pk}:{today.isoformat()}:{reviewer.pk}"
                    ),
                    title=f"Escalonamento de diligência atrasada: {diligence.reference}",
                    message=f"O prazo venceu em {diligence.response_due_date:%d/%m/%Y}.",
                    link=f"/gestao/conformidade/diligencias/{diligence.pk}/",
                    severity=NotificationSeverity.CRITICAL,
                )
    response_findings = (
        ComplianceFinding.objects.select_related("owner", "external_report")
        .filter(
            external_report__isnull=False,
            response_due_date__isnull=False,
            owner__isnull=False,
        )
        .exclude(responses__status=FindingResponseStatus.SENT)
        .distinct()
    )
    for finding in response_findings:
        days = (finding.response_due_date - today).days
        if days not in {7, 3, 1, 0} and days >= 0:
            continue
        overdue = days < 0
        _notify(
            finding.owner,
            key=f"compliance-finding-response:{finding.pk}:{today.isoformat()}",
            title=("Resposta atrasada" if overdue else "Prazo de resposta próximo")
            + f": {finding.source_label}",
            message=(
                f"O prazo de resposta venceu em {finding.response_due_date:%d/%m/%Y}."
                if overdue
                else f"A resposta vence em {finding.response_due_date:%d/%m/%Y}."
            ),
            link=f"/gestao/conformidade/achados/{finding.pk}/",
            severity=NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING,
        )
        if overdue:
            for reviewer in _program_reviewers(finding.program):
                _notify(
                    reviewer,
                    key=f"compliance-finding-response-escalation:{finding.pk}:{today.isoformat()}:{reviewer.pk}",
                    title=f"Escalonamento de resposta atrasada: {finding.source_label}",
                    message=f"O prazo de resposta venceu em {finding.response_due_date:%d/%m/%Y}.",
                    link=f"/gestao/conformidade/achados/{finding.pk}/",
                    severity=NotificationSeverity.CRITICAL,
                )
    for action in FindingAction.objects.select_related(
        "owner", "finding__external_report", "finding__assessment__program_control__control"
    ).exclude(status=FindingActionStatus.COMPLETED):
        days = (action.due_date - today).days
        if days not in {7, 3, 1, 0} and days >= 0:
            continue
        _notify(
            action.owner,
            key=f"compliance-finding-action:{action.pk}:{today.isoformat()}",
            title=("Providência atrasada" if days < 0 else "Prazo de providência próximo")
            + f": {action.finding.source_label}",
            message=(
                f"A providência {action.title} venceu em {action.due_date:%d/%m/%Y}."
                if days < 0
                else f"A providência {action.title} vence em {action.due_date:%d/%m/%Y}."
            ),
            link=f"/gestao/conformidade/achados/{action.finding_id}/",
            severity=NotificationSeverity.CRITICAL if days < 0 else NotificationSeverity.WARNING,
        )
    due_items = (
        ProgramControl.objects.select_for_update(of=("self",))
        .select_related("baseline__program", "control", "owner")
        .filter(
            baseline__state=BaselineState.ACTIVE,
            baseline__program__status=ProgramStatus.ACTIVE,
            next_due__lte=today,
            owner__isnull=False,
        )
        .filter(Q(baseline__program__unit__isnull=True) | Q(execution_mode=ExecutionMode.LOCAL))
    )
    due_items = _without_effective_exceptions(due_items, today)
    recurrence_name = f"Recorrência {today:%d/%m/%Y}"
    cancelled_recurrences = set(
        AssessmentCampaign.objects.filter(
            name=recurrence_name,
            starts_on=today,
            due_date=today,
            status=CampaignStatus.CANCELLED,
        ).values_list("program_id", "baseline_id")
    )
    planning_coverage = {}
    for item in due_items:
        if (item.baseline.program_id, item.baseline_id) in cancelled_recurrences:
            continue
        open_assessments = ControlAssessment.objects.filter(
            campaign__program=item.baseline.program,
            campaign__status=CampaignStatus.ACTIVE,
            program_control__control=item.control,
        ).exclude(state=AssessmentState.APPROVED)
        if open_assessments.exists():
            for assessment in open_assessments.filter(due_date__lt=today):
                _notify(
                    assessment.executor,
                    key=f"compliance-overdue:{assessment.pk}:{today.isoformat()}",
                    title=f"Avaliação atrasada: {item.control.code}",
                    message=f"O prazo venceu em {assessment.due_date:%d/%m/%Y}.",
                    link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
                    severity=NotificationSeverity.CRITICAL,
                )
            continue
        from governance.services.pdca import require_baseline

        if item.baseline_id not in planning_coverage:
            try:
                require_baseline(item.baseline, on_date=today)
                planning_coverage[item.baseline_id] = ""
            except ValidationError as exc:
                planning_coverage[item.baseline_id] = " ".join(exc.messages)
        if planning_coverage[item.baseline_id]:
            _notify(
                item.owner,
                key=f"compliance-planning-required:{item.baseline_id}:{today}:{item.owner_id}",
                title="Avaliação interna depende de planejamento",
                message=planning_coverage[item.baseline_id],
                link="/gestao/governanca/planejamento/",
                severity=NotificationSeverity.WARNING,
            )
            continue
        if not item.tests.filter(active=True, approved_revision__state="APPROVED").exists():
            _notify(
                item.owner,
                key=f"procedure-required:{item.pk}:{today}",
                title="Preparar procedimento de teste",
                message="A recorrência exige pelo menos um procedimento aprovado.",
                link=f"/gestao/conformidade/baselines/{item.baseline_id}/",
            )
            continue
        campaign, _ = AssessmentCampaign.objects.get_or_create(
            program=item.baseline.program,
            baseline=item.baseline,
            name=recurrence_name,
            starts_on=today,
            due_date=today,
            status=CampaignStatus.ACTIVE,
            defaults={"created_by": item.owner},
        )
        assessment, was_created = ControlAssessment.objects.get_or_create(
            campaign=campaign,
            program_control=item,
            defaults={
                "executor": item.owner,
                "due_date": today,
                "snapshot": assessment_snapshot(
                    item,
                    executor=item.owner,
                    starts_on=today,
                    due_date=today,
                ),
            },
        )
        if was_created:
            for test in item.tests.filter(active=True, approved_revision__state="APPROVED"):
                TestExecution.objects.create(
                    assessment=assessment,
                    test=test,
                    revision=test.approved_revision,
                    test_snapshot=test_snapshot(test),
                )
            _notify(
                item.owner,
                key=f"compliance-due:{assessment.pk}",
                title=f"Avaliação vencendo: {item.control.code}",
                message="A avaliação recorrente está disponível para execução.",
                link=f"/gestao/conformidade/avaliacoes/{assessment.pk}/",
                severity=NotificationSeverity.WARNING,
            )
            created += 1
    return {"created": created, "expired_exceptions": expired, "date": today.isoformat()}
