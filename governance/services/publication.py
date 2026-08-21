from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from django.utils.text import slugify

from core.models import Role, RoleAssignment
from core.permissions import has_role, permitted_unit_ids
from governance.models import (
    Contract,
    InstitutionalPage,
    ITProcess,
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    NormativeVisibility,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    Service,
    Supplier,
)
from governance.services.topology import process_services


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def publication_unit_id(publication: Publication) -> str:
    if publication.resource_type == PublicationResource.SERVICE:
        value = Service.objects.filter(pk=publication.resource_id).values_list("unit_id", flat=True).first()
        return str(value or "")
    if publication.resource_type == PublicationResource.PROCESS:
        value = ITProcess.objects.filter(pk=publication.resource_id).values_list("unit_id", flat=True).first()
        return str(value or "")
    if publication.resource_type == PublicationResource.CONTRACT:
        value = Contract.objects.filter(pk=publication.resource_id).values_list("unit_id", flat=True).first()
        return str(value or "")
    if publication.resource_type == PublicationResource.NORMATIVE:
        value = (
            NormativeInstrument.objects.filter(pk=publication.resource_id)
            .values_list("unit_id", flat=True)
            .first()
        )
        return str(value or "")
    return ""


def scoped_publications(user):
    queryset = Publication.objects.all()
    if user.is_superuser or RoleAssignment.objects.filter(user=user, unit=None).exists():
        return queryset
    unit_ids = permitted_unit_ids(user)
    service_ids = Service.objects.filter(unit_id__in=unit_ids).values("id")
    process_ids = ITProcess.objects.filter(unit_id__in=unit_ids).values("id")
    contract_ids = Contract.objects.filter(unit_id__in=unit_ids).values("id")
    normative_ids = NormativeInstrument.objects.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids)).values(
        "id"
    )
    return queryset.filter(
        Q(resource_type=PublicationResource.SERVICE, resource_id__in=service_ids)
        | Q(resource_type=PublicationResource.PROCESS, resource_id__in=process_ids)
        | Q(resource_type=PublicationResource.CONTRACT, resource_id__in=contract_ids)
        | Q(resource_type=PublicationResource.NORMATIVE, resource_id__in=normative_ids)
    )


def resource_payload(
    resource: Service | ITProcess | Supplier | Contract | InstitutionalPage | NormativeInstrument,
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
    resource: Service | ITProcess | Supplier | Contract | InstitutionalPage | NormativeInstrument,
    editor,
) -> Publication:
    if not has_role(editor, Role.EDITOR, Role.ADMIN, unit_id=str(getattr(resource, "unit_id", "") or "")):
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
        publication.slug = slug
        publication.title = str(resource)
        publication.draft_payload = payload
        publication.state = PublicationState.DRAFT
        publication.updated_by = editor
        publication.submitted_by = None
        publication.submitted_at = None
        publication.save()
    return publication


@transaction.atomic
def submit_for_review(publication: Publication, editor) -> Publication:
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not has_role(editor, Role.EDITOR, Role.ADMIN, unit_id=publication_unit_id(publication)):
        raise PermissionDenied("Você não possui papel de editor neste escopo.")
    if publication.updated_by_id != editor.pk and not has_role(editor, Role.ADMIN):
        raise PermissionDenied("Somente o editor atual pode enviar este rascunho para revisão.")
    if publication.state != PublicationState.DRAFT:
        raise ValidationError("Apenas rascunhos podem ser enviados para revisão.")
    publication.state = PublicationState.REVIEW
    publication.submitted_by = editor
    publication.submitted_at = timezone.now()
    publication.save(update_fields=["state", "submitted_by", "submitted_at", "updated_at"])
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
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not has_role(
        publisher,
        Role.PUBLISHER,
        Role.ADMIN,
        unit_id=publication_unit_id(publication),
    ):
        raise PermissionDenied("Você não possui papel de publicador.")
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("A publicação não está em revisão.")
    if publication.submitted_by_id == publisher.pk:
        raise ValidationError("O publicador deve ser diferente do editor que enviou o rascunho.")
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
    return snapshot


@transaction.atomic
def withdraw(publication: Publication, publisher) -> Publication:
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not has_role(
        publisher,
        Role.PUBLISHER,
        Role.ADMIN,
        unit_id=publication_unit_id(publication),
    ):
        raise PermissionDenied("Você não possui papel de publicador.")
    for current in publication.snapshots.filter(withdrawn_at__isnull=True):
        current.withdrawn_at = timezone.now()
        current.save(update_fields={"withdrawn_at"})
    publication.state = PublicationState.WITHDRAWN
    publication.save(update_fields=["state", "updated_at"])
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
