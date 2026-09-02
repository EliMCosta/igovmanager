from __future__ import annotations

import hashlib
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Max, Q
from django.http import FileResponse, Http404, HttpRequest, HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.http import content_disposition_header, http_date

from core.spreadsheets import safe_csv_writer
from governance.models import (
    GuidingDocument,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentVisibility,
    ICTPlanRevision,
    IndicatorManagementLevel,
    IndicatorNature,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningArtifactState,
    PublicationResource,
    PublishedSnapshot,
)
from governance.services.publication import published_snapshots

PUBLIC_SEARCH_MAX_LENGTH = 100
PUBLIC_SEARCH_MAX_RESULTS = 500
PUBLIC_AGGREGATE_MAX_ITEMS = 5_000
PUBLIC_CONTRACT_EXPORT_MAX_ITEMS = 10_000


class _CsvEcho:
    def write(self, value):
        return value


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
    if query:
        snapshots = snapshots.filter(
            Q(title__icontains=query) | Q(search_text__icontains=query)
        )
    return snapshots[:PUBLIC_SEARCH_MAX_RESULTS]


def _invalid_search_response(request: HttpRequest) -> HttpResponse:
    return _cache_response(
        request,
        HttpResponse("A pesquisa não pode exceder 100 caracteres.", status=400),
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


def home(request: HttpRequest) -> HttpResponse:
    service_snapshots = published_snapshots(PublicationResource.SERVICE)
    service_count = service_snapshots.count()
    process_count = published_snapshots(PublicationResource.PROCESS).count()
    services = list(service_snapshots[:6])
    contracts = list(
        published_snapshots(PublicationResource.CONTRACT)[:PUBLIC_AGGREGATE_MAX_ITEMS]
    )
    suppliers_count = published_snapshots(PublicationResource.SUPPLIER).count()
    institutional = published_snapshots(PublicationResource.PAGE).filter(slug="inicio").first()
    context = {
        "services": services,
        "counts": {
            "services": service_count,
            "processes": process_count,
            "contracts": len(contracts),
            "suppliers": suppliers_count,
        },
        "portfolio_value": sum(
            (_decimal(item.payload.get("current_value")) for item in contracts), Decimal("0")
        ),
        "risk_count": sum(
            item.payload.get("renewal_state")
            in {"Iniciar renovação", "Renovação urgente", "Vencido", "Sem data"}
            for item in contracts
        ),
        "institutional": institutional,
    }
    return _cache_response(request, render(request, "public/home.html", context))


def resource_list(request: HttpRequest, resource_type: str, title: str) -> HttpResponse:
    snapshots = published_snapshots(resource_type)
    query = _public_query(request)
    if query is None:
        return _invalid_search_response(request)
    snapshots = _search_snapshots(snapshots, query)
    page = Paginator(snapshots, 12).get_page(request.GET.get("page"))
    return _cache_response(
        request,
        render(
            request,
            "public/resource_list.html",
            {
                "snapshots": page,
                "page": page,
                "resource_type": resource_type,
                "title": title,
                "query": query,
            },
        ),
    )


def services(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.SERVICE, "Catálogo de serviços")


def processes(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.PROCESS, "Catálogo de processos de TI")


def suppliers(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.SUPPLIER, "Fornecedores")


def contracts(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.CONTRACT, "Contratos")


def planning(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.PLAN, "Planejamento de TIC")


def _public_guiding_document_snapshots():
    public_ids = GuidingDocument.objects.filter(visibility=GuidingDocumentVisibility.PUBLISHABLE).values("id")
    return published_snapshots(PublicationResource.GUIDING_DOCUMENT).filter(publication__resource_id__in=public_ids)


def guiding_documents(request: HttpRequest) -> HttpResponse:
    snapshots = _public_guiding_document_snapshots()
    query = _public_query(request)
    if query is None:
        return _invalid_search_response(request)
    snapshots = _search_snapshots(snapshots, query)
    page = Paginator(snapshots, 12).get_page(request.GET.get("page"))
    return _cache_response(
        request,
        render(
            request,
            "public/guiding_document_list.html",
            {"snapshots": page, "page": page, "query": query},
        ),
    )


def contracts_csv(request: HttpRequest) -> HttpResponse:
    if request.GET:
        return _cache_response(
            request,
            HttpResponse("Esta exportação não aceita parâmetros de consulta.", status=400),
        )
    snapshots = published_snapshots(PublicationResource.CONTRACT)
    count = snapshots.count()
    if count > PUBLIC_CONTRACT_EXPORT_MAX_ITEMS:
        return _cache_response(
            request,
            HttpResponse("A exportação excede o limite de 10.000 contratos.", status=413),
        )
    writer = safe_csv_writer(_CsvEcho(), delimiter=";", lineterminator="\n")

    def rows():
        yield b"\xef\xbb\xbf"
        yield writer.writerow(
            ["Contrato", "Fornecedor", "CNPJ", "Objeto", "Início", "Fim", "Valor", "Situação"]
        ).encode("utf-8")
        for snapshot in snapshots.iterator(chunk_size=200):
            data = snapshot.payload
            yield writer.writerow(
                [
                    data.get("number", ""),
                    data.get("supplier", ""),
                    data.get("supplier_cnpj", ""),
                    data.get("object", ""),
                    data.get("start_date", ""),
                    data.get("end_date", ""),
                    data.get("current_value", ""),
                    data.get("status", ""),
                ]
            ).encode("utf-8")

    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="contratos-publicados.csv"'
    version = _public_corpus_last_modified()
    checksum = hashlib.sha256(f"contracts:{count}:{version}".encode()).hexdigest()
    return _cache_response(request, response, checksum)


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
            f"{item.publication.resource_id}:{item.slug}:{item.checksum}"
            for item in related_services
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
    snapshot = (
        published_snapshots(PublicationResource.PLAN)
        .filter(slug=slug)
        .first()
    )
    if not snapshot:
        raise Http404
    if request.headers.get("If-None-Match") == f'"{snapshot.checksum}"':
        return HttpResponse(status=304)
    history = snapshot.publication.snapshots.order_by("-revision")
    return _cache_response(
        request,
        render(
            request,
            "public/planning_detail.html",
            {"snapshot": snapshot, "history": history},
        ),
        snapshot.checksum,
    )


def planning_download(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = (
        published_snapshots(PublicationResource.PLAN)
        .filter(slug=slug)
        .first()
    )
    if not snapshot:
        raise Http404
    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan"),
        pk=snapshot.payload.get("plan_revision_id"),
        plan_id=snapshot.publication.resource_id,
        snapshot_sha256=snapshot.payload.get("snapshot_sha256"),
    )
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
    snapshot = (
        published_snapshots(PublicationResource.PAGE)
        .filter(slug=slug)
        .order_by("-revision")
        .first()
    )
    if not snapshot:
        raise Http404
    return _cache_response(
        request,
        render(request, "public/page_detail.html", {"snapshot": snapshot}),
        snapshot.checksum,
    )


def indicators(request: HttpRequest) -> HttpResponse:
    contracts = list(
        published_snapshots(PublicationResource.CONTRACT)[:PUBLIC_AGGREGATE_MAX_ITEMS]
    )
    states: dict[str, int] = {}
    for item in contracts:
        state = item.payload.get("renewal_state") or "Sem informação"
        states[state] = states.get(state, 0) + 1
    indicator_snapshots = published_snapshots(PublicationResource.INDICATOR)
    query = _public_query(request)
    if query is None:
        return _invalid_search_response(request)
    level = request.GET.get("level", "").strip()
    nature = request.GET.get("nature", "").strip()
    if level not in {"", *IndicatorManagementLevel.values}:
        level = ""
    if nature not in {"", *IndicatorNature.values}:
        nature = ""
    if level:
        indicator_snapshots = indicator_snapshots.filter(
            payload__management_level__code=level
        )
    if nature:
        indicator_snapshots = indicator_snapshots.filter(payload__nature__code=nature)
    indicator_snapshots = _search_snapshots(indicator_snapshots, query)
    page = Paginator(indicator_snapshots, 12).get_page(request.GET.get("page"))
    context = {
        "count": len(contracts),
        "value": sum((_decimal(item.payload.get("current_value")) for item in contracts), Decimal("0")),
        "states": sorted(states.items()),
        "indicators": page,
        "page": page,
        "query": query,
        "level": level,
        "nature": nature,
        "level_choices": IndicatorManagementLevel.choices,
        "nature_choices": IndicatorNature.choices,
    }
    return _cache_response(request, render(request, "public/indicators.html", context))


def indicator_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = (
        published_snapshots(PublicationResource.INDICATOR)
        .filter(slug=slug)
        .first()
    )
    if not snapshot:
        raise Http404
    if request.headers.get("If-None-Match") == f'"{snapshot.checksum}"':
        return HttpResponse(status=304)
    return _cache_response(
        request,
        render(request, "public/indicator_detail.html", {"snapshot": snapshot}),
        snapshot.checksum,
    )
