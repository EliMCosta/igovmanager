from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, F, Max, OuterRef, Q, Subquery, Value, When
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy, slugify
from django.utils.translation import gettext, gettext_lazy

from core.audit import json_value
from core.models import CapabilityCode, NotificationSeverity, OrganizationUnit
from core.permissions import CapabilityGrants, globally_scoped, has_action_capability, permitted_unit_ids
from core.review import (
    notify,
    record_transition,
    require_assigned_reviewer,
    settle_own_requests,
    validate_reviewer,
)
from core.unit_scope import active_unit_scope, apply_analysis_scope, remember_collection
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
    Lifecycle,
    PerformanceIndicator,
    PlanningScope,
    PlanningVisibility,
    Product,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    Service,
    Supplier,
)
from governance.services.planning import preferred_public_artifact
from governance.services.topology import process_services
from work.project_services import lock_graph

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

    plan_ids = {
        publication.resource_id
        for publication in items
        if publication.resource_type == PublicationResource.PLAN and publication.resource_id
    }
    if plan_ids:
        plan_units: dict[UUID, str] = {}
        for plan in (
            ICTPlan.objects.filter(pk__in=plan_ids)
            .select_related("cycle")
            .prefetch_related("cycle__covered_units")
        ):
            if plan.unit_id is not None:
                plan_units[plan.pk] = str(plan.unit_id)
            elif plan.cycle.scope == PlanningScope.SELECTED_UNITS:
                covered = [str(unit.pk) for unit in plan.cycle.covered_units.all()]
                plan_units[plan.pk] = covered[0] if len(covered) == 1 else ""
            else:
                plan_units[plan.pk] = ""
        resolved[PublicationResource.PLAN] = plan_units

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
    if plan.unit_id is not None:
        return {str(plan.unit_id)}
    if plan.cycle.scope == PlanningScope.INSTITUTIONAL:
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
    # A proxy submission must not let the draft's actual editor review it.
    excluded_ids = {excluded_id, publication.updated_by_id} - {None}
    if publication.resource_type != PublicationResource.PLAN:
        validate_reviewer(
            reviewer,
            roles=PUBLICATION_REVIEW_ROLES,
            unit_id=publication_unit_id(publication),
            exclude_user_ids=excluded_ids,
        )
        return
    if reviewer is None or not reviewer.is_active or reviewer.pk in excluded_ids:
        raise ValidationError(gettext("Select an active and different publisher from the editor."))
    if not has_publication_capability(reviewer, CapabilityCode.PUBLICATIONS_REVIEW, publication):
        raise ValidationError(gettext("The publisher does not cover the full scope of the plan."))


def _require_publication_reviewer(publication: Publication, user) -> None:
    if publication.resource_type != PublicationResource.PLAN:
        require_assigned_reviewer(
            publication.reviewer,
            user,
            roles=PUBLICATION_REVIEW_ROLES,
            unit_id=publication_unit_id(publication),
            exclude_user_ids={publication.submitted_by_id, publication.updated_by_id} - {None},
        )
        return
    if publication.reviewer_id != user.pk:
        raise PermissionDenied(gettext("Only the designated publisher can complete this analysis."))
    _validate_publication_reviewer(user, publication, excluded_id=publication.submitted_by_id)


def publication_unit_id(publication: Publication) -> str:
    return publication_unit_ids([publication]).get(publication.pk, "")


NOT_LOADED = object()


def scoped_publications(user, *, scope=NOT_LOADED):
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
    resolved_scope = active_unit_scope(user) if scope is NOT_LOADED else scope
    return publications_for_units(user, unit_ids, resolved_scope)


def publications_for_units(user, unit_ids, scope, *, planning_cycles=None):
    if scope is not None:
        from dataclasses import replace

        authorized = _publications_for_units(user, unit_ids, None)
        parts = {
            content: _publications_for_units(user, unit_ids, replace(scope, content=content)).values("pk")
            for content in ("all", "local", "institutional")
        }
        remember_collection(authorized, parts, "publication")
    return _publications_for_units(user, unit_ids, scope, planning_cycles=planning_cycles)


# Editorial and audit grants cover domain drafts; page management covers page drafts only.
PUBLICATION_DRAFT_ACTIONS = (
    (CapabilityCode.PUBLICATIONS_PREPARE, "update"),
    (CapabilityCode.PUBLICATIONS_REVIEW, "review"),
    (CapabilityCode.AUDIT_VIEW, "read"),
)


def publication_draft_unit_ids(user) -> set[str] | None:
    """The units whose domain publication drafts ``user`` sees; None means every unit."""
    grants = CapabilityGrants(user)
    units = set()
    for capability, action in PUBLICATION_DRAFT_ACTIONS:
        allowed = grants.units(capability, action)
        if allowed is None:
            return None
        units |= allowed
    return units


def can_see_publication_drafts(user, publication: Publication, *, units=NOT_LOADED, pages=NOT_LOADED) -> bool:
    """The list's rule for one publication; ``units`` and ``pages`` reuse list-level checks."""
    units = publication_draft_unit_ids(user) if units is NOT_LOADED else units
    if units is None:
        return True
    if publication.resource_type == PublicationResource.PAGE:
        return (
            has_action_capability(user, CapabilityCode.PAGES_MANAGE, "update", unit_id="")
            if pages is NOT_LOADED
            else bool(pages)
        )
    if not units:
        return False
    return Publication.objects.filter(
        _publication_draft_resources(user, units, pages=False), pk=publication.pk
    ).exists()


def _publication_draft_resources(user, unit_ids, *, pages=NOT_LOADED) -> Q:
    """Editorial access must cover the whole source; institutional reads grant no draft access."""
    resources = Q(pk__in=[])
    can_manage_pages = (
        has_action_capability(user, CapabilityCode.PAGES_MANAGE, "update", unit_id="")
        if pages is NOT_LOADED
        else bool(pages)
    )
    if can_manage_pages:
        resources |= Q(resource_type=PublicationResource.PAGE)
    if not unit_ids:
        return resources
    for resource_type, model in _PUBLICATION_UNIT_MODELS.items():
        sources = model.objects.filter(unit_id__in=unit_ids)
        resources |= Q(resource_type=resource_type, resource_id__in=sources.values("pk"))
    for model in (Application, ConfigurationItem):
        sources = model.objects.filter(unit_id__in=unit_ids)
        resources |= Q(resource_type=PublicationResource.SERVICE, resource_id__in=sources.values("pk"))
    tactical_plans = ICTPlan.objects.filter(unit_id__in=unit_ids)
    selected_plans = ICTPlan.objects.filter(
        unit__isnull=True,
        cycle__scope=PlanningScope.SELECTED_UNITS,
        cycle__covered_units__in=unit_ids,
    ).exclude(cycle__covered_units__in=OrganizationUnit.objects.exclude(pk__in=unit_ids))
    return (
        resources
        | Q(resource_type=PublicationResource.PLAN, resource_id__in=tactical_plans.values("pk"))
        | Q(resource_type=PublicationResource.PLAN, resource_id__in=selected_plans.values("pk"))
    )


def _publications_for_units(user, unit_ids, scope, *, planning_cycles=None):
    queryset = Publication.objects.all()
    drafts = publication_draft_unit_ids(user)
    draft_resources = None if drafts is None else _publication_draft_resources(user, drafts)
    if drafts is not None:
        queryset = queryset.filter(
            Q(pk__in=PublishedSnapshot.objects.filter(withdrawn_at__isnull=True).values("publication_id"))
            | draft_resources
        )
    snapshot = PublishedSnapshot.objects.filter(
        publication_id=OuterRef("pk"), withdrawn_at__isnull=True
    ).order_by("-revision")
    queryset = queryset.annotate(
        drafts_visible=Value(True)
        if drafts is None
        else Case(When(draft_resources, then=Value(True)), default=Value(False)),
        display_title=Case(
            When(drafts_visible=True, then=F("title")), default=Subquery(snapshot.values("title")[:1])
        ),
        display_state=Case(
            When(drafts_visible=True, then=F("state")), default=Value(PublicationState.PUBLISHED)
        ),
        display_updated_at=Case(
            When(drafts_visible=True, then=F("updated_at")),
            default=Subquery(snapshot.values("published_at")[:1]),
        ),
    ).order_by("resource_type", "display_title", "pk")
    if unit_ids is None and scope is None:
        return queryset
    return queryset.filter(_publication_resources(unit_ids, scope))


def _publication_resources(unit_ids, scope) -> Q:
    resources = Q(pk__in=[])
    for resource_type, model in _PUBLICATION_UNIT_MODELS.items():
        source = model.objects.all()
        if unit_ids is not None:
            authorized = Q(unit_id__in=unit_ids)
            if resource_type == PublicationResource.GUIDING_DOCUMENT:
                authorized |= Q(unit__isnull=True)
            source = source.filter(authorized)
        if scope is not None:
            source = apply_analysis_scope(source, scope, remember=False)
        resources |= Q(resource_type=resource_type, resource_id__in=source.values("pk"))
    for model in (Application, ConfigurationItem):
        historical = model.objects.all()
        if unit_ids is not None:
            historical = historical.filter(unit_id__in=unit_ids)
        if scope is not None:
            historical = apply_analysis_scope(historical, scope, remember=False)
        resources |= Q(resource_type=PublicationResource.SERVICE, resource_id__in=historical.values("pk"))
    if unit_ids is None:
        plans = ICTPlan.objects.all()
    else:
        plans = ICTPlan.objects.filter(
            Q(unit_id__in=unit_ids)
            | (
                Q(unit__isnull=True)
                & (Q(cycle__scope=PlanningScope.INSTITUTIONAL) | Q(cycle__covered_units__in=unit_ids))
            )
        ).distinct()
    if scope is not None:
        institutional = Q(unit__isnull=True, cycle__scope=PlanningScope.INSTITUTIONAL)
        local = ~institutional
        if scope.unit_ids is not None:
            local &= Q(unit_id__in=scope.unit_ids) | (
                Q(unit__isnull=True) & Q(cycle__covered_units__in=scope.unit_ids)
            )
        if scope.content == "institutional":
            plans = plans.filter(institutional).distinct()
        elif scope.content == "local":
            plans = plans.filter(local).distinct()
        elif scope.unit_ids is not None:
            plans = plans.filter(institutional | local).distinct()
    resources |= Q(resource_type=PublicationResource.PLAN, resource_id__in=plans.values("pk"))
    # Supplier publications and institutional pages require global access, as before.
    if unit_ids is None:
        from governance.services.contracts import suppliers_for_units

        if scope is None or scope.content in {"all", "institutional"}:
            suppliers = suppliers_for_units(unit_ids, None)
            resources |= Q(resource_type=PublicationResource.SUPPLIER, resource_id__in=suppliers.values("pk"))
            resources |= Q(resource_type=PublicationResource.PAGE)
    return resources


def _public_tax_id(tax_id: str, tax_country: str) -> str:
    raw = tax_id or ""
    if (tax_country or "BR").strip().upper() == "BR" and not any(ch.isalpha() for ch in raw):
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) == 11:
            return f"***.{digits[3:6]}.{digits[6:9]}-**"
    return tax_id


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
            raise ValidationError(gettext("Only an approved revision of the plan can be prepared."))
        artifact = preferred_public_artifact(revision)
        if artifact is None:
            raise ValidationError(gettext("The public PDF needs to be ready before preparation."))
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
                gettext("Only an approved review of a publicizable guiding document can be prepared.")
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
                            "marker": gettext("Non-public content omitted."),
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
                            "indicator_targets": [
                                {
                                    "indicator": target.indicator.code,
                                    "indicator_name": target.indicator.name,
                                    "fiscal_year": target.fiscal_year,
                                    "baseline_value": _json_value(target.baseline_value),
                                    "target_value": _json_value(target.target_value),
                                    "unit": target.indicator.unit_of_measure.display_label,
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
                            "marker": gettext("Non-public content omitted."),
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
        resource = InstitutionalPage.objects.get(pk=resource.pk)
        if not resource.active:
            raise ValidationError(gettext("Only active organizational pages can be published."))
        return (
            PublicationResource.PAGE,
            resource.slug,
            {"title": resource.title, "summary": resource.summary, "body": resource.body},
        )
    if isinstance(resource, PerformanceIndicator):
        raise ValidationError(gettext("Indicator publication is no longer available in the management area."))
    if isinstance(resource, Service):
        return (
            PublicationResource.SERVICE,
            resource.slug,
            {
                "name": resource.name,
                "description": resource.description,
                # Codes, read in the reader's language (snapshot_choices.payload_label).
                "service_type": resource.service_type,
                "audience": resource.audience,
                "request_instructions": resource.request_instructions,
                "request_url": resource.request_url,
                "service_hours": resource.service_hours,
                "availability_target": _json_value(resource.availability_target),
                "rto_hours": resource.rto_hours,
                "rpo_hours": resource.rpo_hours,
                "criticality": resource.criticality,
                "lifecycle": resource.lifecycle,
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
                # Codes, read in the reader's language (snapshot_choices.payload_label, R4-XCUT-05).
                "category": resource.category.code,
                "criticality": resource.criticality,
                "lifecycle": resource.lifecycle,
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
        slug = f"{slugify(resource.legal_name)[:180]}-{resource.pk}"
        return (
            PublicationResource.SUPPLIER,
            slug,
            {
                "legal_name": resource.legal_name,
                "trade_name": resource.trade_name,
                "cnpj": _public_tax_id(resource.tax_id, resource.tax_country),
                "tax_country": resource.tax_country,
                "status": resource.status,
            },
        )
    if isinstance(resource, Contract):
        slug = f"contract-{slugify(resource.number)}-{resource.year}"
        if not (resource.number and resource.year):
            slug = f"contract-{slugify(resource.number) or 'unnumbered'}-{resource.pk}"
        return (
            PublicationResource.CONTRACT,
            slug,
            {
                "number": resource.display_number,
                "object": resource.object,
                "supplier": resource.supplier.legal_name,
                "supplier_cnpj": _public_tax_id(resource.supplier.tax_id, resource.supplier.tax_country),
                "supplier_tax_country": resource.supplier.tax_country,
                "start_date": _json_value(
                    resource.instruments.filter(start_date__isnull=False)
                    .order_by("start_date")
                    .values_list("start_date", flat=True)
                    .first()
                ),
                "end_date": _json_value(resource.current_end_date),
                "current_value": _json_value(resource.current_value),
                "status": resource.status,
            },
        )
    raise TypeError(gettext("Unpublished appeal: {value0}").format(value0=f"{type(resource)!r}"))


def can_prepare_resource(user, resource, *, action: str = "update") -> bool:
    if isinstance(resource, (Product, Application, ConfigurationItem, PerformanceIndicator)):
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
    lock_graph()
    resource_type, slug, payload = resource_payload(resource)
    payload = json_value(payload)
    taken = Publication.objects.filter(resource_type=resource_type, slug=slug).exclude(
        resource_id=resource.pk
    )
    if taken.exists():
        # Two records can slugify alike (contract numbers 12-3 and 12 3): the later one adds its id.
        slug = f"{slug[:180]}-{resource.pk}"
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
        raise PermissionDenied(gettext("You do not have permission to prepare content in this scope."))
    if not created:
        if publication.state == PublicationState.REVIEW:
            raise ValidationError(
                gettext(
                    "The publication is under review; return or complete the analysis before preparing a new draft."
                )
            )
        if (
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and publication.updated_by_id != editor.pk
            and not is_publication_administrator(editor, publication)
        ):
            raise PermissionDenied(gettext("Only the current editor can replace this draft."))
        # Keep existing record slugs, including those generated before English became canonical.
        from core.semver import automatic

        publication.draft_semver = automatic(publication.snapshots.values_list("semver", flat=True))
        publication.title = str(resource)
        publication.draft_payload = payload
        # A draft returned or updated again goes back to the same reviewer, unless the editor picks
        # another; a new cycle after a publication or withdrawal starts without one.
        if publication.state in {PublicationState.PUBLISHED, PublicationState.WITHDRAWN}:
            publication.reviewer = None
        publication.state = PublicationState.DRAFT
        editor_changed = publication.updated_by_id != editor.pk
        publication.updated_by = editor
        publication.submitted_by = None
        publication.submitted_at = None
        publication.withdrawn_by = None
        publication.withdrawn_at = None
        publication.withdraw_reason = ""
        publication.save()
        if editor_changed:
            from governance.services.publication_corrections import sync_confirmation_task

            sync_confirmation_task(publication, editor)
    return publication


@transaction.atomic
def submit_for_review(publication: Publication, editor, reviewer) -> Publication:
    lock_graph()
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
        raise PermissionDenied(gettext("You do not have permission to submit in this scope."))
    if publication.updated_by_id != editor.pk and not is_publication_administrator(editor, publication):
        raise PermissionDenied(gettext("Only the current editor can submit this draft for review."))
    if publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED}:
        raise ValidationError(gettext("Only editable publications can be sent for review."))
    _validate_portfolio_publication(publication)
    _validate_page_publication(publication)
    _validate_publication_reviewer(reviewer, publication, excluded_id=editor.pk)
    publication.state = PublicationState.REVIEW
    publication.reviewer = reviewer
    publication.submitted_by = editor
    publication.submitted_at = timezone.now()
    publication.save(update_fields=["state", "reviewer", "submitted_by", "submitted_at", "updated_at"])
    settle_own_requests(publication, editor)
    notify(
        reviewer,
        key=f"publication-submitted:{publication.pk}:{publication.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Publication awaiting review: {value0}"), value0=f"{publication.title}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} sent the content for publication."),
            value0=editor.get_full_name() or editor.get_username(),
        ),
        link=reverse("management:publication-detail", kwargs={"pk": publication.pk}),
        about=publication,
    )
    record_transition(publication, editor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return publication


@transaction.atomic
def return_for_revision(publication: Publication, publisher, *, reason: str) -> Publication:
    lock_graph()
    publication = (
        Publication.objects.select_for_update(of=("self",))
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError(gettext("Only a review publication can be returned."))
    if not all(
        has_action_capability(
            publisher,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "review",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
    ):
        raise PermissionDenied(gettext("You do not have permission to review in this scope."))
    _require_publication_reviewer(publication, publisher)
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    publication.state = PublicationState.RETURNED
    publication.returned_by = publisher
    publication.returned_at = timezone.now()
    publication.return_reason = reason
    publication.returned_payload = publication.draft_payload
    publication.save(
        update_fields=[
            "state",
            "returned_by",
            "returned_at",
            "return_reason",
            "returned_payload",
            "updated_at",
        ]
    )
    notify(
        publication.submitted_by,
        key=f"publication-returned:{publication.pk}:{publication.returned_at.isoformat()}",
        title=format_lazy(gettext_lazy("Publication returned: {value0}"), value0=f"{publication.title}"),
        message=format_lazy(
            gettext_lazy("{value0} — to fix the text, edit the source record, then choose Update draft."),
            value0=reason,
        ),
        link=reverse("management:publication-detail", kwargs={"pk": publication.pk}),
        about=publication,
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
                gettext(
                    "Applications and configuration items are internal; the published history remains available."
                )
            )
        if Service.objects.filter(pk=publication.resource_id).exclude(lifecycle=Lifecycle.ACTIVE).exists():
            raise ValidationError(gettext("Only active services can be published."))
    if (
        publication.resource_type == PublicationResource.INDICATOR
        and PerformanceIndicator.objects.filter(pk=publication.resource_id)
        .filter(Q(product__isnull=False) | Q(application__isnull=False) | Q(configuration_item__isnull=False))
        .exists()
    ):
        raise ValidationError(gettext("Product indicators and technical components are internal."))


def _validate_page_publication(publication: Publication) -> None:
    if publication.resource_type != PublicationResource.PAGE:
        return
    if not InstitutionalPage.objects.filter(pk=publication.resource_id, active=True).exists():
        raise ValidationError(gettext("Only active organizational pages can be published."))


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
        raise ValidationError(
            gettext("The review of this document has been revoked or is no longer publicable.")
        )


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
        raise ValidationError(gettext("The public review or PDF of this draft is no longer publicable."))


@transaction.atomic
def approve(publication: Publication, publisher) -> PublishedSnapshot:
    lock_graph()
    publication = (
        Publication.objects.select_for_update(of=("self",))
        .select_related("reviewer", "submitted_by")
        .get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError(gettext("The publication is not under review."))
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
        raise PermissionDenied(gettext("You do not have permission to approve and publish in this scope."))
    _require_publication_reviewer(publication, publisher)
    _validate_portfolio_publication(publication)
    _validate_page_publication(publication)
    _validate_guiding_document_publication(publication)
    _validate_plan_publication(publication)
    revision = (publication.snapshots.aggregate(value=Max("revision"))["value"] or 0) + 1
    for current in publication.snapshots.filter(withdrawn_at__isnull=True):
        current.withdrawn_at = timezone.now()
        current.save(update_fields={"withdrawn_at"})
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        semver=publication.draft_semver,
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
        title=format_lazy(gettext_lazy("Adopted publication: {value0}"), value0=f"{publication.title}"),
        message=format_lazy(
            gettext_lazy("Version {value0} was published on the portal."), value0=f"{snapshot.revision}"
        ),
        link=reverse("management:publication-detail", kwargs={"pk": publication.pk}),
    )
    record_transition(publication, publisher, "APPROVE", metadata={"revision": snapshot.revision})
    return snapshot


@transaction.atomic
def reassign_publication(publication: Publication, actor, reviewer, *, reason: str) -> Publication:
    lock_graph()
    publication = (
        Publication.objects.select_for_update(of=("self",)).select_related("reviewer").get(pk=publication.pk)
    )
    if publication.state != PublicationState.REVIEW:
        raise ValidationError(gettext("Only a review publication can be reassigned."))
    is_admin = is_publication_administrator(actor, publication)
    if not is_admin:
        raise ValidationError(gettext("Only one scope administrator can reassign the review."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    _validate_publication_reviewer(
        reviewer,
        publication,
        excluded_id=publication.submitted_by_id,
    )
    previous_id = publication.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    publication.reviewer = reviewer
    publication.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"publication-reassigned:{publication.pk}:{publication.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Publication allocated for revision: {value0}"), value0=f"{publication.title}"
        ),
        message=reason,
        link=reverse("management:publication-detail", kwargs={"pk": publication.pk}),
        about=publication,
    )
    record_transition(
        publication,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return publication


def can_withdraw_publication(publisher, publication: Publication) -> bool:
    return all(
        has_action_capability(
            publisher,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "publish",
            unit_id=unit_id,
        )
        for unit_id in _publication_scope_ids(publication)
    )


@transaction.atomic
def withdraw(publication: Publication, publisher, *, reason: str) -> Publication:
    lock_graph()
    publication = Publication.objects.select_for_update(of=("self",)).get(pk=publication.pk)
    if not can_withdraw_publication(publisher, publication):
        raise PermissionDenied(gettext("You don't have a publishing role."))
    active_snapshots = publication.snapshots.filter(withdrawn_at__isnull=True)
    if not active_snapshots.exists():
        raise ValidationError(gettext("Only a current publication can be withdrawn."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Report the reason for the withdrawal."))
    withdraw_current(publication, publisher, reason)
    record_transition(publication, publisher, "WITHDRAW", metadata={"reason": reason})
    return publication


def withdraw_current(publication: Publication, actor, reason: str) -> None:
    """Take the live version off the portal; a new draft being prepared or reviewed keeps its own cycle."""
    now = timezone.now()
    for current in publication.snapshots.filter(withdrawn_at__isnull=True):
        current.withdrawn_at = now
        current.save(update_fields={"withdrawn_at"})
    if publication.state == PublicationState.PUBLISHED:
        publication.state = PublicationState.WITHDRAWN
    publication.withdrawn_by = actor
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


def published_snapshots(resource_type: str):
    queryset = PublishedSnapshot.objects.filter(
        publication__resource_type=resource_type,
        withdrawn_at__isnull=True,
    )
    if resource_type == PublicationResource.PAGE:
        queryset = queryset.filter(
            publication__resource_id__in=InstitutionalPage.objects.filter(active=True).values("pk")
        )
    return queryset.select_related("publication").order_by("title")
