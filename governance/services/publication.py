from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.text import slugify

from core.models import CapabilityCode, NotificationSeverity, Role
from core.permissions import globally_scoped, has_role, permitted_unit_ids
from governance.models import (
    Contract,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    NormativeVisibility,
    PerformanceIndicator,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    Service,
    Supplier,
)
from governance.services.review_support import (
    notify,
    record_transition,
    require_assigned_reviewer,
    validate_reviewer,
)
from governance.services.topology import process_services

PUBLICATION_REVIEW_ROLES = (CapabilityCode.PUBLICATIONS_REVIEW,)

_PUBLICATION_UNIT_MODELS = {
    PublicationResource.SERVICE: Service,
    PublicationResource.PROCESS: ITProcess,
    PublicationResource.CONTRACT: Contract,
    PublicationResource.NORMATIVE: NormativeInstrument,
    PublicationResource.INDICATOR: PerformanceIndicator,
}


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def publication_unit_ids(publications: Iterable[Publication]) -> dict[UUID, str]:
    items = list(publications)
    resource_ids: dict[str, set[UUID]] = defaultdict(set)
    for publication in items:
        if publication.resource_type in _PUBLICATION_UNIT_MODELS and publication.resource_id:
            resource_ids[publication.resource_type].add(publication.resource_id)

    resolved: dict[str, dict[UUID, str]] = {}
    for resource_type, ids in resource_ids.items():
        model = _PUBLICATION_UNIT_MODELS[resource_type]
        resolved[resource_type] = {
            resource_id: str(unit_id or "")
            for resource_id, unit_id in model.objects.filter(pk__in=ids).values_list("pk", "unit_id")
        }

    return {
        publication.pk: resolved.get(publication.resource_type, {}).get(publication.resource_id, "")
        for publication in items
    }


def publication_unit_id(publication: Publication) -> str:
    return publication_unit_ids([publication]).get(publication.pk, "")


def scoped_publications(user):
    queryset = Publication.objects.all()
    if globally_scoped(user):
        return queryset
    unit_ids = permitted_unit_ids(user)
    service_ids = Service.objects.filter(unit_id__in=unit_ids).values("id")
    process_ids = ITProcess.objects.filter(unit_id__in=unit_ids).values("id")
    contract_ids = Contract.objects.filter(unit_id__in=unit_ids).values("id")
    normative_ids = NormativeInstrument.objects.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids)).values(
        "id"
    )
    indicator_ids = PerformanceIndicator.objects.filter(unit_id__in=unit_ids).values("id")
    return queryset.filter(
        Q(resource_type=PublicationResource.SERVICE, resource_id__in=service_ids)
        | Q(resource_type=PublicationResource.PROCESS, resource_id__in=process_ids)
        | Q(resource_type=PublicationResource.CONTRACT, resource_id__in=contract_ids)
        | Q(resource_type=PublicationResource.NORMATIVE, resource_id__in=normative_ids)
        | Q(resource_type=PublicationResource.INDICATOR, resource_id__in=indicator_ids)
    )


def resource_payload(
    resource: Service
    | ITProcess
    | Supplier
    | Contract
    | InstitutionalPage
    | NormativeInstrument
    | PerformanceIndicator,
) -> tuple[str, str, dict[str, Any]]:
    if isinstance(resource, NormativeInstrument):
        resource = NormativeInstrument.objects.select_related("current_revision").get(pk=resource.pk)
        revision = resource.current_revision
        if (
            resource.visibility != NormativeVisibility.PUBLISHABLE
            or revision is None
            or revision.state != NormativeRevisionState.APPROVED
        ):
            raise ValidationError("Somente uma revisão aprovada de normativo publicável pode ser preparada.")
        return (
            PublicationResource.NORMATIVE,
            resource.slug,
            {
                "revision_id": str(revision.pk),
                "code": resource.code,
                "kind": resource.get_kind_display(),
                "title": revision.title,
                "summary": revision.summary,
                "issuer": revision.issuer,
                "reference": revision.reference,
                "jurisdiction": revision.jurisdiction,
                "published_on": _json_value(revision.published_on),
                "effective_from": _json_value(revision.effective_from),
                "effective_to": _json_value(revision.effective_to),
                "source_kind": revision.source_kind,
                "source_url": revision.url,
                "source_sha256": revision.source_sha256,
                "has_file": bool(revision.file),
                "controls": list(revision.controls.order_by("code").values_list("code", flat=True)),
            },
        )
    if isinstance(resource, InstitutionalPage):
        return (
            PublicationResource.PAGE,
            resource.slug,
            {"title": resource.title, "summary": resource.summary, "body": resource.body},
        )
    if isinstance(resource, PerformanceIndicator):
        latest = (
            resource.measurements.filter(state=MeasurementState.APPROVED)
            .order_by("-period_end", "-approved_at", "-pk")
            .first()
        )
        if latest is None:
            raise ValidationError(
                "O indicador precisa de ao menos uma medição aprovada para ser publicado."
            )
        if resource.service_id:
            scope = f"Serviço: {resource.service.name}"
        elif resource.process_id:
            scope = f"Processo: {resource.process.name}"
        elif resource.contract_id:
            scope = f"Contrato: {resource.contract.display_number}"
        else:
            scope = f"Objetivo: {resource.objective.code} — {resource.objective.title}"
        return (
            PublicationResource.INDICATOR,
            (
                f"indicador-{slugify(resource.code)[:40]}-"
                f"{slugify(resource.name)[:120]}-{resource.pk}"
            ),
            {
                "code": resource.code,
                "name": resource.name,
                "description": resource.description,
                "scope": scope,
                "unit": resource.unit.code,
                "unit_of_measure": resource.unit_of_measure.label,
                "direction": resource.get_direction_display(),
                "target": _json_value(resource.target_value),
                "periodicity": resource.get_periodicity_display(),
                "last_measurement": {
                    "period_start": _json_value(latest.period_start),
                    "period_end": _json_value(latest.period_end),
                    "value": _json_value(latest.actual_value),
                    "result": latest.result_label,
                },
            },
        )
    if isinstance(resource, Service):
        return (
            PublicationResource.SERVICE,
            resource.slug,
            {
                "name": resource.name,
                "description": resource.description,
                "service_type": resource.get_service_type_display(),
                "audience": resource.audience,
                "request_instructions": resource.request_instructions,
                "request_url": resource.request_url,
                "service_hours": resource.service_hours,
                "availability_target": _json_value(resource.availability_target),
                "rto_hours": resource.rto_hours,
                "rpo_hours": resource.rpo_hours,
                "criticality": resource.get_criticality_display(),
                "lifecycle": resource.get_lifecycle_display(),
            },
        )
    if isinstance(resource, ITProcess):
        return (
            PublicationResource.PROCESS,
            resource.slug,
            {
                "code": resource.code,
                "name": resource.name,
                "description": resource.description,
                "purpose": resource.purpose,
                "category": resource.category.label,
                "criticality": resource.get_criticality_display(),
                "lifecycle": resource.get_lifecycle_display(),
                "inputs": resource.inputs,
                "outputs": resource.outputs,
                "document_url": resource.document_url,
                "last_review": _json_value(resource.last_review),
                "next_review": _json_value(resource.next_review),
                "rto_hours": resource.rto_hours,
                "rpo_hours": resource.rpo_hours,
                "service_ids": [str(pk) for pk in process_services(resource).values_list("pk", flat=True)],
            },
        )
    if isinstance(resource, Supplier):
        slug = f"{slugify(resource.legal_name)[:180]}-{resource.cnpj[-6:]}"
        return (
            PublicationResource.SUPPLIER,
            slug,
            {
                "legal_name": resource.legal_name,
                "trade_name": resource.trade_name,
                "cnpj": resource.formatted_cnpj,
                "status": resource.get_status_display(),
            },
        )
    if isinstance(resource, Contract):
        slug = f"contrato-{slugify(resource.number)}-{resource.year}"
        return (
            PublicationResource.CONTRACT,
            slug,
            {
                "number": resource.display_number,
                "object": resource.object,
                "supplier": resource.supplier.legal_name,
                "supplier_cnpj": resource.supplier.formatted_cnpj,
                "start_date": _json_value(
                    resource.instruments.filter(start_date__isnull=False)
                    .order_by("start_date")
                    .values_list("start_date", flat=True)
                    .first()
                ),
                "end_date": _json_value(resource.current_end_date),
                "current_value": _json_value(resource.current_value),
                "status": resource.get_status_display(),
                "renewal_state": resource.get_renewal_state_display()
                if hasattr(resource, "get_renewal_state_display")
                else resource.renewal_state.label,
            },
        )
    raise TypeError(f"Recurso não publicável: {type(resource)!r}")


@transaction.atomic
def prepare_draft(
    resource: Service
    | ITProcess
    | Supplier
    | Contract
    | InstitutionalPage
    | NormativeInstrument
    | PerformanceIndicator,
    editor,
) -> Publication:
    if not has_role(
        editor,
        CapabilityCode.PUBLICATIONS_PREPARE,
        unit_id=str(getattr(resource, "unit_id", "") or ""),
    ):
        raise PermissionDenied("Você não possui papel de editor neste escopo.")
    resource_type, slug, payload = resource_payload(resource)
    publication, created = Publication.objects.select_for_update().get_or_create(
        resource_type=resource_type,
        resource_id=resource.pk,
        defaults={
            "slug": slug,
            "title": str(resource),
            "draft_payload": payload,
            "created_by": editor,
            "updated_by": editor,
        },
    )
    if not created:
        if publication.state == PublicationState.REVIEW:
            raise ValidationError(
                "A publicação está em revisão; devolva ou conclua a análise antes de preparar novo rascunho."
            )
        publication.slug = slug
        publication.title = str(resource)
        publication.draft_payload = payload
        publication.state = PublicationState.DRAFT
        publication.updated_by = editor
        publication.submitted_by = None
        publication.submitted_at = None
        publication.reviewer = None
        publication.withdrawn_by = None
        publication.withdrawn_at = None
        publication.withdraw_reason = ""
        publication.save()
    return publication


@transaction.atomic
def submit_for_review(publication: Publication, editor, reviewer) -> Publication:
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not has_role(editor, CapabilityCode.PUBLICATIONS_PREPARE, unit_id=publication_unit_id(publication)):
        raise PermissionDenied("Você não possui papel de editor neste escopo.")
    if publication.updated_by_id != editor.pk and not has_role(editor, Role.ADMIN):
        raise PermissionDenied("Somente o editor atual pode enviar este rascunho para revisão.")
    if publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED}:
        raise ValidationError("Apenas publicações editáveis podem ser enviadas para revisão.")
    validate_reviewer(
        reviewer,
        roles=PUBLICATION_REVIEW_ROLES,
        unit_id=publication_unit_id(publication),
        exclude_user_ids={editor.pk},
    )
    publication.state = PublicationState.REVIEW
    publication.reviewer = reviewer
    publication.submitted_by = editor
    publication.submitted_at = timezone.now()
    publication.save(update_fields=["state", "reviewer", "submitted_by", "submitted_at", "updated_at"])
    notify(
        reviewer,
        key=f"publication-submitted:{publication.pk}:{publication.submitted_at.isoformat()}",
        title=f"Publicação aguardando revisão: {publication.title}",
        message=f"{editor.get_username()} enviou o conteúdo para publicação.",
        link=f"/gestao/publicacoes/{publication.pk}/",
    )
    record_transition(publication, editor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return publication


@transaction.atomic
def return_for_revision(publication: Publication, publisher, *, reason: str) -> Publication:
    publication = (
        Publication.objects.select_for_update()
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("Somente uma publicação em revisão pode ser devolvida.")
    require_assigned_reviewer(
        publication.reviewer,
        publisher,
        roles=PUBLICATION_REVIEW_ROLES,
        unit_id=publication_unit_id(publication),
        exclude_user_ids={publication.submitted_by_id},
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da devolução.")
    publication.state = PublicationState.RETURNED
    publication.returned_by = publisher
    publication.returned_at = timezone.now()
    publication.return_reason = reason
    publication.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        publication.submitted_by,
        key=f"publication-returned:{publication.pk}:{publication.returned_at.isoformat()}",
        title=f"Publicação devolvida: {publication.title}",
        message=reason,
        link=f"/gestao/publicacoes/{publication.pk}/",
        severity=NotificationSeverity.WARNING,
    )
    record_transition(publication, publisher, "RETURN", metadata={"reason": reason})
    return publication


def _validate_normative_publication(publication: Publication) -> None:
    if publication.resource_type != PublicationResource.NORMATIVE:
        return
    revision = (
        NormativeRevision.objects.select_related("instrument")
        .filter(
            pk=publication.draft_payload.get("revision_id"),
            instrument_id=publication.resource_id,
        )
        .first()
    )
    if (
        revision is None
        or revision.instrument.visibility != NormativeVisibility.PUBLISHABLE
        or revision.state != NormativeRevisionState.APPROVED
        or revision.instrument.current_revision_id != revision.pk
        or revision.source_sha256 != publication.draft_payload.get("source_sha256")
    ):
        raise ValidationError(
            "A revisão normativa deste rascunho foi revogada ou deixou de ser publicável."
        )


@transaction.atomic
def approve(publication: Publication, publisher) -> PublishedSnapshot:
    publication = (
        Publication.objects.select_for_update()
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("A publicação não está em revisão.")
    require_assigned_reviewer(
        publication.reviewer,
        publisher,
        roles=PUBLICATION_REVIEW_ROLES,
        unit_id=publication_unit_id(publication),
        exclude_user_ids={publication.submitted_by_id},
    )
    _validate_normative_publication(publication)
    revision = (publication.snapshots.aggregate(value=Max("revision"))["value"] or 0) + 1
    for current in publication.snapshots.filter(withdrawn_at__isnull=True):
        current.withdrawn_at = timezone.now()
        current.save(update_fields={"withdrawn_at"})
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        revision=revision,
        payload=publication.draft_payload,
        approved_by=publisher,
    )
    publication.state = PublicationState.PUBLISHED
    publication.save(update_fields=["state", "updated_at"])
    notify(
        publication.submitted_by,
        key=f"publication-approved:{publication.pk}:{snapshot.revision}",
        title=f"Publicação aprovada: {publication.title}",
        message=f"A versão {snapshot.revision} foi publicada no portal.",
        link=f"/gestao/publicacoes/{publication.pk}/",
    )
    record_transition(publication, publisher, "APPROVE", metadata={"revision": snapshot.revision})
    return snapshot


@transaction.atomic
def reassign_publication(publication: Publication, actor, reviewer, *, reason: str) -> Publication:
    publication = (
        Publication.objects.select_for_update()
        .select_related("reviewer")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("Somente uma publicação em revisão pode ser reatribuída.")
    unit_id = publication_unit_id(publication)
    if not has_role(actor, Role.ADMIN, unit_id=unit_id):
        raise ValidationError("Somente um administrador do escopo pode reatribuir a revisão.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da reatribuição.")
    validate_reviewer(
        reviewer,
        roles=PUBLICATION_REVIEW_ROLES,
        unit_id=unit_id,
        exclude_user_ids={publication.submitted_by_id},
    )
    previous_id = publication.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError("Selecione um revisor diferente do atual.")
    publication.reviewer = reviewer
    publication.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"publication-reassigned:{publication.pk}:{publication.updated_at.isoformat()}:{reviewer.pk}",
        title=f"Publicação atribuída para revisão: {publication.title}",
        message=reason,
        link=f"/gestao/publicacoes/{publication.pk}/",
    )
    record_transition(
        publication,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return publication


@transaction.atomic
def withdraw(publication: Publication, publisher, *, reason: str) -> Publication:
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not has_role(
        publisher,
        CapabilityCode.PUBLICATIONS_REVIEW,
        unit_id=publication_unit_id(publication),
    ):
        raise PermissionDenied("Você não possui papel de publicador.")
    active_snapshots = publication.snapshots.filter(withdrawn_at__isnull=True)
    if not active_snapshots.exists():
        raise ValidationError("Somente uma publicação vigente pode ser retirada.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da retirada.")
    now = timezone.now()
    for current in active_snapshots:
        current.withdrawn_at = now
        current.save(update_fields={"withdrawn_at"})
    publication.state = PublicationState.WITHDRAWN
    publication.withdrawn_by = publisher
    publication.withdrawn_at = now
    publication.withdraw_reason = reason
    publication.save(
        update_fields=[
            "state",
            "withdrawn_by",
            "withdrawn_at",
            "withdraw_reason",
            "updated_at",
        ]
    )
    record_transition(publication, publisher, "WITHDRAW", metadata={"reason": reason})
    return publication


def published_snapshots(resource_type: str):
    return (
        PublishedSnapshot.objects.filter(
            publication__resource_type=resource_type,
            withdrawn_at__isnull=True,
        )
        .select_related("publication")
        .order_by("publication__title")
    )
