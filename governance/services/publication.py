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

from core.models import CapabilityCode, NotificationSeverity
from core.permissions import globally_scoped, has_action_capability, permitted_unit_ids
from core.unit_scope import active_unit_scope
from governance.models import (
    Application,
    ConfigurationItem,
    Contract,
    GuidingDocument,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentVisibility,
    ICTPlan,
    ICTPlanRevision,
    ICTPlanRevisionState,
    InstitutionalPage,
    ITProcess,
    MeasurementState,
    PerformanceIndicator,
    PlanningVisibility,
    Product,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    Service,
    Supplier,
)
from governance.services.planning import (
    preferred_public_artifact,
    publicly_visible_indicator_measurements,
)
from governance.services.review_support import (
    notify,
    record_transition,
    require_assigned_reviewer,
    validate_reviewer,
)
from governance.services.topology import process_services

PUBLICATION_REVIEW_ROLES = (CapabilityCode.PUBLICATIONS_REVIEW,)

PUBLICATION_READ_CAPABILITIES = (
    CapabilityCode.PUBLICATIONS_PREPARE,
    CapabilityCode.PUBLICATIONS_REVIEW,
    CapabilityCode.PAGES_MANAGE,
    CapabilityCode.AUDIT_VIEW,
)

_PUBLICATION_UNIT_MODELS = {
    PublicationResource.SERVICE: Service,
    PublicationResource.PROCESS: ITProcess,
    PublicationResource.CONTRACT: Contract,
    PublicationResource.GUIDING_DOCUMENT: GuidingDocument,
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
        rows = model.objects.filter(pk__in=ids).order_by().values_list("pk", "unit_id")
        if resource_type == PublicationResource.SERVICE:
            rows = rows.union(
                Application.objects.filter(pk__in=ids).order_by().values_list("pk", "unit_id"),
                ConfigurationItem.objects.filter(pk__in=ids).order_by().values_list("pk", "unit_id"),
            )
        resolved[resource_type] = {resource_id: str(unit_id or "") for resource_id, unit_id in rows}

    return {
        publication.pk: resolved.get(publication.resource_type, {}).get(publication.resource_id, "")
        for publication in items
    }


def _planning_scope(publication: Publication | None = None, resource: ICTPlan | None = None):
    plan = resource
    if plan is None and publication and publication.resource_type == PublicationResource.PLAN:
        plan = (
            ICTPlan.objects.select_related("cycle")
            .prefetch_related("cycle__covered_units")
            .filter(pk=publication.resource_id)
            .first()
        )
    if plan is None:
        return None
    if plan.cycle.scope == "INSTITUTIONAL":
        return set()
    return {str(value) for value in plan.cycle.covered_units.values_list("pk", flat=True)}


def _publication_scope_ids(publication: Publication) -> set[str]:
    planning_scope = _planning_scope(publication=publication)
    if planning_scope is None:
        return {publication_unit_id(publication)}
    return planning_scope or {""}


def has_publication_capability(
    user,
    capability: str,
    publication: Publication,
    *,
    action: str | None = None,
) -> bool:
    action = action or ("review" if str(capability).rsplit(".", 1)[-1] == "review" else "update")
    return all(
        has_action_capability(user, capability, action, unit_id=unit_id)
        for unit_id in _publication_scope_ids(publication)
    )


def is_publication_administrator(user, publication: Publication) -> bool:
    return all(
        has_action_capability(
            user,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "reassign",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
    )


def _validate_publication_reviewer(reviewer, publication: Publication, *, excluded_id) -> None:
    if publication.resource_type != PublicationResource.PLAN:
        validate_reviewer(
            reviewer,
            roles=PUBLICATION_REVIEW_ROLES,
            unit_id=publication_unit_id(publication),
            exclude_user_ids={excluded_id},
        )
        return
    if reviewer is None or not reviewer.is_active or reviewer.pk == excluded_id:
        raise ValidationError("Selecione um publicador ativo e diferente do editor.")
    if not has_publication_capability(reviewer, CapabilityCode.PUBLICATIONS_REVIEW, publication):
        raise ValidationError("O publicador não cobre toda a abrangência do plano.")


def _require_publication_reviewer(publication: Publication, user) -> None:
    if publication.resource_type != PublicationResource.PLAN:
        require_assigned_reviewer(
            publication.reviewer,
            user,
            roles=PUBLICATION_REVIEW_ROLES,
            unit_id=publication_unit_id(publication),
            exclude_user_ids={publication.submitted_by_id},
        )
        return
    if publication.reviewer_id != user.pk:
        raise PermissionDenied("Somente o publicador designado pode concluir esta análise.")
    _validate_publication_reviewer(user, publication, excluded_id=publication.submitted_by_id)


def publication_unit_id(publication: Publication) -> str:
    return publication_unit_ids([publication]).get(publication.pk, "")


def scoped_publications(user):
    if not any(
        has_action_capability(user, capability, "read") for capability in PUBLICATION_READ_CAPABILITIES
    ):
        return Publication.objects.none()
    if any(globally_scoped(user, capability=capability) for capability in PUBLICATION_READ_CAPABILITIES):
        unit_ids = None
    else:
        unit_ids = set()
        for capability in PUBLICATION_READ_CAPABILITIES:
            unit_ids.update(permitted_unit_ids(user, capability=capability))
    return publications_for_units(user, unit_ids, active_unit_scope(user))


def publications_for_units(user, unit_ids, scope, *, planning_cycles=None):
    queryset = Publication.objects.all()
    if unit_ids is None and scope is None:
        return queryset
    resources = Q(pk__in=[])
    for resource_type, model in _PUBLICATION_UNIT_MODELS.items():
        source = model.objects.all()
        if unit_ids is not None:
            authorized = Q(unit_id__in=unit_ids)
            if resource_type == PublicationResource.GUIDING_DOCUMENT:
                authorized |= Q(unit__isnull=True)
            source = source.filter(authorized)
        if scope is not None:
            source = source.filter(scope.query())
        resources |= Q(resource_type=resource_type, resource_id__in=source.values("pk"))
    for model in (Application, ConfigurationItem):
        historical = model.objects.all()
        if unit_ids is not None:
            historical = historical.filter(unit_id__in=unit_ids)
        if scope is not None:
            historical = historical.filter(scope.query())
        resources |= Q(resource_type=PublicationResource.SERVICE, resource_id__in=historical.values("pk"))
    if unit_ids is None:
        plans = ICTPlan.objects.all()
    else:
        plans = ICTPlan.objects.filter(
            Q(cycle__scope="INSTITUTIONAL") | Q(cycle__covered_units__in=unit_ids)
        ).distinct()
    if scope is not None:
        plans = plans.filter(Q(cycle__scope="INSTITUTIONAL") | Q(cycle__covered_units__in=scope.unit_ids))
    resources |= Q(resource_type=PublicationResource.PLAN, resource_id__in=plans.values("pk"))
    # Supplier publications and institutional pages require global access, as before.
    if unit_ids is None:
        from governance.services.contracts import suppliers_for_units

        suppliers = suppliers_for_units(unit_ids, scope)
        resources |= Q(resource_type=PublicationResource.SUPPLIER, resource_id__in=suppliers.values("pk"))
        if scope.includes_institutional:
            resources |= Q(resource_type=PublicationResource.PAGE)
    return queryset.filter(resources)


def resource_payload(
    resource: Service
    | ITProcess
    | Supplier
    | Contract
    | InstitutionalPage
    | GuidingDocument
    | PerformanceIndicator
    | ICTPlan,
) -> tuple[str, str, dict[str, Any]]:
    if isinstance(resource, ICTPlan):
        resource = ICTPlan.objects.select_related("current_revision", "cycle").get(pk=resource.pk)
        revision = resource.current_revision
        if revision is None or revision.state != ICTPlanRevisionState.APPROVED:
            raise ValidationError("Somente uma revisão aprovada do plano pode ser preparada.")
        artifact = preferred_public_artifact(revision)
        if artifact is None:
            raise ValidationError("O PDF público precisa estar pronto antes da preparação.")
        return (
            PublicationResource.PLAN,
            resource.slug,
            {
                "plan_id": str(resource.pk),
                "plan_revision_id": str(revision.pk),
                "code": resource.code,
                "title": resource.title,
                "kind": resource.kind,
                "revision": revision.revision,
                "start_date": _json_value(revision.start_date),
                "end_date": _json_value(revision.end_date),
                "approved_at": _json_value(revision.approved_at),
                "content_hash": revision.content_hash,
                "snapshot_sha256": revision.snapshot_sha256,
                "artifact_id": str(artifact.pk),
                "artifact_sha256": artifact.sha256,
                "content": revision.snapshot.get("public", {}),
            },
        )
    if isinstance(resource, GuidingDocument):
        resource = GuidingDocument.objects.select_related("current_revision").get(pk=resource.pk)
        revision = resource.current_revision
        if (
            resource.visibility != GuidingDocumentVisibility.PUBLISHABLE
            or revision is None
            or revision.state != GuidingDocumentRevisionState.APPROVED
        ):
            raise ValidationError(
                "Somente uma revisão aprovada de documento direcionador publicável pode ser preparada."
            )
        public_theme_codes = {
            theme.pk: theme.code
            for theme in revision.institutional_themes.all()
            if theme.visibility == PlanningVisibility.PUBLIC
        }
        return (
            PublicationResource.GUIDING_DOCUMENT,
            resource.slug,
            {
                "revision_id": str(revision.pk),
                "code": resource.code,
                "kind": resource.get_kind_display(),
                "kind_code": resource.kind,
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
                "mission": revision.mission,
                "vision": revision.vision,
                "values": revision.values,
                "institutional_themes": [
                    (
                        {
                            "code": theme.code,
                            "title": theme.title,
                            "description": theme.description,
                            "sort_order": theme.sort_order,
                        }
                        if theme.visibility == PlanningVisibility.PUBLIC
                        else {
                            "redacted": True,
                            "marker": "Conteúdo não público omitido.",
                            "sort_order": theme.sort_order,
                        }
                    )
                    for theme in revision.institutional_themes.order_by("sort_order", "code")
                ],
                "institutional_objectives": [
                    (
                        {
                            "code": item.objective.code,
                            "title": item.title,
                            "description": item.description,
                            "expected_outcome": item.expected_outcome,
                            "theme": public_theme_codes.get(item.theme_id, ""),
                            "key_results": [
                                {
                                    "indicator": target.indicator.code,
                                    "indicator_name": target.indicator.name,
                                    "fiscal_year": target.fiscal_year,
                                    "target_value": _json_value(target.target_value),
                                    "unit": target.indicator.unit_of_measure.label,
                                }
                                for target in item.indicator_targets.select_related(
                                    "indicator__unit_of_measure"
                                ).order_by("indicator__code", "fiscal_year")
                            ],
                            "sort_order": item.sort_order,
                        }
                        if item.visibility == PlanningVisibility.PUBLIC
                        else {
                            "redacted": True,
                            "marker": "Conteúdo não público omitido.",
                            "sort_order": item.sort_order,
                        }
                    )
                    for item in revision.institutional_objective_versions.select_related(
                        "objective"
                    ).order_by("sort_order", "objective__code")
                ],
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
            publicly_visible_indicator_measurements(
                resource.measurements.filter(state=MeasurementState.APPROVED)
            )
            .order_by("-period_end", "-approved_at", "-pk")
            .first()
        )
        if latest is None:
            raise ValidationError("O indicador precisa de ao menos uma medição aprovada para ser publicado.")
        if resource.product_id or resource.application_id or resource.configuration_item_id:
            raise ValidationError("Indicadores de produtos e componentes técnicos são internos.")
        if resource.service_id:
            scope = f"Serviço: {resource.service.name}"
        elif resource.process_id:
            scope = f"Processo: {resource.process.name}"
        elif resource.contract_id:
            scope = f"Contrato: {resource.contract.display_number}"
        elif resource.institutional_objective_id:
            scope = f"Objetivo institucional: {resource.institutional_objective.code}"
        else:
            scope = f"Objetivo: {resource.objective.code} — {resource.objective.title}"
        return (
            PublicationResource.INDICATOR,
            (f"indicador-{slugify(resource.code)[:40]}-{slugify(resource.name)[:120]}-{resource.pk}"),
            {
                "code": resource.code,
                "name": resource.name,
                "description": resource.description,
                "scope": scope,
                "unit": resource.unit.code if resource.unit_id else "Institucional",
                "unit_of_measure": resource.unit_of_measure.label,
                "management_level": {
                    "code": resource.management_level,
                    "label": resource.get_management_level_display(),
                },
                "nature": {
                    "code": resource.nature,
                    "label": resource.get_nature_display(),
                },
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


def can_prepare_resource(user, resource, *, action: str = "update") -> bool:
    if isinstance(resource, (Product, Application, ConfigurationItem)) or (
        isinstance(resource, PerformanceIndicator)
        and (resource.product_id or resource.application_id or resource.configuration_item_id)
    ):
        return False
    if isinstance(resource, ICTPlan):
        planning_scope = _planning_scope(resource=resource)
        if not planning_scope:
            return has_action_capability(user, CapabilityCode.PUBLICATIONS_PREPARE, action, unit_id="")
        return all(
            has_action_capability(user, CapabilityCode.PUBLICATIONS_PREPARE, action, unit_id=unit_id)
            for unit_id in planning_scope
        )
    return has_action_capability(
        user,
        CapabilityCode.PUBLICATIONS_PREPARE,
        action,
        unit_id=str(getattr(resource, "unit_id", "") or ""),
    )


@transaction.atomic
def prepare_draft(
    resource: Service
    | ITProcess
    | Supplier
    | Contract
    | InstitutionalPage
    | GuidingDocument
    | PerformanceIndicator
    | ICTPlan,
    editor,
) -> Publication:
    resource_type, slug, payload = resource_payload(resource)
    publication, created = Publication.objects.select_for_update(of=("self",)).get_or_create(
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
    action = "create" if created else "update"
    if not can_prepare_resource(editor, resource, action=action):
        raise PermissionDenied("Você não possui permissão para preparar conteúdo neste escopo.")
    if not created:
        if publication.state == PublicationState.REVIEW:
            raise ValidationError(
                "A publicação está em revisão; devolva ou conclua a análise antes de preparar novo rascunho."
            )
        if (
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and publication.updated_by_id != editor.pk
            and not is_publication_administrator(editor, publication)
        ):
            raise PermissionDenied("Somente o editor atual pode substituir este rascunho.")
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
    publication = Publication.objects.select_for_update(of=("self",)).get(pk=publication.pk)
    if not all(
        has_action_capability(
            editor,
            CapabilityCode.PUBLICATIONS_PREPARE,
            "update",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
    ):
        raise PermissionDenied("Você não possui permissão para submeter neste escopo.")
    if publication.updated_by_id != editor.pk and not is_publication_administrator(editor, publication):
        raise PermissionDenied("Somente o editor atual pode enviar este rascunho para revisão.")
    if publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED}:
        raise ValidationError("Apenas publicações editáveis podem ser enviadas para revisão.")
    _validate_portfolio_publication(publication)
    _validate_publication_reviewer(reviewer, publication, excluded_id=editor.pk)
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
        Publication.objects.select_for_update(of=("self",))
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("Somente uma publicação em revisão pode ser devolvida.")
    if not all(
        has_action_capability(
            publisher,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "review",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
    ):
        raise PermissionDenied("Você não possui permissão para revisar neste escopo.")
    _require_publication_reviewer(publication, publisher)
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


def _validate_portfolio_publication(publication):
    if publication.resource_type == PublicationResource.SERVICE:
        technical = (
            Application.objects.filter(pk=publication.resource_id)
            .order_by()
            .values("pk")
            .union(ConfigurationItem.objects.filter(pk=publication.resource_id).order_by().values("pk"))
        )
        if technical.exists():
            raise ValidationError(
                "Aplicações e itens de configuração são internos; o histórico publicado permanece disponível."
            )
    if (
        publication.resource_type == PublicationResource.INDICATOR
        and PerformanceIndicator.objects.filter(pk=publication.resource_id)
        .filter(Q(product__isnull=False) | Q(application__isnull=False) | Q(configuration_item__isnull=False))
        .exists()
    ):
        raise ValidationError("Indicadores de produtos e componentes técnicos são internos.")


def _validate_guiding_document_publication(publication: Publication) -> None:
    if publication.resource_type != PublicationResource.GUIDING_DOCUMENT:
        return
    revision = (
        GuidingDocumentRevision.objects.select_related("document")
        .filter(
            pk=publication.draft_payload.get("revision_id"),
            document_id=publication.resource_id,
        )
        .first()
    )
    if (
        revision is None
        or revision.document.visibility != GuidingDocumentVisibility.PUBLISHABLE
        or revision.state != GuidingDocumentRevisionState.APPROVED
        or revision.document.current_revision_id != revision.pk
        or revision.source_sha256 != publication.draft_payload.get("source_sha256")
    ):
        raise ValidationError("A revisão deste documento foi revogada ou deixou de ser publicável.")


def _validate_plan_publication(publication: Publication) -> None:
    if publication.resource_type != PublicationResource.PLAN:
        return
    revision = (
        ICTPlanRevision.objects.select_related("plan")
        .filter(
            pk=publication.draft_payload.get("plan_revision_id"),
            plan_id=publication.resource_id,
            state=ICTPlanRevisionState.APPROVED,
        )
        .first()
    )
    artifact_id = publication.draft_payload.get("artifact_id")
    artifact = preferred_public_artifact(revision) if revision else None
    if (
        revision is None
        or revision.plan.current_revision_id != revision.pk
        or revision.snapshot_sha256 != publication.draft_payload.get("snapshot_sha256")
        or artifact is None
        or str(artifact.pk) != artifact_id
        or artifact.sha256 != publication.draft_payload.get("artifact_sha256")
    ):
        raise ValidationError("A revisão ou o PDF público deste rascunho deixou de ser publicável.")


@transaction.atomic
def approve(publication: Publication, publisher) -> PublishedSnapshot:
    publication = (
        Publication.objects.select_for_update(of=("self",))
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("A publicação não está em revisão.")
    if not all(
        has_action_capability(
            publisher,
            CapabilityCode.PUBLICATIONS_REVIEW,
            action,
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
        for action in ("approve", "publish")
    ):
        raise PermissionDenied("Você não possui permissão para aprovar e publicar neste escopo.")
    _require_publication_reviewer(publication, publisher)
    _validate_portfolio_publication(publication)
    _validate_guiding_document_publication(publication)
    _validate_plan_publication(publication)
    revision = (publication.snapshots.aggregate(value=Max("revision"))["value"] or 0) + 1
    for current in publication.snapshots.filter(withdrawn_at__isnull=True):
        current.withdrawn_at = timezone.now()
        current.save(update_fields={"withdrawn_at"})
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        revision=revision,
        slug=publication.slug,
        title=publication.title,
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
        Publication.objects.select_for_update(of=("self",)).select_related("reviewer").get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError("Somente uma publicação em revisão pode ser reatribuída.")
    is_admin = is_publication_administrator(actor, publication)
    if not is_admin:
        raise ValidationError("Somente um administrador do escopo pode reatribuir a revisão.")
    reason = reason.strip()
    if not reason:
        raise ValidationError("Informe o motivo da reatribuição.")
    _validate_publication_reviewer(
        reviewer,
        publication,
        excluded_id=publication.submitted_by_id,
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
    publication = Publication.objects.select_for_update(of=("self",)).get(pk=publication.pk)
    if not all(
        has_action_capability(
            publisher,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "publish",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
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
        .order_by("title")
    )
