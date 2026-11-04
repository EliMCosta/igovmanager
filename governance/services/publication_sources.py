"""Shared source identity and access rules for editorial journeys."""

from django.urls import reverse

from core.models import CapabilityCode
from core.navigation import can_read_navigation
from core.permissions import authorized_queryset, has_action_capability
from governance.models import (
    Contract,
    GuidingDocument,
    ICTPlan,
    InstitutionalPage,
    ITProcess,
    PublicationResource,
    Service,
    Supplier,
)

RESOURCE_MODELS = {
    PublicationResource.SERVICE: Service,
    PublicationResource.PROCESS: ITProcess,
    PublicationResource.SUPPLIER: Supplier,
    PublicationResource.CONTRACT: Contract,
    PublicationResource.PAGE: InstitutionalPage,
    PublicationResource.GUIDING_DOCUMENT: GuidingDocument,
    PublicationResource.PLAN: ICTPlan,
}


SOURCE_ROUTES = {
    PublicationResource.SERVICE: "management:service-detail",
    PublicationResource.PROCESS: "management:process-detail",
    PublicationResource.SUPPLIER: "management:supplier-detail",
    PublicationResource.CONTRACT: "management:contract-detail",
    PublicationResource.PAGE: "management:page-edit",
    PublicationResource.GUIDING_DOCUMENT: "management:guiding-document-detail",
}


SOURCE_CORRECTION_CAPABILITIES = {
    Service: CapabilityCode.SERVICES_MANAGE,
    ITProcess: CapabilityCode.PROCESSES_MANAGE,
    Supplier: CapabilityCode.SUPPLIERS_MANAGE,
    Contract: CapabilityCode.CONTRACTS_MANAGE,
    InstitutionalPage: CapabilityCode.PAGES_MANAGE,
    GuidingDocument: CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
}


def _can_open_publication_source(user, resource):
    """Use the source page's domain read, independently of editorial access."""
    if isinstance(resource, ICTPlan):
        from governance.services.planning_access import can_view_cycle

        return can_view_cycle(user, resource.cycle)
    if isinstance(resource, InstitutionalPage):
        return has_action_capability(user, CapabilityCode.PAGES_MANAGE, "update", unit_id="")
    if isinstance(resource, GuidingDocument):
        from governance.management_views.documents import _scoped_guiding_document_records

        return (
            can_read_navigation(user, "guiding_documents")
            and _scoped_guiding_document_records(
                GuidingDocument.objects.filter(pk=resource.pk), user
            ).exists()
        )
    if isinstance(resource, Supplier):
        from governance.services.contracts import scoped_suppliers

        return (
            can_read_navigation(user, "suppliers") and scoped_suppliers(user).filter(pk=resource.pk).exists()
        )
    item = {Service: "services", ITProcess: "processes", Contract: "contracts"}.get(type(resource))
    return bool(
        item
        and can_read_navigation(user, item)
        and authorized_queryset(type(resource).objects.filter(pk=resource.pk), user).exists()
    )


def publication_source(publication):
    model = RESOURCE_MODELS.get(publication.resource_type)
    return model.objects.filter(pk=publication.resource_id).first() if model else None


def source_url(resource):
    if isinstance(resource, ICTPlan):
        from governance.services.planning_workspace import cycle_url

        return cycle_url(resource.cycle, plan=resource)
    kind = next((key for key, model in RESOURCE_MODELS.items() if isinstance(resource, model)), None)
    return reverse(SOURCE_ROUTES[kind], args=[resource.pk]) if kind else ""


def can_correct_source(user, resource):
    if (
        resource is None
        or not user.is_authenticated
        or not user.is_active
        or not _can_open_publication_source(user, resource)
    ):
        return False
    if isinstance(resource, ICTPlan):
        from django.core.exceptions import PermissionDenied

        from governance.services.planning_access import ensure_cycle_manager

        try:
            ensure_cycle_manager(user, resource.cycle)
            return True
        except PermissionDenied:
            return False
    if isinstance(resource, Contract) and resource.is_closed:
        return False
    capability = SOURCE_CORRECTION_CAPABILITIES.get(type(resource))
    unit_id = str(getattr(resource, "unit_id", "") or "")
    return bool(capability and has_action_capability(user, capability, "update", unit_id=unit_id))
