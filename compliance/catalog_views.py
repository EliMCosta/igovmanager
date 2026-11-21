from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext
from django.views.decorators.http import require_safe

from compliance.models import (
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.permissions import (
    can_view_catalog_imports,
)
from core.list_filters import PAGE_SIZE, apply_sort, filter_values, list_filter_context, search_filter

from .view_helpers import _page, compliance_access, login_required

CATALOG_SORT_FIELDS = {"version": "version", "imported": "created_at"}


@compliance_access
def catalog_list(request: HttpRequest) -> HttpResponse:
    releases = SCFCatalogRelease.objects.all()
    version = request.GET.get("version", "").strip()
    source = request.GET.get("source", "").strip()
    if version:
        releases = releases.filter(version__icontains=version)
    if source:
        releases = releases.filter(
            Q(source_name__icontains=source)
            | Q(imported_by__username__icontains=source)
            | Q(imported_by__first_name__icontains=source)
            | Q(imported_by__last_name__icontains=source)
        )
    page = _page(request, apply_sort(releases, request, CATALOG_SORT_FIELDS))
    filters = list_filter_context(
        clear_url=reverse("compliance:catalog-list"),
        total=page.paginator.count,
        filter_id="catalog-filters",
        controls=[
            search_filter(
                "version",
                gettext("Version"),
                version,
                placeholder="Ex.: 2025.1",
                wide=False,
            ),
            search_filter(
                "source",
                gettext("Origin or person responsible"),
                source,
                placeholder=gettext("Source or user file"),
            ),
        ],
        active_labels=[
            gettext("version contains “{value0}”").format(value0=f"{version}") if version else None,
            gettext("origin or person responsible contains “{value0}”").format(value0=f"{source}")
            if source
            else None,
        ],
    )
    return render(
        request,
        "compliance/catalog_list.html",
        {
            "releases": page,
            "page": page,
            "version": version,
            "source": source,
            **filters,
        },
    )


@compliance_access
def catalog_detail(request: HttpRequest, pk) -> HttpResponse:
    release = get_object_or_404(SCFCatalogRelease, pk=pk)
    controls = release.controls.select_related("domain", "parent")
    domains = list(release.domains.all())
    query = request.GET.get("q", "").strip()
    domain_ids = filter_values(request.GET, "domain", allowed={str(d.pk) for d in domains})
    domain = domain_ids[0] if domain_ids else ""
    if query:
        controls = controls.filter(Q(code__icontains=query) | Q(title__icontains=query))
    if domain_ids:
        controls = controls.filter(domain_id__in=domain_ids)
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "compliance/catalog_detail.html",
        {
            "release": release,
            "page": page,
            "query": query,
            "domain": domain,
            "domains": domains,
            "sources": release.reference_sources.filter(mapping_count__gt=0).order_by("name")[:100],
        },
    )


@compliance_access
def control_detail(request: HttpRequest, pk) -> HttpResponse:
    control = get_object_or_404(
        SCFControl.objects.select_related("release", "domain", "parent").prefetch_related(
            "children",
            "reference_mappings__reference__source",
            "evidence_requests",
            "risk_references",
            "threat_references",
            "assessment_objectives",
        ),
        pk=pk,
    )
    from compliance.services.scf_references import RATINGS, control_references
    from core.module_access import availability_for_request
    from core.navigation import can_read_navigation

    references = []
    likelihood = request.GET.get("scf_likelihood", "")
    if likelihood not in RATINGS:
        likelihood = ""
    if can_read_navigation(request.user, "risks") and availability_for_request(request).route_enabled(
        "management:scf-reference-list"
    ):
        references = control_references(control, likelihood)
    reference_page = Paginator(references, PAGE_SIZE).get_page(request.GET.get("scf_page"))
    return render(
        request,
        "compliance/control_detail.html",
        {
            "control": control,
            "scf_reference_page": reference_page,
            "scf_likelihood": likelihood,
            "scf_ratings": RATINGS,
        },
    )


@login_required
@require_safe
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    if not can_view_catalog_imports(request.user):
        raise PermissionDenied
    batch = get_object_or_404(SCFCatalogImport.objects.select_related("uploaded_by"), pk=pk)
    return render(
        request,
        "management/scf_import_detail.html",
        {"batch": batch},
    )
