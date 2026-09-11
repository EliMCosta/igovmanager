from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.models import (
    BackgroundJob,
    CapabilityCode,
    Notification,
    NotificationSeverity,
    RoleAssignment,
)
from core.permissions import action_capability_candidates, has_action_capability
from governance.models import (
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    InstitutionalIndicatorTarget,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    Publication,
    PublicationResource,
    PublicationState,
)
from governance.services.files import MAX_SAFE_PDF_SIZE, inspect_safe_pdf
from governance.services.review_support import (
    notify,
    record_transition,
    require_assigned_reviewer,
    validate_reviewer,
)

MAX_GUIDING_DOCUMENT_SIZE = MAX_SAFE_PDF_SIZE
GUIDING_DOCUMENT_REVIEW_ROLES = (CapabilityCode.GUIDING_DOCUMENTS_REVIEW,)


def inspect_guiding_document_pdf(upload) -> tuple[str, int, str, str]:
    return inspect_safe_pdf(upload, document_label="documento direcionador")


def revision_content_hash(revision: GuidingDocumentRevision) -> str:
    payload = {
        "document": str(revision.document_id),
        "revision": revision.revision,
        "title": revision.title,
        "summary": revision.summary,
        "issuer": revision.issuer,
        "reference": revision.reference,
        "jurisdiction": revision.jurisdiction,
        "approval_body": str(revision.approval_body_id or ""),
        "published_on": str(revision.published_on or ""),
        "effective_from": str(revision.effective_from or ""),
        "effective_to": str(revision.effective_to or ""),
        "next_review": str(revision.next_review or ""),
        "catalog_release": str(revision.catalog_release_id),
        "controls": sorted(revision.controls.values_list("code", flat=True)),
        "source_kind": revision.source_kind,
        "source_url": revision.url if revision.source_kind == GuidingDocumentSourceKind.LINK else "",
        "source_sha256": revision.source_sha256,
        "mission": revision.mission,
        "vision": revision.vision,
        "values": revision.values,
        "institutional_themes": [
            {
                "identity": str(item.pk),
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "sort_order": item.sort_order,
                "visibility": item.visibility,
            }
            for item in revision.institutional_themes.order_by("sort_order", "code")
        ],
        "institutional_objectives": [
            {
                "identity": str(item.objective_id),
                "code": item.objective.code,
                "title": item.title,
                "description": item.description,
                "expected_outcome": item.expected_outcome,
                "theme": str(item.theme_id or ""),
                "sort_order": item.sort_order,
                "visibility": item.visibility,
                "targets": [
                    {
                        "indicator": str(target.indicator_id),
                        "fiscal_year": target.fiscal_year,
                        "target_value": str(target.target_value),
                    }
                    for target in item.indicator_targets.order_by("indicator__code", "fiscal_year")
                ],
            }
            for item in revision.institutional_objective_versions.select_related("objective").order_by(
                "sort_order", "objective__code"
            )
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@transaction.atomic
def save_revision_source(
    revision: GuidingDocumentRevision,
    *,
    upload=None,
    url: str = "",
) -> GuidingDocumentRevision:
    if revision.state != GuidingDocumentRevisionState.DRAFT:
        raise ValidationError("Somente rascunhos aceitam alteração da fonte.")
    if upload:
        original_name, size, mime_type, digest = inspect_guiding_document_pdf(upload)
        revision.source_kind = GuidingDocumentSourceKind.FILE
        revision.file = upload
        revision.url = ""
        revision.original_name = original_name
        revision.size = size
        revision.mime_type = mime_type
        revision.source_sha256 = digest
    elif url:
        revision.source_kind = GuidingDocumentSourceKind.LINK
        revision.file = ""
        revision.url = url
        revision.original_name = ""
        revision.size = 0
        revision.mime_type = "text/uri-list"
        revision.source_sha256 = hashlib.sha256(url.encode()).hexdigest()
    else:
        raise ValidationError("Informe um arquivo PDF ou link oficial.")
    revision.full_clean(exclude=["content_hash"])
    revision.save()
    return revision


def validate_revision_content(revision: GuidingDocumentRevision) -> None:
    if revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        if revision.catalog_release_id or revision.controls.exists():
            raise ValidationError("Planos institucionais não utilizam catálogo ou controles SCF.")
        if not revision.institutional_objective_versions.exists():
            raise ValidationError("Cadastre ao menos um OEI antes de submeter o plano institucional.")
        return
    controls = revision.controls.all()
    if not controls.exists():
        raise ValidationError("Mapeie ao menos um controle SCF antes de submeter a revisão.")
    if controls.exclude(release_id=revision.catalog_release_id).exists():
        raise ValidationError("Todos os controles devem pertencer ao catálogo SCF selecionado.")


def clone_institutional_content(
    source: GuidingDocumentRevision,
    target: GuidingDocumentRevision,
) -> None:
    if source.document_id != target.document_id:
        raise ValidationError("As revisões devem pertencer ao mesmo plano institucional.")
    if target.state != GuidingDocumentRevisionState.DRAFT:
        raise ValidationError("O conteúdo institucional só pode ser clonado para uma revisão em rascunho.")
    theme_map: dict = {}
    for theme in source.institutional_themes.all():
        theme_map[theme.pk] = InstitutionalTheme.objects.create(
            document_revision=target,
            code=theme.code,
            title=theme.title,
            description=theme.description,
            sort_order=theme.sort_order,
            visibility=theme.visibility,
        )
    vigency_start = target.effective_from.year if target.effective_from else None
    vigency_end = target.effective_to.year if target.effective_to else None
    for item in source.institutional_objective_versions.select_related("objective"):
        clone = InstitutionalObjectiveVersion.objects.create(
            objective=item.objective,
            document_revision=target,
            title=item.title,
            description=item.description,
            expected_outcome=item.expected_outcome,
            theme=theme_map.get(item.theme_id),
            sort_order=item.sort_order,
            visibility=item.visibility,
        )
        for target_row in item.indicator_targets.all():
            if vigency_start is not None and target_row.fiscal_year < vigency_start:
                continue
            if vigency_end is not None and target_row.fiscal_year > vigency_end:
                continue
            InstitutionalIndicatorTarget.objects.create(
                institutional_objective_version=clone,
                indicator=target_row.indicator,
                fiscal_year=target_row.fiscal_year,
                target_value=target_row.target_value,
            )


@transaction.atomic
def submit_revision(revision: GuidingDocumentRevision, actor, reviewer) -> GuidingDocumentRevision:
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "created_by")
        .get(pk=revision.pk)
    )
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "publish",
        unit_id=unit_id,
    ):
        raise PermissionDenied("Você não possui permissão para submeter este documento para publicação.")
    if revision.state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}:
        raise ValidationError("Somente revisões editáveis podem ser enviadas para revisão.")
    validate_reviewer(
        reviewer,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids={actor.pk, revision.created_by_id},
    )
    validate_revision_content(revision)
    revision.content_hash = revision_content_hash(revision)
    revision.state = GuidingDocumentRevisionState.REVIEW
    revision.reviewer = reviewer
    revision.submitted_by = actor
    revision.submitted_at = timezone.now()
    revision.save(
        update_fields=[
            "content_hash",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "updated_at",
        ]
    )
    notify(
        reviewer,
        key=f"guiding-document-submitted:{revision.pk}:{revision.submitted_at.isoformat()}",
        title=f"Documento direcionador aguardando decisão: {revision.document.code}",
        message=f"{actor.get_username()} submeteu a revisão {revision.revision}.",
        link=f"/gestao/governanca/documentos-direcionadores/{revision.document_id}/",
    )
    record_transition(revision, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return revision


@transaction.atomic
def return_revision(revision: GuidingDocumentRevision, actor, *, reason: str) -> GuidingDocumentRevision:
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "reviewer", "submitted_by")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError("Somente uma revisão em análise pode ser devolvida.")
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
        "review",
        unit_id=unit_id,
    ):
        raise PermissionDenied("Você não possui permissão para revisar este documento.")
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da devolução.")
    revision.state = GuidingDocumentRevisionState.RETURNED
    revision.returned_by = actor
    revision.returned_at = timezone.now()
    revision.return_reason = reason
    revision.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"guiding-document-returned:{revision.pk}:{revision.returned_at.isoformat()}",
        title=f"Documento direcionador devolvido: {revision.document.code}",
        message=reason,
        link=f"/gestao/governanca/documentos-direcionadores/{revision.document_id}/",
        severity=NotificationSeverity.WARNING,
    )
    record_transition(revision, actor, "RETURN", metadata={"reason": reason})
    return revision


@transaction.atomic
def approve_revision(revision: GuidingDocumentRevision, actor) -> GuidingDocumentRevision:
    document = GuidingDocument.objects.select_for_update().get(pk=revision.document_id)
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError("A revisão não está aguardando aprovação.")
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
        "approve",
        unit_id=unit_id,
    ):
        raise PermissionDenied("Você não possui permissão para aprovar este documento.")
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    if GuidingDocumentRevision.objects.filter(
        document=revision.document,
        state=GuidingDocumentRevisionState.APPROVED,
        revision__gt=revision.revision,
    ).exists():
        raise ValidationError("Uma revisão mais recente já foi aprovada.")
    validate_revision_content(revision)
    if revision.content_hash != revision_content_hash(revision):
        raise ValidationError("O conteúdo submetido não corresponde ao hash registrado.")
    now = timezone.now()
    GuidingDocumentRevision.objects.filter(
        document=revision.document,
        state=GuidingDocumentRevisionState.APPROVED,
    ).exclude(pk=revision.pk).update(state=GuidingDocumentRevisionState.SUPERSEDED, updated_at=now)
    revision.state = GuidingDocumentRevisionState.APPROVED
    revision.approved_by = actor
    revision.approved_at = now
    revision.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    document.current_revision = revision
    document.save(update_fields=["current_revision", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"guiding-document-approved:{revision.pk}",
        title=f"Documento direcionador aprovado: {revision.document.code}",
        message=f"A revisão {revision.revision} foi aprovada e tornou-se imutável.",
        link=f"/gestao/governanca/documentos-direcionadores/{revision.document_id}/",
    )
    if document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        _notify_planning_realignment(revision)
    record_transition(revision, actor, "APPROVE")
    return revision


@transaction.atomic
def reassign_revision(
    revision: GuidingDocumentRevision, actor, reviewer, *, reason: str
) -> GuidingDocumentRevision:
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "reviewer")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError("Somente uma revisão em análise pode ser reatribuída.")
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=unit_id)
        for role in GUIDING_DOCUMENT_REVIEW_ROLES
    ):
        raise ValidationError("Você não possui a permissão para reatribuir a revisão.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da reatribuição.")
    validate_reviewer(
        reviewer,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    previous_id = revision.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError("Selecione um revisor diferente do atual.")
    revision.reviewer = reviewer
    revision.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"guiding-document-reassigned:{revision.pk}:{revision.updated_at.isoformat()}:{reviewer.pk}",
        title=f"Documento direcionador atribuído: {revision.document.code}",
        message=reason,
        link=f"/gestao/governanca/documentos-direcionadores/{revision.document_id}/",
    )
    record_transition(
        revision,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return revision


@transaction.atomic
def revoke_revision(revision: GuidingDocumentRevision, actor, *, reason: str) -> GuidingDocumentRevision:
    document = GuidingDocument.objects.select_for_update().get(pk=revision.document_id)
    revision = GuidingDocumentRevision.objects.select_for_update(of=("self",)).get(pk=revision.pk)
    unit_id = "" if document.unit_id is None else str(document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "publish",
        unit_id=unit_id,
    ):
        raise PermissionDenied("Você não possui permissão para retirar este documento.")
    if revision.state != GuidingDocumentRevisionState.APPROVED:
        raise ValidationError("Somente a revisão aprovada atual pode ser revogada.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da revogação.")
    now = timezone.now()
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
        state=GuidingDocumentRevisionState.REVOKED,
        revoked_by=actor,
        revoked_at=now,
        revoke_reason=reason,
        updated_at=now,
    )
    if document.current_revision_id == revision.pk:
        document.current_revision = None
        document.save(update_fields=["current_revision", "updated_at"])
    publication = Publication.objects.filter(
        resource_type=PublicationResource.GUIDING_DOCUMENT,
        resource_id=document.pk,
    ).first()
    if publication:
        publication.snapshots.filter(withdrawn_at__isnull=True).update(withdrawn_at=now)
        publication.state = PublicationState.WITHDRAWN
        publication.withdrawn_by = actor
        publication.withdrawn_at = now
        publication.withdraw_reason = f"Revogação de documento direcionador: {reason}"
        publication.save(
            update_fields=[
                "state",
                "withdrawn_by",
                "withdrawn_at",
                "withdraw_reason",
                "updated_at",
            ]
        )
    record_transition(revision, actor, "REVOKE", metadata={"reason": reason})
    revision.refresh_from_db()
    return revision


def _notification_recipients(document: GuidingDocument):
    assignments = RoleAssignment.objects.filter(
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(
            CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review"
        ),
        unit__isnull=True,
    )
    if document.unit_id:
        assignments = RoleAssignment.objects.filter(
            role__active=True,
            role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review"
            ),
        ).filter(Q(unit__isnull=True) | Q(unit_id=document.unit_id))
    user_ids = set(assignments.values_list("user_id", flat=True))
    user_ids.add(document.owner_id)
    return document.owner.__class__.objects.filter(pk__in=user_ids, is_active=True)


def _notify_planning_realignment(revision: GuidingDocumentRevision) -> None:
    from governance.models import PlanningGuidingDocument

    sources = (
        PlanningGuidingDocument.objects.filter(
            document_revision__document_id=revision.document_id,
        )
        .exclude(document_revision_id=revision.pk)
        .select_related("foundation__cycle__owner")
    )
    for source in sources:
        cycle = source.foundation.cycle
        notify(
            cycle.owner,
            key=f"planning-realignment:{cycle.pk}:{revision.pk}",
            title=f"Realinhamento estratégico pendente: {cycle.code}",
            message=(
                f"A revisão {revision.revision} de {revision.document.code} foi aprovada. "
                "Atualize os OEIs usados nas próximas submissões do planejamento de TIC."
            ),
            link=(reverse("management:planning-cycle-detail", args=[cycle.pk]) + "?tab=preparation"),
            severity=NotificationSeverity.WARNING,
        )


@transaction.atomic
def schedule_guiding_document_alerts() -> dict[str, int]:
    today = timezone.localdate()
    horizon = today + timedelta(days=30)
    created = 0
    revisions = GuidingDocumentRevision.objects.select_related("document__owner").filter(
        state=GuidingDocumentRevisionState.APPROVED
    )
    for revision in revisions:
        events = []
        if revision.next_review and revision.next_review <= horizon:
            events.append(("review", revision.next_review, "Revisão do documento próxima"))
        if revision.effective_to and revision.effective_to <= horizon:
            events.append(("expiry", revision.effective_to, "Vigência do documento próxima do fim"))
        for event, due_date, title in events:
            for recipient in _notification_recipients(revision.document):
                dedup_key = f"guiding-document-{event}:{revision.pk}:{due_date.isoformat()}:{recipient.pk}"
                notification, was_created = Notification.objects.get_or_create(
                    dedup_key=dedup_key,
                    defaults={
                        "recipient": recipient,
                        "title": f"{title}: {revision.document.code}",
                        "message": f"A data programada é {due_date:%d/%m/%Y}.",
                        "severity": NotificationSeverity.WARNING,
                        "link": reverse(
                            "management:guiding-document-detail",
                            args=[revision.document_id],
                        ),
                    },
                )
                if was_created:
                    BackgroundJob.enqueue(
                        "notification.email",
                        {"notification_id": str(notification.pk)},
                        unique_key=f"email:{dedup_key}",
                    )
                created += int(was_created)
    return {"created": created}
