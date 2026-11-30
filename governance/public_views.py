from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Max, Q
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.http import content_disposition_header, http_date
from django.utils.translation import get_language, gettext

from core.spreadsheets import CsvEcho, safe_csv_writer
from governance.models import (
    GuidingDocument,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentVisibility,
    ICTPlanRevision,
    InstitutionalPage,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningArtifactState,
    PublicationResource,
    PublishedSnapshot,
)
from governance.services.publication import published_snapshots
from governance.snapshot_choices import payload_code, payload_label

PUBLIC_SEARCH_MAX_LENGTH = 100
PUBLIC_SEARCH_MAX_RESULTS = 500
PUBLIC_AGGREGATE_MAX_ITEMS = 5_000
PUBLIC_CONTRACT_EXPORT_MAX_ITEMS = 10_000


def _public_corpus_last_modified():
    values = PublishedSnapshot.objects.aggregate(
        published=Max("published_at"),
        withdrawn=Max("withdrawn_at"),
    )
    return max(filter(None, values.values()), default=None)


def _public_query(request: HttpRequest) -> str | None:
    query = request.GET.get("q", "").strip()
    if len(query) > PUBLIC_SEARCH_MAX_LENGTH:
        return None
    return query


def _search_snapshots(snapshots, query: str):
    """The matches, capped, and whether the cap cut some off."""
    if not query:
        return snapshots, False
    snapshots = snapshots.filter(Q(title__icontains=query) | Q(search_text__icontains=query))
    return snapshots[:PUBLIC_SEARCH_MAX_RESULTS], snapshots.count() > PUBLIC_SEARCH_MAX_RESULTS


def _invalid_search_response(request: HttpRequest, template_name: str, context: dict) -> HttpResponse:
    empty_page = Paginator([], 12).get_page(1)
    return _cache_response(
        request,
        render(
            request,
            template_name,
            {
                **context,
                "snapshots": empty_page,
                "page": empty_page,
                "query": request.GET.get("q", ""),
                "search_error": gettext("Search cannot exceed 100 characters."),
            },
            status=400,
        ),
    )


def _cache_response(
    request: HttpRequest,
    response: HttpResponse,
    checksum: str = "",
    *,
    include_last_modified: bool = True,
) -> HttpResponse:
    if request.user.is_authenticated:
        response["Cache-Control"] = "private, no-store"
        response["Vary"] = "Cookie"
    else:
        response["Cache-Control"] = f"public, max-age={settings.PUBLIC_CACHE_SECONDS}, must-revalidate"
        response["Vary"] = "Accept-Encoding"
    if checksum:
        response["ETag"] = f'"{checksum}"'
    if include_last_modified:
        latest = _public_corpus_last_modified()
        if latest:
            response["Last-Modified"] = http_date(latest.timestamp())
    return response


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _public_page_snapshots():
    active_ids = InstitutionalPage.objects.filter(active=True).values("id")
    return published_snapshots(PublicationResource.PAGE).filter(publication__resource_id__in=active_ids)


def home(request: HttpRequest) -> HttpResponse:
    from core.module_access import availability_for_request

    availability = availability_for_request(request)
    service_snapshots = published_snapshots(PublicationResource.SERVICE)
    service_count = service_snapshots.count()
    process_count = published_snapshots(PublicationResource.PROCESS).count()
    services = list(service_snapshots[:6])
    contract_snapshots = published_snapshots(PublicationResource.CONTRACT)
    contract_count = contract_snapshots.count()
    contracts = list(contract_snapshots[:PUBLIC_AGGREGATE_MAX_ITEMS])
    suppliers_count = published_snapshots(PublicationResource.SUPPLIER).count()
    institutional = (
        _public_page_snapshots().filter(slug="inicio").first() if availability.enabled("pages") else None
    )
    context = {
        "services": services,
        "counts": {
            "services": service_count,
            "processes": process_count,
            "contracts": contract_count,
            "suppliers": suppliers_count,
        },
        "portfolio_value": sum(
            (_decimal(item.payload.get("current_value")) for item in contracts), Decimal("0")
        ),
        "institutional": institutional,
        "portfolio_value_cap": PUBLIC_AGGREGATE_MAX_ITEMS if contract_count > len(contracts) else 0,
    }
    return _cache_response(request, render(request, "public/home.html", context))


def resource_list(request: HttpRequest, resource_type: str, title: str, description: str) -> HttpResponse:
    snapshots = (
        _public_page_snapshots()
        if resource_type == PublicationResource.PAGE
        else published_snapshots(resource_type)
    )
    query = _public_query(request)
    if query is None:
        return _invalid_search_response(
            request,
            "public/resource_list.html",
            {"resource_type": resource_type, "title": title, "description": description},
        )
    empty_plan_catalog = resource_type == PublicationResource.PLAN and not snapshots.exists()
    if resource_type == PublicationResource.SERVICE and request.GET.get("sort") == "-title":
        sort = "-title"
        snapshots = snapshots.order_by("-title", "pk")
    else:
        sort = "title"
    snapshots, truncated = _search_snapshots(snapshots, query)
    page = Paginator(snapshots, 12).get_page(request.GET.get("page"))
    return _cache_response(
        request,
        render(
            request,
            "public/resource_list.html",
            {
                "truncated": truncated,
                "max_results": PUBLIC_SEARCH_MAX_RESULTS,
                "snapshots": page,
                "page": page,
                "resource_type": resource_type,
                "empty_plan_catalog": empty_plan_catalog,
                "sort": sort,
                "title": title,
                "description": description,
                "query": query,
                "open_data": next(
                    (key for key, value in OPEN_DATA_RESOURCES.items() if value == resource_type), None
                ),
            },
        ),
    )


def services(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.SERVICE,
        gettext("Service catalog"),
        gettext(
            "IT services the organization offers, with their audience, availability and how to request them."
        ),
    )


def processes(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.PROCESS,
        gettext("Catalog of IT processes"),
        gettext("How IT work is organized: each process with its purpose and category."),
    )


def suppliers(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.SUPPLIER,
        gettext("Suppliers"),
        gettext("Companies that provide IT goods and services, with their tax identifier and status."),
    )


def contracts(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.CONTRACT,
        gettext("Contracts"),
        gettext("IT contracts with their supplier, object and term."),
    )


def planning(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.PLAN,
        gettext("IT planning"),
        gettext("Approved IT plans with their scope and validity period."),
    )


def pages(request: HttpRequest) -> HttpResponse:
    return resource_list(
        request,
        PublicationResource.PAGE,
        gettext("Institutional pages"),
        gettext("What the organization publishes about how it governs ICT."),
    )


def _public_guiding_document_snapshots():
    public_ids = GuidingDocument.objects.filter(visibility=GuidingDocumentVisibility.PUBLISHABLE).values("id")
    return published_snapshots(PublicationResource.GUIDING_DOCUMENT).filter(
        publication__resource_id__in=public_ids
    )


def guiding_documents(request: HttpRequest) -> HttpResponse:
    snapshots = _public_guiding_document_snapshots()
    query = _public_query(request)
    if query is None:
        return _invalid_search_response(request, "public/guiding_document_list.html", {})
    snapshots, truncated = _search_snapshots(snapshots, query)
    page = Paginator(snapshots, 12).get_page(request.GET.get("page"))
    return _cache_response(
        request,
        render(
            request,
            "public/guiding_document_list.html",
            {
                "snapshots": page,
                "page": page,
                "query": query,
                "truncated": truncated,
                "max_results": PUBLIC_SEARCH_MAX_RESULTS,
            },
        ),
    )


def contracts_csv(request: HttpRequest) -> HttpResponse:
    if request.GET:
        return _cache_response(
            request,
            HttpResponse(gettext("This export does not accept query parameters."), status=400),
        )
    snapshots = published_snapshots(PublicationResource.CONTRACT)
    count = snapshots.count()
    if count > PUBLIC_CONTRACT_EXPORT_MAX_ITEMS:
        return _cache_response(
            request,
            HttpResponse(gettext("Exports exceed the limit of 10,000 contracts."), status=413),
        )
    writer = safe_csv_writer(CsvEcho(), delimiter=";", lineterminator="\n")

    def rows():
        yield b"\xef\xbb\xbf"
        yield writer.writerow(
            [
                gettext("Contract"),
                gettext("Supplier"),
                gettext("Tax identifier"),
                gettext("Issuing country"),
                gettext("Subject matter"),
                gettext("Start"),
                gettext("End"),
                gettext("Amount"),
                gettext("Status"),
            ]
        ).encode("utf-8")
        for snapshot in snapshots.iterator(chunk_size=200):
            data = snapshot.payload
            yield writer.writerow(
                [
                    data.get("number", ""),
                    data.get("supplier", ""),
                    data.get("supplier_cnpj", ""),
                    data.get("supplier_tax_country", ""),
                    data.get("object", ""),
                    data.get("start_date", ""),
                    data.get("end_date", ""),
                    data.get("current_value", ""),
                    str(payload_label("status", data.get("status", ""), PublicationResource.CONTRACT)),
                ]
            ).encode("utf-8")

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="published-contracts.csv"'
    version = _public_corpus_last_modified()
    checksum = hashlib.sha256(f"contracts:{count}:{version}:{get_language()}".encode()).hexdigest()
    return _cache_response(request, response, checksum, include_last_modified=False)


# Internal state some older snapshots still carry; the portal never shows it.
INTERNAL_PAYLOAD_KEYS = {"renewal_state"}
OPEN_DATA_CHOICE_KEYS = {"category", "criticality", "lifecycle", "service_type", "status"}

OPEN_DATA_RESOURCES = {
    "services": PublicationResource.SERVICE,
    "processes": PublicationResource.PROCESS,
    "suppliers": PublicationResource.SUPPLIER,
    "contracts": PublicationResource.CONTRACT,
}
OPEN_DATA_MODULE_KEYS = {
    "services": "services",
    "processes": "processes",
    "suppliers": "suppliers",
    "contracts": "contracts-register",
}


def _open_data_value(value):
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return "" if value is None else value


def open_data(request: HttpRequest, resource: str, extension: str) -> HttpResponse:
    """Every published record of a public list as CSV or JSON, straight from its snapshot."""
    from core.module_access import availability_for_request

    resource_type = OPEN_DATA_RESOURCES.get(resource)
    if resource_type is None or extension not in {"csv", "json"}:
        raise Http404
    if not availability_for_request(request).enabled(OPEN_DATA_MODULE_KEYS[resource]):
        raise Http404
    if request.GET:
        return _cache_response(
            request,
            HttpResponse(gettext("This export does not accept query parameters."), status=400),
        )
    snapshots = published_snapshots(resource_type)
    count = snapshots.count()
    if count > PUBLIC_CONTRACT_EXPORT_MAX_ITEMS:
        return _cache_response(
            request,
            HttpResponse(gettext("Exports exceed the limit of 10,000 records."), status=413),
        )
    # A snapshot holds codes; older ones hold labels in the preparer's language: export codes for both.
    code = lru_cache(payload_code)
    records = [
        {
            "slug": snapshot.slug,
            "title": snapshot.title,
            "published_at": snapshot.published_at.isoformat() if snapshot.published_at else "",
            # Internal id lists (e.g. a process's linked services) may name unpublished records.
            **{
                key: code(key, value, resource_type) if key in OPEN_DATA_CHOICE_KEYS else value
                for key, value in snapshot.payload.items()
                if not key.endswith("_ids") and key not in INTERNAL_PAYLOAD_KEYS
            },
        }
        for snapshot in snapshots.iterator(chunk_size=200)
    ]
    version = _public_corpus_last_modified()
    checksum = hashlib.sha256(f"{resource}:{extension}:{count}:{version}".encode()).hexdigest()
    if extension == "json":
        response = HttpResponse(
            json.dumps({"resource": resource, "count": count, "records": records}, ensure_ascii=False),
            content_type="application/json; charset=utf-8",
        )
    else:
        columns = ["slug", "title", "published_at"]
        columns += sorted({key for record in records for key in record} - set(columns))
        output = CsvEcho()
        writer = safe_csv_writer(output, delimiter=";", lineterminator="\n")
        lines = [writer.writerow(columns)]
        lines += [
            writer.writerow([_open_data_value(record.get(key)) for key in columns]) for record in records
        ]
        response = HttpResponse(
            ("\ufeff" + "".join(lines)).encode("utf-8"), content_type="text/csv; charset=utf-8"
        )
    response["Content-Disposition"] = content_disposition_header(True, f"{resource}.{extension}")
    return _cache_response(request, response, checksum, include_last_modified=False)


def accessibility(request: HttpRequest) -> HttpResponse:
    return _cache_response(request, render(request, "public/accessibility.html"), include_last_modified=False)


def resource_detail(request: HttpRequest, resource_type: str, slug: str) -> HttpResponse:
    snapshot = (
        PublishedSnapshot.objects.filter(
            publication__resource_type=resource_type,
            slug=slug,
            withdrawn_at__isnull=True,
        )
        .select_related("publication")
        .order_by("-revision")
        .first()
    )
    if not snapshot:
        raise Http404
    related_services = []
    checksum = snapshot.checksum
    include_last_modified = True
    if resource_type == PublicationResource.PROCESS:
        related_services = list(
            published_snapshots(PublicationResource.SERVICE)
            .filter(publication__resource_id__in=snapshot.payload.get("service_ids", []))
            .order_by("publication__resource_id")
        )
        checksum_parts = [snapshot.checksum]
        checksum_parts.extend(
            f"{item.publication.resource_id}:{item.slug}:{item.checksum}" for item in related_services
        )
        checksum = hashlib.sha256("\0".join(checksum_parts).encode()).hexdigest()
        # The representation includes independently published services. Its ETag is authoritative;
        # a global Last-Modified timestamp cannot safely describe withdrawals or slug changes.
        include_last_modified = False
    if request.headers.get("If-None-Match") == f'"{checksum}"':
        return HttpResponse(status=304)
    response = render(
        request,
        "public/resource_detail.html",
        {
            "snapshot": snapshot,
            "resource_type": resource_type,
            "related_services": related_services,
        },
    )
    return _cache_response(
        request,
        response,
        checksum,
        include_last_modified=include_last_modified,
    )


def service_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.SERVICE, slug)


def process_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.PROCESS, slug)


def supplier_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.SUPPLIER, slug)


def contract_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.CONTRACT, slug)


def guiding_document_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = _public_guiding_document_snapshots().filter(slug=slug).first()
    if not snapshot:
        raise Http404
    if request.headers.get("If-None-Match") == f'"{snapshot.checksum}"':
        return HttpResponse(status=304)
    return _cache_response(
        request,
        render(request, "public/guiding_document_detail.html", {"snapshot": snapshot}),
        snapshot.checksum,
    )


def guiding_document_download(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = _public_guiding_document_snapshots().filter(slug=slug).first()
    if not snapshot or not snapshot.payload.get("has_file"):
        raise Http404
    revision = get_object_or_404(
        GuidingDocumentRevision.objects.select_related("document"),
        pk=snapshot.payload.get("revision_id"),
        document_id=snapshot.publication.resource_id,
        source_sha256=snapshot.payload.get("source_sha256"),
    )
    if (
        revision.state == GuidingDocumentRevisionState.REVOKED
        or revision.document.visibility != GuidingDocumentVisibility.PUBLISHABLE
        or not revision.file
    ):
        raise Http404
    response = FileResponse(revision.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, revision.original_name or f"{revision.document.code}.pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "no-store"
    return response


def planning_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = published_snapshots(PublicationResource.PLAN).filter(slug=slug).first()
    if not snapshot:
        raise Http404
    checksum = hashlib.sha256(f"internal-indicators-v1:{snapshot.checksum}".encode()).hexdigest()
    if request.headers.get("If-None-Match") == f'"{checksum}"':
        return HttpResponse(status=304)
    history = snapshot.publication.snapshots.order_by("-revision")
    return _cache_response(
        request,
        render(
            request,
            "public/planning_detail.html",
            {"snapshot": snapshot, "history": history},
        ),
        checksum,
    )


def planning_download(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = published_snapshots(PublicationResource.PLAN).filter(slug=slug).first()
    if not snapshot:
        raise Http404
    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan"),
        pk=snapshot.payload.get("plan_revision_id"),
        plan_id=snapshot.publication.resource_id,
        snapshot_sha256=snapshot.payload.get("snapshot_sha256"),
    )
    # Previously generated or signed PDFs may contain indicators in their immutable source.
    if revision.snapshot.get("public", {}).get("indicators"):
        raise Http404
    artifact = get_object_or_404(
        PlanningArtifact,
        pk=snapshot.payload.get("artifact_id"),
        plan_revision=revision,
        sha256=snapshot.payload.get("artifact_sha256"),
        kind__in={
            PlanningArtifactKind.GENERATED_PUBLIC,
            PlanningArtifactKind.SIGNED_PUBLIC,
        },
        state=PlanningArtifactState.READY,
    )
    if not artifact.file:
        raise Http404
    etag = f'"{artifact.sha256}"'
    if request.headers.get("If-None-Match") == etag:
        return HttpResponse(status=304)
    response = FileResponse(artifact.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True,
        artifact.filename or f"{revision.plan.slug}.pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["ETag"] = etag
    response["Cache-Control"] = "no-store"
    return response


def page_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = _public_page_snapshots().filter(slug=slug).order_by("-revision").first()
    if not snapshot:
        raise Http404
    return _cache_response(
        request,
        render(request, "public/page_detail.html", {"snapshot": snapshot}),
        snapshot.checksum,
    )


def indicators(request: HttpRequest) -> HttpResponse:
    raise Http404


def indicator_detail(request: HttpRequest, slug: str) -> HttpResponse:
    raise Http404
