from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext
from django.views.decorators.http import require_POST, require_safe

from compliance.models import (
    CatalogImportFormat,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFCatalogTranslationKind,
    SCFControl,
)
from compliance.permissions import (
    can_manage_catalog_imports,
    can_manage_catalog_translations,
    can_read_catalog_translations,
    can_view_catalog_imports,
)
from compliance.services.scf_translations import (
    active_translation_language,
    attach_control_translations,
    attach_translations,
    matching_translated_hashes,
)
from core.list_filters import PAGE_SIZE, apply_sort, filter_values, list_filter_context, search_filter

from .view_helpers import _page, compliance_access, login_required

CATALOG_SORT_FIELDS = {"version": ("version_year", "version_minor", "version"), "imported": "created_at"}


@compliance_access
def catalog_list(request: HttpRequest) -> HttpResponse:
    from compliance.services.scf_loader import active_scf_release

    releases = SCFCatalogRelease.objects.all()
    active_release = active_scf_release()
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
            "active_release": active_release,
            "can_import": can_manage_catalog_imports(request.user),
            "can_read_translations": can_read_catalog_translations(request.user),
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
        matched_hashes = matching_translated_hashes(SCFCatalogTranslationKind.CONTROL, query)
        q_filter = Q(code__icontains=query) | Q(title__icontains=query)
        if matched_hashes:
            q_filter |= Q(translation_hash__in=matched_hashes)
        controls = controls.filter(q_filter)
    if domain_ids:
        controls = controls.filter(domain_id__in=domain_ids)
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    attach_translations(domains, SCFCatalogTranslationKind.DOMAIN)
    attach_control_translations(page.object_list, include_domains=False, include_objectives=False)
    return render(
        request,
        "compliance/catalog_detail.html",
        {
            "release": release,
            "page": page,
            "query": query,
            "domain": domain,
            "domains": domains,
            "can_read_translations": can_read_catalog_translations(request.user),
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
    attach_control_translations([control], include_domains=True, include_objectives=True)
    risk_entries = [row["entry"] for row in reference_page.object_list if row["kind"] == "risks"]
    threat_entries = [row["entry"] for row in reference_page.object_list if row["kind"] == "threats"]
    if risk_entries:
        attach_translations(risk_entries, SCFCatalogTranslationKind.RISK)
    if threat_entries:
        attach_translations(threat_entries, SCFCatalogTranslationKind.THREAT)
    return render(
        request,
        "compliance/control_detail.html",
        {
            "control": control,
            "scf_reference_page": reference_page,
            "scf_likelihood": likelihood,
            "scf_ratings": RATINGS,
            "can_manage_translations": can_manage_catalog_translations(request.user),
            "active_translation_lang": active_translation_language(),
        },
    )


@login_required
@require_safe
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    if not can_view_catalog_imports(request.user):
        raise PermissionDenied
    batch = get_object_or_404(
        SCFCatalogImport.objects.select_related("uploaded_by", "confirmed_by", "installed_release").defer(
            "source_content", "staged_bundle"
        ),
        pk=pk,
    )
    mapping_state = (
        (batch.summary or {}).get("mapping_state")
        if batch.import_format == CatalogImportFormat.XLSX
        else None
    )
    return render(
        request,
        "management/scf_import_detail.html",
        {
            "batch": batch,
            "is_xlsx": batch.import_format == CatalogImportFormat.XLSX,
            "can_manage_imports": can_manage_catalog_imports(request.user),
            "mapping_state": mapping_state,
        },
    )


@login_required
def catalog_import_create(request: HttpRequest) -> HttpResponse:
    if not can_manage_catalog_imports(request.user):
        raise PermissionDenied
    error = ""
    if request.method == "POST":
        upload = request.FILES.get("file")
        if not upload:
            error = gettext("Select an official SCF Excel workbook (.xlsx).")
        else:
            from compliance.services.scf_ui_import import enqueue_xlsx_import

            try:
                batch = enqueue_xlsx_import(upload, request.user)
            except ValidationError as exc:
                error = "; ".join(exc.messages)
            else:
                messages.success(
                    request,
                    gettext("Workbook received. Asynchronous validation has been queued."),
                )
                return redirect("compliance:catalog-import-detail", pk=batch.pk)
    return render(
        request,
        "compliance/catalog_import_upload.html",
        {
            "error": error,
            "recent_imports": SCFCatalogImport.objects.filter(import_format=CatalogImportFormat.XLSX).defer(
                "source_content", "staged_bundle"
            )[:10],
        },
    )


@login_required
@require_POST
def catalog_import_map(request: HttpRequest, pk) -> HttpResponse:
    if not can_manage_catalog_imports(request.user):
        raise PermissionDenied
    batch = get_object_or_404(SCFCatalogImport.objects.defer("source_content", "staged_bundle"), pk=pk)
    from compliance.services.scf_ui_import import save_import_mapping_overrides

    sheet_overrides = {
        key.removeprefix("sheet_"): value
        for key, value in request.POST.items()
        if key.startswith("sheet_") and value.strip()
    }
    column_overrides = {
        key.removeprefix("col_"): value
        for key, value in request.POST.items()
        if key.startswith("col_") and value.strip()
    }
    try:
        save_import_mapping_overrides(
            batch,
            request.user,
            sheet_overrides=sheet_overrides,
            column_overrides=column_overrides,
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, gettext("Header mappings saved. Re-validation has been queued."))
    return redirect("compliance:catalog-import-detail", pk=batch.pk)


@login_required
@require_POST
def catalog_import_confirm(request: HttpRequest, pk) -> HttpResponse:
    if not can_manage_catalog_imports(request.user):
        raise PermissionDenied
    batch = get_object_or_404(SCFCatalogImport.objects.defer("source_content", "staged_bundle"), pk=pk)
    from compliance.services.scf_ui_import import confirm_xlsx_import

    try:
        confirm_xlsx_import(batch, request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request,
            gettext("Publication confirmed. The new SCF edition is being installed in the background."),
        )
    return redirect("compliance:catalog-import-detail", pk=batch.pk)
