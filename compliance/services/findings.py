from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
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
    RiskDisposition,
)
from compliance.permissions import (
    can_coordinate_findings,
    can_create_finding_action,
    can_edit_finding,
    can_handle_finding_action,
    can_register_external_report,
    can_review_program,
)
from compliance.services.evidence import inspect_evidence_file
from core.models import AuditEvent, BackgroundJob, Notification, NotificationSeverity


@transaction.atomic
def set_finding_risks(finding: ComplianceFinding, actor, risks) -> ComplianceFinding:
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not can_edit_finding(actor, finding):
        raise ValidationError("O usuário não pode vincular riscos a este achado.")
    risks = list(risks)
    if not risks:
        raise ValidationError("Crie ou vincule ao menos um risco no registro central de riscos.")
    from governance.services.institutional_risks import central_manager, visible_risks

    visible = visible_risks(actor)
    if finding.program.unit_id and not central_manager(actor):
        visible = visible.filter(
            Q(unit_id=finding.program.unit_id)
            | Q(institutional_origins__finding__program__unit_id=finding.program.unit_id)
        ).distinct()
    risk_ids = {risk.pk for risk in risks}
    if set(visible.filter(pk__in=risk_ids).values_list("pk", flat=True)) != risk_ids:
        raise ValidationError("Os riscos devem estar acessíveis e pertencer ao escopo do programa.")
    previous_ids = set(finding.risks.values_list("pk", flat=True))
    finding.risks.set(risks)
    finding.risk_disposition = RiskDisposition.LINKED
    finding.save(update_fields=["risk_disposition", "updated_at"])
    if previous_ids != risk_ids:
        AuditEvent.append(
            action="COMPLIANCE_FINDING_RISKS_LINKED",
            object_type="compliance.compliancefinding",
            object_id=str(finding.pk),
            actor=actor,
            source="WEB/API",
            metadata={"previous_risks": sorted(map(str, previous_ids)), "risks": sorted(map(str, risk_ids))},
        )
    for risk in risks:
        from governance.services.institutional_risks import institutionalize

        institutionalize(risk, actor, finding=finding)
        if risk.pk not in previous_ids:
            _notify_assignment(
                recipient=risk.owner,
                key=f"compliance-finding-risk:{finding.pk}:{risk.pk}",
                title=f"Novo achado vinculado ao risco {risk.code}",
                message="Avalie a exposição identificada pelo achado e revise o tratamento na gestão de riscos.",
                link=reverse("management:risk-detail", args=[risk.pk]),
            )
    return finding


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
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_register_external_report(actor, engagement.program, action="create"):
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
        ExternalAuditReport.objects.select_for_update(of=("self",))
        .select_related("engagement", "program")
        .get(pk=report.pk)
    )
    if not can_register_external_report(actor, report.program, action="create"):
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
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not (
        can_create_finding_action(actor, finding)
        or can_review_program(actor, finding.program, action="approve")
    ):
        raise ValidationError("O usuário não pode cadastrar providências para este achado.")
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
    if not can_handle_finding_action(actor, action, permission_action="execute"):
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
def submit_finding_response(finding: ComplianceFinding, actor, *, response_text: str) -> FindingResponse:
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner", "external_report")
        .get(pk=finding.pk)
    )
    if not finding.external_report_id:
        raise ValidationError("Somente achados externos exigem resposta formal à auditoria.")
    if not can_coordinate_findings(actor, finding.program, action="update"):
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
    if not can_review_program(
        actor,
        response.finding.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError("Somente a 2ª linha pode revisar a resposta.")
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
def send_finding_response(response: FindingResponse, actor, *, delivery_reference: str) -> FindingResponse:
    response = (
        FindingResponse.objects.select_for_update(of=("self", "finding"))
        .select_related("finding__program")
        .get(pk=response.pk)
    )
    if not can_review_program(actor, response.finding.program, action="publish"):
        raise ValidationError("Somente a 2ª linha pode registrar o envio da resposta.")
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
    if (
        kind == FindingDeadlineKind.RESPONSE
        and finding.responses.filter(status=FindingResponseStatus.SENT).exists()
    ):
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
    if not can_coordinate_findings(actor, finding.program, action="create"):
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
    if not can_review_program(
        actor,
        extension.finding.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError("Somente a 2ª linha pode decidir a prorrogação.")
    if actor.pk == extension.requested_by_id:
        raise ValidationError("O solicitante não pode decidir a própria prorrogação.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da rejeição.")
    if approve:
        _validate_deadline_extension_allowed(extension.finding, extension.kind)
    field = "response_due_date" if extension.kind == FindingDeadlineKind.RESPONSE else "remediation_due_date"
    current_due_date = getattr(extension.finding, field)
    if current_due_date != extension.previous_due_date:
        raise ValidationError("O prazo vigente mudou após a solicitação; registre uma nova prorrogação.")
    if approve:
        setattr(extension.finding, field, extension.requested_due_date)
        extension.finding.save(update_fields=[field, "updated_at"])
    extension.status = DeadlineExtensionStatus.APPROVED if approve else DeadlineExtensionStatus.REJECTED
    extension.decided_by = actor
    extension.decided_at = timezone.now()
    extension.decision_notes = notes.strip()
    extension.save()
    return extension
