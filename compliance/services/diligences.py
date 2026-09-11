from __future__ import annotations

import hashlib

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    DiligenceArtifactDirection,
    DiligenceExtensionStatus,
    DiligenceResponseStatus,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    FindingResponseStatus,
)
from compliance.permissions import (
    can_handle_diligence,
    can_manage_external_audit,
    can_prepare_diligence_response,
    can_review_program,
)
from compliance.services.evidence import inspect_evidence_file
from core.models import BackgroundJob, CapabilityCode, Notification, NotificationSeverity
from core.permissions import action_capability_candidates


def _notify(*, recipient, key: str, title: str, message: str, link: str) -> None:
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


def _reviewers(program):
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


@transaction.atomic
def create_external_audit_engagement(
    *,
    program,
    actor,
    reference: str,
    title: str,
    audit_firm: str,
    scope: str,
    starts_on,
    expected_report_on=None,
    notes: str = "",
) -> ExternalAuditEngagement:
    if not can_manage_external_audit(actor, program, action="create"):
        raise ValidationError("Somente a 2ª linha pode registrar auditorias externas.")
    engagement = ExternalAuditEngagement(
        program=program,
        reference=reference.strip(),
        title=title.strip(),
        audit_firm=audit_firm.strip(),
        scope=scope.strip(),
        starts_on=starts_on,
        expected_report_on=expected_report_on,
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        notes=notes.strip(),
        registered_by=actor,
    )
    engagement.full_clean()
    engagement.save()
    return engagement


def external_audit_closure_issues(engagement: ExternalAuditEngagement) -> list[str]:
    issues = []
    if engagement.status != ExternalAuditEngagementStatus.REPORT_RECEIVED:
        issues.append("A auditoria externa só pode ser encerrada após o recebimento do relatório.")
    if engagement.diligences.exclude(status=ExternalAuditDiligenceStatus.CLOSED).exists():
        issues.append("Encerre todas as diligências antes de encerrar a auditoria externa.")
    if (
        ComplianceFinding.objects.filter(external_report__engagement=engagement)
        .exclude(responses__status=FindingResponseStatus.SENT)
        .exists()
    ):
        issues.append("Envie as respostas formais aos achados antes de encerrar a auditoria externa.")
    return issues


@transaction.atomic
def close_external_audit_engagement(
    engagement: ExternalAuditEngagement,
    actor,
) -> ExternalAuditEngagement:
    engagement = (
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_manage_external_audit(actor, engagement.program, action="execute"):
        raise ValidationError("Somente a 2ª linha pode encerrar auditorias externas.")
    issues = external_audit_closure_issues(engagement)
    if issues:
        raise ValidationError(issues)
    engagement.status = ExternalAuditEngagementStatus.CLOSED
    engagement.save(update_fields=["status", "updated_at"])
    return engagement


@transaction.atomic
def create_external_audit_diligence(
    *,
    engagement: ExternalAuditEngagement,
    actor,
    reference: str,
    title: str,
    request_text: str,
    received_on,
    response_due_date,
    owner,
) -> ExternalAuditDiligence:
    engagement = (
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_manage_external_audit(actor, engagement.program, action="create"):
        raise ValidationError("Somente a 2ª linha pode registrar diligências externas.")
    if engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError("A auditoria externa está encerrada.")
    diligence = ExternalAuditDiligence(
        engagement=engagement,
        reference=reference.strip(),
        title=title.strip(),
        request_text=request_text.strip(),
        received_on=received_on,
        response_due_date=response_due_date,
        owner=owner,
    )
    diligence.full_clean()
    diligence.save()
    _notify(
        recipient=owner,
        key=f"external-audit-diligence-assigned:{diligence.pk}:{owner.pk}",
        title=f"Diligência atribuída: {diligence.reference}",
        message=f"A resposta deve ser enviada até {diligence.response_due_date:%d/%m/%Y}.",
        link=f"/gestao/conformidade/diligencias/{diligence.pk}/",
    )
    return diligence


@transaction.atomic
def create_diligence_artifact(
    *,
    diligence: ExternalAuditDiligence,
    actor,
    direction: str,
    title: str,
    description: str = "",
    upload=None,
    url: str = "",
) -> ExternalAuditDiligenceArtifact:
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_handle_diligence(actor, diligence, action="create"):
        raise ValidationError("O usuário não pode anexar documentos a esta diligência.")
    if direction in {
        DiligenceArtifactDirection.RECEIVED,
        DiligenceArtifactDirection.DELIVERY,
    } and not can_manage_external_audit(
        actor,
        diligence.engagement.program,
        action="create",
    ):
        raise ValidationError(
            "Somente a 2ª linha pode registrar documentos recebidos ou comprovantes de envio."
        )
    if diligence.status == ExternalAuditDiligenceStatus.CLOSED:
        raise ValidationError("A diligência encerrada é imutável.")
    if direction == DiligenceArtifactDirection.RESPONSE and diligence.status in {
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
        ExternalAuditDiligenceStatus.RESPONDED,
    }:
        raise ValidationError("As evidências da resposta não podem mudar após sua submissão à revisão.")
    if (
        direction == DiligenceArtifactDirection.DELIVERY
        and diligence.status != ExternalAuditDiligenceStatus.RESPONDED
    ):
        raise ValidationError("O comprovante só pode ser registrado após o envio da resposta.")
    if upload:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
    elif url:
        original_name = ""
        size = 0
        mime_type = "text/uri-list"
        digest = hashlib.sha256(url.encode()).hexdigest()
    else:
        raise ValidationError("Informe um arquivo ou link.")
    artifact = ExternalAuditDiligenceArtifact(
        diligence=diligence,
        direction=direction,
        title=title.strip(),
        description=description.strip(),
        url=url,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        uploaded_by=actor,
    )
    artifact.full_clean()
    artifact.save()
    if (
        direction == DiligenceArtifactDirection.RESPONSE
        and diligence.status == ExternalAuditDiligenceStatus.RECEIVED
    ):
        diligence.status = ExternalAuditDiligenceStatus.IN_PROGRESS
        diligence.save(update_fields=["status", "updated_at"])
    return artifact


@transaction.atomic
def submit_diligence_response(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    response_text: str,
) -> ExternalAuditDiligenceResponse:
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_prepare_diligence_response(actor, diligence, action="update"):
        raise ValidationError("Somente o responsável ou a 2ª linha pode preparar a resposta.")
    if diligence.status in {
        ExternalAuditDiligenceStatus.RESPONDED,
        ExternalAuditDiligenceStatus.CLOSED,
    }:
        raise ValidationError("A diligência já foi respondida.")
    if not response_text.strip():
        raise ValidationError("Informe a resposta da administração.")
    if diligence.responses.filter(
        status__in={DiligenceResponseStatus.SUBMITTED, DiligenceResponseStatus.APPROVED}
    ).exists():
        raise ValidationError("Já existe uma resposta em revisão ou aprovada.")
    revision = (diligence.responses.aggregate(value=Max("revision"))["value"] or 0) + 1
    response = ExternalAuditDiligenceResponse.objects.create(
        diligence=diligence,
        revision=revision,
        response_text=response_text.strip(),
        status=DiligenceResponseStatus.SUBMITTED,
        prepared_by=actor,
    )
    diligence.status = ExternalAuditDiligenceStatus.UNDER_REVIEW
    diligence.save(update_fields=["status", "updated_at"])
    for reviewer in _reviewers(diligence.engagement.program).exclude(pk=actor.pk):
        _notify(
            recipient=reviewer,
            key=f"external-audit-diligence-review:{response.pk}:{reviewer.pk}",
            title=f"Resposta de diligência para revisão: {diligence.reference}",
            message=f"A versão {response.revision} aguarda revisão da 2ª linha.",
            link=f"/gestao/conformidade/diligencias/{diligence.pk}/",
        )
    return response


@transaction.atomic
def review_diligence_response(
    response: ExternalAuditDiligenceResponse,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> ExternalAuditDiligenceResponse:
    response = (
        ExternalAuditDiligenceResponse.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program", "prepared_by")
        .get(pk=response.pk)
    )
    if not can_review_program(
        actor,
        response.diligence.engagement.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError("Somente a 2ª linha pode revisar a resposta.")
    if actor.pk == response.prepared_by_id:
        raise ValidationError("Quem preparou a resposta não pode aprová-la.")
    if response.status != DiligenceResponseStatus.SUBMITTED:
        raise ValidationError("Somente respostas submetidas podem ser revisadas.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da devolução.")
    response.status = DiligenceResponseStatus.APPROVED if approve else DiligenceResponseStatus.REJECTED
    response.review_notes = notes.strip()
    response.reviewed_by = actor
    response.reviewed_at = timezone.now()
    response.save()
    if not approve:
        response.diligence.status = ExternalAuditDiligenceStatus.IN_PROGRESS
        response.diligence.save(update_fields=["status", "updated_at"])
    _notify(
        recipient=response.prepared_by,
        key=f"external-audit-diligence-response-reviewed:{response.pk}:{response.status}",
        title=f"Resposta {response.get_status_display().lower()}: {response.diligence.reference}",
        message=notes.strip() or "A resposta foi aprovada pela 2ª linha.",
        link=f"/gestao/conformidade/diligencias/{response.diligence_id}/",
    )
    return response


@transaction.atomic
def send_diligence_response(
    response: ExternalAuditDiligenceResponse,
    actor,
    *,
    delivery_reference: str,
) -> ExternalAuditDiligenceResponse:
    response = (
        ExternalAuditDiligenceResponse.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program")
        .get(pk=response.pk)
    )
    if not can_review_program(
        actor,
        response.diligence.engagement.program,
        action="publish",
    ):
        raise ValidationError("Somente a 2ª linha pode registrar o envio da resposta.")
    if response.status != DiligenceResponseStatus.APPROVED:
        raise ValidationError("Somente respostas aprovadas podem ser enviadas.")
    if response.diligence.deadline_extensions.filter(status=DiligenceExtensionStatus.REQUESTED).exists():
        raise ValidationError("Decida a prorrogação pendente antes de enviar a resposta.")
    if not delivery_reference.strip():
        raise ValidationError("Informe o protocolo, mensagem ou referência de envio.")
    response.status = DiligenceResponseStatus.SENT
    response.sent_by = actor
    response.sent_at = timezone.now()
    response.delivery_reference = delivery_reference.strip()
    response.save()
    response.diligence.status = ExternalAuditDiligenceStatus.RESPONDED
    response.diligence.save(update_fields=["status", "updated_at"])
    _notify(
        recipient=response.diligence.owner,
        key=f"external-audit-diligence-response-sent:{response.pk}",
        title=f"Resposta enviada: {response.diligence.reference}",
        message=f"Envio registrado sob a referência {response.delivery_reference}.",
        link=f"/gestao/conformidade/diligencias/{response.diligence_id}/",
    )
    return response


@transaction.atomic
def close_diligence(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    notes: str,
) -> ExternalAuditDiligence:
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program")
        .get(pk=diligence.pk)
    )
    if not can_review_program(actor, diligence.engagement.program, action="execute"):
        raise ValidationError("Somente a 2ª linha pode encerrar a diligência.")
    if diligence.status != ExternalAuditDiligenceStatus.RESPONDED:
        raise ValidationError("Somente diligências respondidas podem ser encerradas.")
    if not notes.strip():
        raise ValidationError("Registre a confirmação ou motivo do encerramento.")
    diligence.status = ExternalAuditDiligenceStatus.CLOSED
    diligence.closure_notes = notes.strip()
    diligence.closed_by = actor
    diligence.closed_at = timezone.now()
    diligence.save()
    return diligence


@transaction.atomic
def request_diligence_extension(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    requested_due_date,
    justification: str,
) -> ExternalAuditDiligenceExtension:
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_handle_diligence(actor, diligence, action="create"):
        raise ValidationError("O usuário não pode solicitar prorrogação desta diligência.")
    if diligence.status not in {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }:
        raise ValidationError("Somente diligências ainda não respondidas podem ser prorrogadas.")
    extension = ExternalAuditDiligenceExtension(
        diligence=diligence,
        previous_due_date=diligence.response_due_date,
        requested_due_date=requested_due_date,
        justification=justification.strip(),
        requested_by=actor,
    )
    extension.full_clean()
    extension.save()
    for reviewer in _reviewers(diligence.engagement.program).exclude(pk=actor.pk):
        _notify(
            recipient=reviewer,
            key=f"external-audit-diligence-extension:{extension.pk}:{reviewer.pk}",
            title=f"Prorrogação solicitada: {diligence.reference}",
            message=f"Novo prazo solicitado: {extension.requested_due_date:%d/%m/%Y}.",
            link=f"/gestao/conformidade/diligencias/{diligence.pk}/",
        )
    return extension


@transaction.atomic
def decide_diligence_extension(
    extension: ExternalAuditDiligenceExtension,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> ExternalAuditDiligenceExtension:
    extension = (
        ExternalAuditDiligenceExtension.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program", "requested_by")
        .get(pk=extension.pk)
    )
    if extension.status != DiligenceExtensionStatus.REQUESTED:
        raise ValidationError("A solicitação de prorrogação já foi decidida.")
    if extension.diligence.status not in {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }:
        raise ValidationError("A diligência já foi respondida ou encerrada.")
    if not can_review_program(
        actor,
        extension.diligence.engagement.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError("Somente a 2ª linha pode decidir a prorrogação.")
    if actor.pk == extension.requested_by_id:
        raise ValidationError("O solicitante não pode decidir a própria prorrogação.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da rejeição.")
    if extension.diligence.response_due_date != extension.previous_due_date:
        raise ValidationError("O prazo vigente mudou; registre uma nova prorrogação.")
    if approve:
        extension.diligence.response_due_date = extension.requested_due_date
        extension.diligence.save(update_fields=["response_due_date", "updated_at"])
    extension.status = DiligenceExtensionStatus.APPROVED if approve else DiligenceExtensionStatus.REJECTED
    extension.decided_by = actor
    extension.decided_at = timezone.now()
    extension.decision_notes = notes.strip()
    extension.save()
    _notify(
        recipient=extension.requested_by,
        key=f"external-audit-diligence-extension-decided:{extension.pk}:{extension.status}",
        title=f"Prorrogação {extension.get_status_display().lower()}: {extension.diligence.reference}",
        message=notes.strip() or f"Prazo vigente: {extension.diligence.response_due_date:%d/%m/%Y}.",
        link=f"/gestao/conformidade/diligencias/{extension.diligence_id}/",
    )
    return extension
