from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

from core.models import (
    BackgroundJob,
    CapabilityCode,
    Notification,
    NotificationSeverity,
    Role,
    RoleAssignment,
)
from core.permissions import has_role
from governance.models import (
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    NormativeSourceKind,
    Publication,
    PublicationResource,
    PublicationState,
)
from governance.services.review_support import (
    notify,
    record_transition,
    require_assigned_reviewer,
    validate_reviewer,
)

MAX_NORMATIVE_SIZE = 20 * 1024 * 1024
NORMATIVE_REVIEW_ROLES = (CapabilityCode.NORMATIVES_REVIEW,)

_ACTIVE_PDF_KEYS = {
    "/AA",
    "/AcroForm",
    "/EF",
    "/EmbeddedFiles",
    "/JS",
    "/JavaScript",
    "/Launch",
    "/OpenAction",
    "/RichMediaContent",
    "/RichMediaSettings",
    "/XFA",
}
_ACTIVE_PDF_ACTIONS = {
    "/GoToE",
    "/GoToR",
    "/ImportData",
    "/JavaScript",
    "/Launch",
    "/Movie",
    "/Rendition",
    "/Sound",
    "/SubmitForm",
}
_ACTIVE_PDF_SUBTYPES = {
    "/FileAttachment",
    "/Movie",
    "/RichMedia",
    "/Screen",
    "/Sound",
    "/Widget",
}
_ACTIVE_PDF_TYPES = {"/Filespec"}


def _pdf_has_active_content(reader: PdfReader) -> bool:
    indirect_objects: set[tuple[int, int]] = set()
    direct_objects: set[int] = set()

    def walk(value) -> bool:
        if isinstance(value, IndirectObject):
            key = (value.idnum, value.generation)
            if key in indirect_objects:
                return False
            indirect_objects.add(key)
            value = value.get_object()

        if isinstance(value, DictionaryObject):
            object_id = id(value)
            if object_id in direct_objects:
                return False
            direct_objects.add(object_id)
            keys = {str(key) for key in value}
            if keys & _ACTIVE_PDF_KEYS:
                return True
            if str(value.get("/S", "")) in _ACTIVE_PDF_ACTIONS:
                return True
            if str(value.get("/Subtype", "")) in _ACTIVE_PDF_SUBTYPES:
                return True
            if str(value.get("/Type", "")) in _ACTIVE_PDF_TYPES:
                return True
            return any(walk(item) for item in value.values())

        if isinstance(value, ArrayObject):
            return any(walk(item) for item in value)
        return False

    return walk(reader.trailer)


def inspect_normative_pdf(upload) -> tuple[str, int, str, str]:
    name = Path(upload.name).name
    if Path(name).suffix.casefold() != ".pdf":
        raise ValidationError("O documento normativo deve estar em formato PDF.")
    size = getattr(upload, "size", 0)
    if size <= 0 or size > MAX_NORMATIVE_SIZE:
        raise ValidationError("O PDF deve possuir conteúdo e no máximo 20 MiB.")
    upload.seek(0)
    content = upload.read()
    upload.seek(0)
    if len(content) > MAX_NORMATIVE_SIZE:
        raise ValidationError("O PDF excede o limite de 20 MiB.")
    if not content.startswith(b"%PDF-"):
        raise ValidationError("A assinatura do arquivo não corresponde a PDF.")
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ValidationError("PDFs criptografados não são aceitos.")
        if not len(reader.pages):
            raise ValidationError("O PDF deve possuir ao menos uma página.")
        has_active_content = _pdf_has_active_content(reader)
    except ValidationError:
        raise
    except (OSError, PyPdfError, TypeError, ValueError, RecursionError) as exc:
        raise ValidationError("O PDF está inválido ou corrompido.") from exc
    if has_active_content:
        raise ValidationError("PDFs com conteúdo ativo ou arquivos incorporados não são aceitos.")
    return name, len(content), "application/pdf", hashlib.sha256(content).hexdigest()


def can_manage_normative(user, instrument: NormativeInstrument) -> bool:
    unit_id = "" if instrument.unit_id is None else str(instrument.unit_id)
    return has_role(user, CapabilityCode.NORMATIVES_MANAGE, unit_id=unit_id)


def _ensure_manager(user, instrument: NormativeInstrument) -> None:
    if not can_manage_normative(user, instrument):
        raise PermissionDenied("Você não pode manter normativos neste escopo.")


def revision_content_hash(revision: NormativeRevision) -> str:
    payload = {
        "instrument": str(revision.instrument_id),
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
        "source_url": revision.url if revision.source_kind == NormativeSourceKind.LINK else "",
        "source_sha256": revision.source_sha256,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@transaction.atomic
def save_revision_source(
    revision: NormativeRevision,
    *,
    upload=None,
    url: str = "",
) -> NormativeRevision:
    if revision.state != NormativeRevisionState.DRAFT:
        raise ValidationError("Somente rascunhos aceitam alteração da fonte.")
    if upload:
        original_name, size, mime_type, digest = inspect_normative_pdf(upload)
        revision.source_kind = NormativeSourceKind.FILE
        revision.file = upload
        revision.url = ""
        revision.original_name = original_name
        revision.size = size
        revision.mime_type = mime_type
        revision.source_sha256 = digest
    elif url:
        revision.source_kind = NormativeSourceKind.LINK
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


def validate_revision_controls(revision: NormativeRevision) -> None:
    controls = revision.controls.all()
    if not controls.exists():
        raise ValidationError("Mapeie ao menos um controle SCF antes de submeter a revisão.")
    if controls.exclude(release_id=revision.catalog_release_id).exists():
        raise ValidationError("Todos os controles devem pertencer ao catálogo SCF selecionado.")


@transaction.atomic
def submit_revision(revision: NormativeRevision, actor, reviewer) -> NormativeRevision:
    revision = (
        NormativeRevision.objects.select_for_update(of=("self",))
        .select_related("instrument", "created_by")
        .get(pk=revision.pk)
    )
    _ensure_manager(actor, revision.instrument)
    if revision.state not in {NormativeRevisionState.DRAFT, NormativeRevisionState.RETURNED}:
        raise ValidationError("Somente revisões editáveis podem ser enviadas para revisão.")
    validate_reviewer(
        reviewer,
        roles=NORMATIVE_REVIEW_ROLES,
        unit_id=revision.instrument.unit_id,
        exclude_user_ids={actor.pk, revision.created_by_id},
    )
    validate_revision_controls(revision)
    revision.content_hash = revision_content_hash(revision)
    revision.state = NormativeRevisionState.REVIEW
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
        key=f"normative-submitted:{revision.pk}:{revision.submitted_at.isoformat()}",
        title=f"Revisão normativa aguardando decisão: {revision.instrument.code}",
        message=f"{actor.get_username()} submeteu a revisão {revision.revision}.",
        link=f"/gestao/governanca/normativos/{revision.instrument_id}/",
    )
    record_transition(revision, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return revision


@transaction.atomic
def return_revision(revision: NormativeRevision, actor, *, reason: str) -> NormativeRevision:
    revision = (
        NormativeRevision.objects.select_for_update(of=("self",))
        .select_related("instrument", "reviewer", "submitted_by")
        .get(pk=revision.pk)
    )
    if revision.state != NormativeRevisionState.REVIEW:
        raise ValidationError("Somente uma revisão em análise pode ser devolvida.")
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=NORMATIVE_REVIEW_ROLES,
        unit_id=revision.instrument.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da devolução.")
    revision.state = NormativeRevisionState.RETURNED
    revision.returned_by = actor
    revision.returned_at = timezone.now()
    revision.return_reason = reason
    revision.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"normative-returned:{revision.pk}:{revision.returned_at.isoformat()}",
        title=f"Revisão normativa devolvida: {revision.instrument.code}",
        message=reason,
        link=f"/gestao/governanca/normativos/{revision.instrument_id}/",
        severity=NotificationSeverity.WARNING,
    )
    record_transition(revision, actor, "RETURN", metadata={"reason": reason})
    return revision


@transaction.atomic
def approve_revision(revision: NormativeRevision, actor) -> NormativeRevision:
    instrument = NormativeInstrument.objects.select_for_update().get(pk=revision.instrument_id)
    revision = (
        NormativeRevision.objects.select_for_update(of=("self",))
        .select_related("instrument")
        .get(pk=revision.pk)
    )
    _ensure_manager(actor, revision.instrument)
    if revision.state != NormativeRevisionState.REVIEW:
        raise ValidationError("A revisão normativa não está aguardando aprovação.")
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=NORMATIVE_REVIEW_ROLES,
        unit_id=revision.instrument.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    if NormativeRevision.objects.filter(
        instrument=revision.instrument,
        state=NormativeRevisionState.APPROVED,
        revision__gt=revision.revision,
    ).exists():
        raise ValidationError("Uma revisão normativa mais recente já foi aprovada.")
    validate_revision_controls(revision)
    if revision.content_hash != revision_content_hash(revision):
        raise ValidationError("O conteúdo submetido não corresponde ao hash registrado.")
    now = timezone.now()
    NormativeRevision.objects.filter(
        instrument=revision.instrument,
        state=NormativeRevisionState.APPROVED,
    ).exclude(pk=revision.pk).update(state=NormativeRevisionState.SUPERSEDED, updated_at=now)
    revision.state = NormativeRevisionState.APPROVED
    revision.approved_by = actor
    revision.approved_at = now
    revision.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    instrument.current_revision = revision
    instrument.save(update_fields=["current_revision", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"normative-approved:{revision.pk}",
        title=f"Revisão normativa aprovada: {revision.instrument.code}",
        message=f"A revisão {revision.revision} foi aprovada e tornou-se imutável.",
        link=f"/gestao/governanca/normativos/{revision.instrument_id}/",
    )
    record_transition(revision, actor, "APPROVE")
    return revision


@transaction.atomic
def reassign_revision(revision: NormativeRevision, actor, reviewer, *, reason: str) -> NormativeRevision:
    revision = (
        NormativeRevision.objects.select_for_update(of=("self",))
        .select_related("instrument", "reviewer")
        .get(pk=revision.pk)
    )
    if revision.state != NormativeRevisionState.REVIEW:
        raise ValidationError("Somente uma revisão em análise pode ser reatribuída.")
    unit_id = "" if revision.instrument.unit_id is None else str(revision.instrument.unit_id)
    if not has_role(actor, Role.ADMIN, unit_id=unit_id):
        raise ValidationError("Somente um administrador do escopo pode reatribuir a revisão.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da reatribuição.")
    validate_reviewer(
        reviewer,
        roles=NORMATIVE_REVIEW_ROLES,
        unit_id=revision.instrument.unit_id,
        exclude_user_ids={revision.submitted_by_id, revision.created_by_id},
    )
    previous_id = revision.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError("Selecione um revisor diferente do atual.")
    revision.reviewer = reviewer
    revision.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"normative-reassigned:{revision.pk}:{revision.updated_at.isoformat()}:{reviewer.pk}",
        title=f"Revisão normativa atribuída: {revision.instrument.code}",
        message=reason,
        link=f"/gestao/governanca/normativos/{revision.instrument_id}/",
    )
    record_transition(
        revision,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return revision


@transaction.atomic
def revoke_revision(revision: NormativeRevision, actor, *, reason: str) -> NormativeRevision:
    instrument = NormativeInstrument.objects.select_for_update().get(pk=revision.instrument_id)
    revision = NormativeRevision.objects.select_for_update(of=("self",)).get(pk=revision.pk)
    _ensure_manager(actor, instrument)
    if revision.state != NormativeRevisionState.APPROVED:
        raise ValidationError("Somente a revisão aprovada atual pode ser revogada.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da revogação.")
    now = timezone.now()
    NormativeRevision.objects.filter(pk=revision.pk).update(
        state=NormativeRevisionState.REVOKED,
        revoked_by=actor,
        revoked_at=now,
        revoke_reason=reason,
        updated_at=now,
    )
    if instrument.current_revision_id == revision.pk:
        instrument.current_revision = None
        instrument.save(update_fields=["current_revision", "updated_at"])
    publication = Publication.objects.filter(
        resource_type=PublicationResource.NORMATIVE,
        resource_id=instrument.pk,
    ).first()
    if publication:
        publication.snapshots.filter(withdrawn_at__isnull=True).update(withdrawn_at=now)
        publication.state = PublicationState.WITHDRAWN
        publication.withdrawn_by = actor
        publication.withdrawn_at = now
        publication.withdraw_reason = f"Revogação normativa: {reason}"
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


def _notification_recipients(instrument: NormativeInstrument):
    assignments = RoleAssignment.objects.filter(
        role__active=True,
        role__capabilities__code=CapabilityCode.NORMATIVES_REVIEW,
        unit__isnull=True,
    )
    if instrument.unit_id:
        assignments = RoleAssignment.objects.filter(
            role__active=True,
            role__capabilities__code=CapabilityCode.NORMATIVES_REVIEW,
        ).filter(Q(unit__isnull=True) | Q(unit_id=instrument.unit_id))
    user_ids = set(assignments.values_list("user_id", flat=True))
    user_ids.add(instrument.owner_id)
    return instrument.owner.__class__.objects.filter(pk__in=user_ids, is_active=True)


@transaction.atomic
def schedule_normative_alerts() -> dict[str, int]:
    today = timezone.localdate()
    horizon = today + timedelta(days=30)
    created = 0
    revisions = NormativeRevision.objects.select_related("instrument__owner").filter(
        state=NormativeRevisionState.APPROVED
    )
    for revision in revisions:
        events = []
        if revision.next_review and revision.next_review <= horizon:
            events.append(("review", revision.next_review, "Revisão normativa próxima"))
        if revision.effective_to and revision.effective_to <= horizon:
            events.append(("expiry", revision.effective_to, "Vigência normativa próxima do fim"))
        for event, due_date, title in events:
            for recipient in _notification_recipients(revision.instrument):
                dedup_key = f"normative-{event}:{revision.pk}:{due_date.isoformat()}:{recipient.pk}"
                notification, was_created = Notification.objects.get_or_create(
                    dedup_key=dedup_key,
                    defaults={
                        "recipient": recipient,
                        "title": f"{title}: {revision.instrument.code}",
                        "message": f"A data programada é {due_date:%d/%m/%Y}.",
                        "severity": NotificationSeverity.WARNING,
                        "link": reverse("management:normative-detail", args=[revision.instrument_id]),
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
