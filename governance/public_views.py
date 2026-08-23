from __future__ import annotations

import csv
import hashlib
import io
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Max
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.http import content_disposition_header, http_date

from governance.models import (
    NormativeInstrument,
    NormativeRevision,
    NormativeRevisionState,
    NormativeVisibility,
    PublicationResource,
    PublishedSnapshot,
)
from governance.services.publication import published_snapshots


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
        response["Cache-Control"] = (
            f"public, max-age={settings.PUBLIC_CACHE_SECONDS}, stale-if-error=300, stale-while-revalidate=30"
        )
        response["Vary"] = "Accept-Encoding"
    if checksum:
        response["ETag"] = f'"{checksum}"'
    if include_last_modified:
        latest = PublishedSnapshot.objects.filter(withdrawn_at__isnull=True).aggregate(
            value=Max("published_at")
        )["value"]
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
    contracts = list(published_snapshots(PublicationResource.CONTRACT))
    suppliers_count = published_snapshots(PublicationResource.SUPPLIER).count()
    institutional = published_snapshots(PublicationResource.PAGE).filter(publication__slug="inicio").first()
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
    query = request.GET.get("q", "").strip().lower()
    if query:
        snapshots = [
            item
            for item in snapshots
            if query in item.publication.title.lower() or query in str(item.payload).lower()
        ]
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


def _public_normative_snapshots():
    public_ids = NormativeInstrument.objects.filter(visibility=NormativeVisibility.PUBLISHABLE).values("id")
    return published_snapshots(PublicationResource.NORMATIVE).filter(publication__resource_id__in=public_ids)


def normatives(request: HttpRequest) -> HttpResponse:
    snapshots = _public_normative_snapshots()
    query = request.GET.get("q", "").strip().lower()
    if query:
        snapshots = [
            item
            for item in snapshots
            if query in item.publication.title.lower() or query in str(item.payload).lower()
        ]
    page = Paginator(snapshots, 12).get_page(request.GET.get("page"))
    return _cache_response(
        request,
        render(
            request,
            "public/normative_list.html",
            {"snapshots": page, "page": page, "query": query},
        ),
    )


def contracts_csv(request: HttpRequest) -> HttpResponse:
    snapshots = list(published_snapshots(PublicationResource.CONTRACT))
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(["Contrato", "Fornecedor", "CNPJ", "Objeto", "Início", "Fim", "Valor", "Situação"])
    for snapshot in snapshots:
        data = snapshot.payload
        writer.writerow(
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
        )
    response = HttpResponse(
        b"\xef\xbb\xbf" + output.getvalue().encode(), content_type="text/csv; charset=utf-8"
    )
    response["Content-Disposition"] = 'attachment; filename="contratos-publicados.csv"'
    checksum = hashlib.sha256("".join(item.checksum for item in snapshots).encode()).hexdigest()
    return _cache_response(request, response, checksum)


def resource_detail(request: HttpRequest, resource_type: str, slug: str) -> HttpResponse:
    snapshot = (
        PublishedSnapshot.objects.filter(
            publication__resource_type=resource_type,
            publication__slug=slug,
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
            f"{item.publication.resource_id}:{item.publication.slug}:{item.checksum}"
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


def normative_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = _public_normative_snapshots().filter(publication__slug=slug).first()
    if not snapshot:
        raise Http404
    if request.headers.get("If-None-Match") == f'"{snapshot.checksum}"':
        return HttpResponse(status=304)
    return _cache_response(
        request,
        render(request, "public/normative_detail.html", {"snapshot": snapshot}),
        snapshot.checksum,
    )


def normative_download(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = _public_normative_snapshots().filter(publication__slug=slug).first()
    if not snapshot or not snapshot.payload.get("has_file"):
        raise Http404
    revision = get_object_or_404(
        NormativeRevision.objects.select_related("instrument"),
        pk=snapshot.payload.get("revision_id"),
        instrument_id=snapshot.publication.resource_id,
        source_sha256=snapshot.payload.get("source_sha256"),
    )
    if (
        revision.state == NormativeRevisionState.REVOKED
        or revision.instrument.visibility != NormativeVisibility.PUBLISHABLE
        or not revision.file
    ):
        raise Http404
    response = FileResponse(revision.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, revision.original_name or f"{revision.instrument.code}.pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "public, max-age=300"
    return response


def page_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = (
        published_snapshots(PublicationResource.PAGE)
        .filter(publication__slug=slug)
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
    contracts = list(published_snapshots(PublicationResource.CONTRACT))
    states: dict[str, int] = {}
    for item in contracts:
        state = item.payload.get("renewal_state") or "Sem informação"
        states[state] = states.get(state, 0) + 1
    indicator_snapshots = published_snapshots(PublicationResource.INDICATOR)
    query = request.GET.get("q", "").strip().lower()
    if query:
        indicator_snapshots = [
            item
            for item in indicator_snapshots
            if query in item.publication.title.lower()
            or query in str(item.payload).lower()
        ]
    page = Paginator(indicator_snapshots, 12).get_page(request.GET.get("page"))
    context = {
        "count": len(contracts),
        "value": sum((_decimal(item.payload.get("current_value")) for item in contracts), Decimal("0")),
        "states": sorted(states.items()),
        "indicators": page,
        "page": page,
        "query": query,
    }
    return _cache_response(request, render(request, "public/indicators.html", context))


def indicator_detail(request: HttpRequest, slug: str) -> HttpResponse:
    snapshot = (
        published_snapshots(PublicationResource.INDICATOR)
        .filter(publication__slug=slug)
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
