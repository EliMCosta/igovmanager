from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.forms import (
    CatalogUploadForm,
)
from compliance.models import (
    CatalogImportStatus,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
)
from compliance.permissions import (
    can_import_catalog,
)
from compliance.services.catalog import create_catalog_import
from core.list_filters import PAGE_SIZE, apply_sort, filter_values, list_filter_context, search_filter
from core.models import BackgroundJob, JobStatus

from .view_helpers import _error_message, _page, compliance_access, login_required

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
            "can_import": can_import_catalog(request.user),
            "version": version,
            "source": source,
            **filters,
        },
    )


@compliance_access
def catalog_detail(request: HttpRequest, pk) -> HttpResponse:
    release = get_object_or_404(SCFCatalogRelease, pk=pk)
    controls = release.controls.select_related("domain", "parent")
    query = request.GET.get("q", "").strip()
    domain = request.GET.get("domain", "")
    if query:
        controls = controls.filter(Q(code__icontains=query) | Q(title__icontains=query))
    if domain:
        controls = controls.filter(domain_id__in=filter_values(request.GET, "domain"))
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "compliance/catalog_detail.html",
        {
            "release": release,
            "page": page,
            "query": query,
            "domain": domain,
            "domains": release.domains.all(),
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
def import_upload(request: HttpRequest) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    form = CatalogUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            batch = create_catalog_import(upload.read(), upload.name, request.user)
        except ValidationError as exc:
            form.add_error("file", _error_message(exc))
        else:
            BackgroundJob.enqueue(
                "compliance.catalog.validate",
                {"batch_id": str(batch.pk)},
                unique_key=f"compliance-catalog-validate:{batch.pk}",
                priority=20,
            )
            messages.success(request, gettext("CSV received. Validation has been sent to queue."))
            return redirect("management:scf-import-detail", pk=batch.pk)
    return render(
        request,
        "management/form.html",
        {
            "cancel_url": reverse("management:import-list"),
            "description": gettext("Send the official CSV for validation before the atomic import."),
            "eyebrow": gettext("Operation · Imports"),
            "form": form,
            "submit_label": gettext("Send to validation"),
            "title": gettext_lazy("Import SCF catalog"),
        },
    )


@login_required
def import_detail(request: HttpRequest, pk) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    batch = get_object_or_404(SCFCatalogImport.objects.select_related("uploaded_by"), pk=pk)
    confirmation_pending = (
        batch.status == CatalogImportStatus.VALIDATED
        and BackgroundJob.objects.filter(
            unique_key=f"compliance-catalog-import:{batch.pk}",
            status__in=[JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RETRY],
        ).exists()
    )
    return render(
        request,
        "management/scf_import_detail.html",
        {"batch": batch, "confirmation_pending": confirmation_pending},
    )


@login_required
@require_POST
def import_confirm(request: HttpRequest, pk) -> HttpResponse:
    if not can_import_catalog(request.user):
        raise PermissionDenied
    with transaction.atomic():
        batch = get_object_or_404(SCFCatalogImport.objects.select_for_update(), pk=pk)
        if batch.status != CatalogImportStatus.VALIDATED:
            messages.error(request, gettext("Import is not yet validated."))
        else:
            job, created = BackgroundJob.enqueue(
                "compliance.catalog.import",
                {"batch_id": str(batch.pk)},
                unique_key=f"compliance-catalog-import:{batch.pk}",
                priority=10,
            )
            if not created and job.status == JobStatus.DEAD:
                from governance.services.execution_authority import require_source_execution

                try:
                    require_source_execution(job)
                except ValidationError as exc:
                    messages.error(request, " ".join(exc.messages))
                    return redirect("management:scf-import-detail", pk=batch.pk)
                job.status = JobStatus.RETRY
                job.attempts = 0
                job.run_at = timezone.now()
                job.locked_at = None
                job.locked_by = ""
                job.finished_at = None
                job.save(
                    update_fields=[
                        "status",
                        "attempts",
                        "run_at",
                        "locked_at",
                        "locked_by",
                        "finished_at",
                        "updated_at",
                    ]
                )
            messages.success(request, gettext("Atomic import sent to the queue."))
    return redirect("management:scf-import-detail", pk=batch.pk)
