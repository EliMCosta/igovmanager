from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    DeadlineExtensionStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineExtension,
    FindingDeadlineKind,
    FindingResponse,
    FindingResponseStatus,
    FindingSeverity,
    FindingStatus,
    RiskDisposition,
)
from compliance.permissions import (
    can_coordinate_findings,
    can_create_finding_action,
    can_handle_finding_action,
    can_register_external_report,
    can_review_program,
)
from compliance.services.evidence import inspect_evidence_file
from core.models import BackgroundJob, Notification, NotificationSeverity


def _notify_assignment(*, recipient, key: str, title: str, message: str, link: str) -> None:
    if recipient is None:
        return
    notification, created = Notification.objects.get_or_create(
        dedup_key=key,
        defaults={
            "recipient": recipient,
            "title": title,
            "message": message,
            "link": link,
            "severity": NotificationSeverity.WARNING,
        },
    )
    if created:
        BackgroundJob.enqueue(
            "notification.email",
            {"notification_id": str(notification.pk)},
            unique_key=f"email:{key}",
        )


@transaction.atomic
def create_external_audit_report(
    *,
    engagement: ExternalAuditEngagement,
    actor,
    reference: str,
    title: str,
    issued_on,
    received_on,
    response_due_date,
    upload,
    notes: str = "",
) -> ExternalAuditReport:
    engagement = (
        ExternalAuditEngagement.objects.select_for_update()
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_register_external_report(actor, engagement.program):
        raise ValidationError("Somente a 2ª linha pode registrar relatórios de auditoria externa.")
    if engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError("A auditoria externa está encerrada.")
    if upload is None:
        raise ValidationError("Anexe o relatório original.")
    original_name, size, mime_type, digest = inspect_evidence_file(upload)
    report = ExternalAuditReport(
        engagement=engagement,
        program=engagement.program,
        reference=reference.strip(),
        title=title.strip(),
        issuer=engagement.audit_firm,
        issued_on=issued_on,
        received_on=received_on,
        response_due_date=response_due_date,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        notes=notes.strip(),
        registered_by=actor,
    )
    report.full_clean()
    report.save()
    if engagement.status != ExternalAuditEngagementStatus.REPORT_RECEIVED:
        engagement.status = ExternalAuditEngagementStatus.REPORT_RECEIVED
        engagement.save(update_fields=["status", "updated_at"])
    return report


@transaction.atomic
def create_external_finding(
    *,
    report: ExternalAuditReport,
    actor,
    reference: str,
    title: str,
    description: str,
    recommendation: str = "",
    severity: str = FindingSeverity.UNTRIAGED,
    owner=None,
    response_due_date=None,
    remediation_due_date=None,
) -> ComplianceFinding:
    report = (
        ExternalAuditReport.objects.select_for_update()
        .select_related("engagement", "program")
        .get(pk=report.pk)
    )
    if not can_register_external_report(actor, report.program):
        raise ValidationError("Somente a 2ª linha pode registrar achados de auditoria externa.")
    if report.engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError("A auditoria externa está encerrada.")
    finding = ComplianceFinding(
        program=report.program,
        external_report=report,
        reference=reference.strip(),
        title=title.strip(),
        description=description.strip(),
        recommendation=recommendation.strip(),
        severity=severity,
        owner=owner,
        response_due_date=response_due_date or report.response_due_date,
        remediation_due_date=remediation_due_date,
    )
    finding.full_clean()
    finding.save()
    _notify_assignment(
        recipient=finding.owner,
        key=f"compliance-external-finding-assigned:{finding.pk}:{finding.owner_id}",
        title=f"Achado externo atribuído: {finding.reference}",
        message=(
            f"Prepare a resposta até {finding.response_due_date:%d/%m/%Y} e registre as providências cabíveis."
        ),
        link=f"/gestao/conformidade/achados/{finding.pk}/",
    )
    return finding


@transaction.atomic
def create_finding_action(
    *,
    finding: ComplianceFinding,
    actor,
    title: str,
    description: str,
    owner,
    due_date,
) -> FindingAction:
    finding = ComplianceFinding.objects.select_for_update().select_related("program").get(pk=finding.pk)
    if not can_create_finding_action(actor, finding):
        raise ValidationError("O usuário não pode cadastrar providências para este achado.")
    if finding.status not in {FindingStatus.OPEN, FindingStatus.REMEDIATING}:
        raise ValidationError("Providências só podem ser incluídas antes da validação da conclusão.")
    action = FindingAction(
        finding=finding,
        title=title.strip(),
        description=description.strip(),
        owner=owner,
        due_date=due_date,
    )
    action.full_clean()
    action.save()
    _notify_assignment(
        recipient=action.owner,
        key=f"compliance-finding-action-assigned:{action.pk}:{action.owner_id}",
        title=f"Providência atribuída: {action.title}",
        message=f"A providência deve ser concluída até {action.due_date:%d/%m/%Y}.",
        link=f"/gestao/conformidade/achados/{finding.pk}/",
    )
    return action


@transaction.atomic
def transition_finding_action(
    action: FindingAction,
    actor,
    target: str,
    *,
    completion_notes: str = "",
) -> FindingAction:
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program", "finding__owner", "owner")
        .get(pk=action.pk)
    )
    if not can_handle_finding_action(actor, action):
        raise ValidationError("Somente o responsável ou a coordenação pode atualizar a providência.")
    allowed = {
        FindingActionStatus.OPEN: {FindingActionStatus.IN_PROGRESS, FindingActionStatus.COMPLETED},
        FindingActionStatus.IN_PROGRESS: {FindingActionStatus.COMPLETED},
    }
    if target not in allowed.get(action.status, set()):
        raise ValidationError("Transição de providência inválida.")
    if target == FindingActionStatus.COMPLETED:
        if not completion_notes.strip():
            raise ValidationError("Registre a conclusão da providência.")
        if not action.evidence.exists():
            raise ValidationError("Anexe ao menos uma evidência antes de concluir a providência.")
        action.completion_notes = completion_notes.strip()
        action.completed_by = actor
        action.completed_at = timezone.now()
    action.status = target
    action.save()
    return action


@transaction.atomic
def submit_finding_response(
    finding: ComplianceFinding, actor, *, response_text: str
) -> FindingResponse:
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner", "external_report")
        .get(pk=finding.pk)
    )
    if not finding.external_report_id:
        raise ValidationError("Somente achados externos exigem resposta formal à auditoria.")
    if finding.status == FindingStatus.CLOSED:
        raise ValidationError("Achados encerrados não aceitam novas respostas.")
    if actor.pk != finding.owner_id and not can_coordinate_findings(actor, finding.program):
        raise ValidationError("O usuário não pode preparar a resposta deste achado.")
    if not response_text.strip():
        raise ValidationError("Informe a resposta da administração.")
    if finding.responses.filter(
        status__in={FindingResponseStatus.SUBMITTED, FindingResponseStatus.APPROVED}
    ).exists():
        raise ValidationError("Já existe uma resposta em revisão ou aprovada para este achado.")
    if finding.responses.filter(status=FindingResponseStatus.SENT).exists():
        raise ValidationError("A resposta formal já foi enviada para este achado.")
    revision = (finding.responses.aggregate(value=Max("revision"))["value"] or 0) + 1
    return FindingResponse.objects.create(
        finding=finding,
        revision=revision,
        response_text=response_text.strip(),
        status=FindingResponseStatus.SUBMITTED,
        prepared_by=actor,
    )


@transaction.atomic
def review_finding_response(
    response: FindingResponse,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> FindingResponse:
    response = (
        FindingResponse.objects.select_for_update(of=("self", "finding"))
        .select_related("finding__program", "finding__owner", "prepared_by")
        .get(pk=response.pk)
    )
    if not can_review_program(actor, response.finding.program):
        raise ValidationError("Somente a 2ª linha pode revisar a resposta.")
    if response.finding.status == FindingStatus.CLOSED:
        raise ValidationError("Achados encerrados não aceitam revisão de respostas.")
    if actor.pk == response.prepared_by_id:
        raise ValidationError("Quem preparou a resposta não pode aprová-la.")
    if response.status != FindingResponseStatus.SUBMITTED:
        raise ValidationError("Somente respostas submetidas podem ser revisadas.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da devolução.")
    response.status = FindingResponseStatus.APPROVED if approve else FindingResponseStatus.REJECTED
    response.review_notes = notes.strip()
    response.reviewed_by = actor
    response.reviewed_at = timezone.now()
    response.save()
    return response


@transaction.atomic
def send_finding_response(
    response: FindingResponse, actor, *, delivery_reference: str
) -> FindingResponse:
    response = (
        FindingResponse.objects.select_for_update(of=("self", "finding"))
        .select_related("finding__program")
        .get(pk=response.pk)
    )
    if not can_review_program(actor, response.finding.program):
        raise ValidationError("Somente a 2ª linha pode registrar o envio da resposta.")
    if response.finding.status == FindingStatus.CLOSED:
        raise ValidationError("Achados encerrados não aceitam envio de respostas.")
    if response.status != FindingResponseStatus.APPROVED:
        raise ValidationError("Somente respostas aprovadas podem ser enviadas.")
    if response.finding.deadline_extensions.filter(
        kind=FindingDeadlineKind.RESPONSE,
        status=DeadlineExtensionStatus.REQUESTED,
    ).exists():
        raise ValidationError("Decida a prorrogação pendente antes de enviar a resposta.")
    if not delivery_reference.strip():
        raise ValidationError("Informe o protocolo, mensagem ou referência de envio.")
    response.status = FindingResponseStatus.SENT
    response.sent_by = actor
    response.sent_at = timezone.now()
    response.delivery_reference = delivery_reference.strip()
    response.save()
    return response


def _validate_deadline_extension_allowed(finding: ComplianceFinding, kind: str) -> None:
    if finding.status == FindingStatus.CLOSED:
        raise ValidationError("Achados encerrados não podem ter prazos prorrogados.")
    if (
        kind == FindingDeadlineKind.REMEDIATION
        and finding.status == FindingStatus.INTERNALLY_COMPLETED
    ):
        raise ValidationError(
            "O prazo das providências não pode ser prorrogado após a conclusão interna."
        )
    if kind == FindingDeadlineKind.RESPONSE and finding.responses.filter(
        status=FindingResponseStatus.SENT
    ).exists():
        raise ValidationError("O prazo de resposta não pode ser prorrogado após o envio.")


@transaction.atomic
def request_deadline_extension(
    finding: ComplianceFinding,
    actor,
    *,
    kind: str,
    requested_due_date,
    justification: str,
) -> FindingDeadlineExtension:
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner")
        .get(pk=finding.pk)
    )
    if actor.pk != finding.owner_id and not can_coordinate_findings(actor, finding.program):
        raise ValidationError("Somente o responsável ou a coordenação pode solicitar prorrogação.")
    if kind == FindingDeadlineKind.RESPONSE:
        if not finding.external_report_id:
            raise ValidationError("Prazo de resposta só se aplica a achado de relatório externo.")
        current_due_date = finding.response_due_date
    elif kind == FindingDeadlineKind.REMEDIATION:
        current_due_date = finding.remediation_due_date
    else:
        raise ValidationError("Tipo de prazo inválido.")
    _validate_deadline_extension_allowed(finding, kind)
    if not current_due_date:
        raise ValidationError("Defina o prazo inicial antes de solicitar prorrogação.")
    extension = FindingDeadlineExtension(
        finding=finding,
        kind=kind,
        previous_due_date=current_due_date,
        requested_due_date=requested_due_date,
        justification=justification.strip(),
        requested_by=actor,
    )
    extension.full_clean()
    extension.save()
    return extension


@transaction.atomic
def decide_deadline_extension(
    extension: FindingDeadlineExtension,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> FindingDeadlineExtension:
    extension = (
        FindingDeadlineExtension.objects.select_for_update(of=("self", "finding"))
        .select_related("finding__program", "requested_by")
        .get(pk=extension.pk)
    )
    if extension.status != DeadlineExtensionStatus.REQUESTED:
        raise ValidationError("A solicitação de prorrogação já foi decidida.")
    if not can_review_program(actor, extension.finding.program):
        raise ValidationError("Somente a 2ª linha pode decidir a prorrogação.")
    if actor.pk == extension.requested_by_id:
        raise ValidationError("O solicitante não pode decidir a própria prorrogação.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da rejeição.")
    if approve:
        _validate_deadline_extension_allowed(extension.finding, extension.kind)
    field = (
        "response_due_date"
        if extension.kind == FindingDeadlineKind.RESPONSE
        else "remediation_due_date"
    )
    current_due_date = getattr(extension.finding, field)
    if current_due_date != extension.previous_due_date:
        raise ValidationError("O prazo vigente mudou após a solicitação; registre uma nova prorrogação.")
    if approve:
        setattr(extension.finding, field, extension.requested_due_date)
        extension.finding.save(update_fields=[field, "updated_at"])
    extension.status = (
        DeadlineExtensionStatus.APPROVED if approve else DeadlineExtensionStatus.REJECTED
    )
    extension.decided_by = actor
    extension.decided_at = timezone.now()
    extension.decision_notes = notes.strip()
    extension.save()
    return extension


def _validate_risk_triage(finding: ComplianceFinding) -> None:
    has_risks = finding.risks.exists()
    if finding.risk_disposition != RiskDisposition.LINKED and has_risks:
        raise ValidationError("Achados com riscos vinculados devem usar a disposição LINKED.")
    if finding.risk_disposition == RiskDisposition.PENDING:
        raise ValidationError("Conclua a triagem de risco antes de iniciar as providências.")
    if finding.risk_disposition == RiskDisposition.LINKED and not has_risks:
        raise ValidationError("Vincule ao menos um risco ao achado.")
    if (
        finding.risk_disposition == RiskDisposition.NOT_APPLICABLE
        and not finding.risk_justification.strip()
    ):
        raise ValidationError("Justifique por que o achado não requer vínculo com risco.")


@transaction.atomic
def transition_finding(
    finding: ComplianceFinding, actor, target: str, *, notes: str = ""
) -> ComplianceFinding:
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner", "external_report", "assessment__executor")
        .prefetch_related("actions", "risks")
        .get(pk=finding.pk)
    )
    allowed = {
        FindingStatus.OPEN: {FindingStatus.REMEDIATING},
        FindingStatus.REMEDIATING: {FindingStatus.VERIFYING},
        FindingStatus.VERIFYING: {FindingStatus.REMEDIATING, FindingStatus.INTERNALLY_COMPLETED},
        FindingStatus.INTERNALLY_COMPLETED: {FindingStatus.REMEDIATING, FindingStatus.CLOSED},
    }
    if target not in allowed.get(finding.status, set()):
        raise ValidationError("Transição de achado inválida.")

    if target == FindingStatus.REMEDIATING and finding.status == FindingStatus.OPEN:
        if not can_coordinate_findings(actor, finding.program):
            raise ValidationError("Somente a coordenação de conformidade pode iniciar o tratamento.")
        if (
            finding.severity == FindingSeverity.UNTRIAGED
            or not finding.owner_id
            or not finding.remediation_due_date
            or not finding.actions.exists()
        ):
            raise ValidationError(
                "Defina severidade, responsável, prazo e ao menos uma providência."
            )
        if finding.actions.filter(due_date__gt=finding.remediation_due_date).exists():
            raise ValidationError(
                "O prazo de uma providência não pode ultrapassar o prazo do achado."
            )
        _validate_risk_triage(finding)
    elif target == FindingStatus.VERIFYING:
        if actor.pk != finding.owner_id:
            raise ValidationError("Somente a 1ª linha responsável pode submeter a conclusão.")
        if finding.actions.exclude(status=FindingActionStatus.COMPLETED).exists():
            raise ValidationError("Conclua todas as providências antes de submeter o achado.")
        if not notes.strip():
            raise ValidationError("Registre a síntese das providências realizadas.")
        finding.remediation_summary = notes.strip()
    elif target == FindingStatus.REMEDIATING:
        if not can_review_program(actor, finding.program):
            raise ValidationError("Somente a 2ª linha pode devolver ou reabrir o achado.")
        if not notes.strip():
            raise ValidationError("Informe o motivo da devolução ou reabertura.")
        finding.completion_notes = notes.strip()
        finding.completed_by = None
        finding.completed_at = None
    elif target == FindingStatus.INTERNALLY_COMPLETED:
        if not can_review_program(actor, finding.program):
            raise ValidationError("Somente a 2ª linha pode validar a conclusão interna.")
        participated_in_remediation = any(
            actor.pk in {action.owner_id, action.completed_by_id}
            for action in finding.actions.all()
        )
        if (
            actor.pk == finding.owner_id
            or (finding.assessment_id and actor.pk == finding.assessment.executor_id)
            or participated_in_remediation
        ):
            raise ValidationError(
                "Quem executou a avaliação ou as providências não pode validar a própria conclusão."
            )
        if finding.deadline_extensions.filter(
            kind=FindingDeadlineKind.REMEDIATION,
            status=DeadlineExtensionStatus.REQUESTED,
        ).exists():
            raise ValidationError(
                "Decida a prorrogação pendente antes de validar a conclusão interna."
            )
        if not notes.strip():
            raise ValidationError("Registre a conclusão da validação da 2ª linha.")
        finding.completion_notes = notes.strip()
        finding.completed_by = actor
        finding.completed_at = timezone.now()
    elif target == FindingStatus.CLOSED:
        if not finding.external_report_id:
            raise ValidationError("Encerramento externo só se aplica a achados de relatório externo.")
        if not can_review_program(actor, finding.program):
            raise ValidationError("Somente a 2ª linha pode registrar o encerramento externo.")
        if not finding.responses.filter(status=FindingResponseStatus.SENT).exists():
            raise ValidationError(
                "Envie a resposta formal antes de registrar o encerramento externo."
            )
        if finding.deadline_extensions.filter(
            status=DeadlineExtensionStatus.REQUESTED
        ).exists():
            raise ValidationError(
                "Decida as prorrogações pendentes antes de registrar o encerramento externo."
            )
        if not notes.strip():
            raise ValidationError("Registre a manifestação ou referência do encerramento externo.")
        finding.external_closure_notes = notes.strip()
        finding.externally_closed_by = actor
        finding.externally_closed_at = timezone.now()

    finding.status = target
    finding.save()
    return finding
