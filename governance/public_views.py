from __future__ import annotations

import csv
import hashlib
import io
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import Max
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils.http import http_date

from governance.models import PublicationResource, PublishedSnapshot
from governance.services.publication import published_snapshots


def _cache_response(request: HttpRequest, response: HttpResponse, checksum: str = "") -> HttpResponse:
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
    latest = PublishedSnapshot.objects.filter(withdrawn_at__isnull=True).aggregate(value=Max("published_at"))[
        "value"
    ]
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
    services = list(service_snapshots[:6])
    contracts = list(published_snapshots(PublicationResource.CONTRACT))
    suppliers_count = published_snapshots(PublicationResource.SUPPLIER).count()
    institutional = published_snapshots(PublicationResource.PAGE).filter(publication__slug="inicio").first()
    context = {
        "services": services,
        "counts": {
            "services": service_count,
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
    return _cache_response(
        request,
        render(
            request,
            "public/resource_list.html",
            {"snapshots": snapshots, "resource_type": resource_type, "title": title, "query": query},
        ),
    )


def services(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.SERVICE, "Catálogo de serviços")


def suppliers(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.SUPPLIER, "Fornecedores")


def contracts(request: HttpRequest) -> HttpResponse:
    return resource_list(request, PublicationResource.CONTRACT, "Contratos")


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
    if request.headers.get("If-None-Match") == f'"{snapshot.checksum}"':
        return HttpResponse(status=304)
    response = render(
        request,
        "public/resource_detail.html",
        {"snapshot": snapshot, "resource_type": resource_type},
    )
    return _cache_response(request, response, snapshot.checksum)


def service_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.SERVICE, slug)


def supplier_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.SUPPLIER, slug)


def contract_detail(request: HttpRequest, slug: str) -> HttpResponse:
    return resource_detail(request, PublicationResource.CONTRACT, slug)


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
    context = {
        "count": len(contracts),
        "value": sum((_decimal(item.payload.get("current_value")) for item in contracts), Decimal("0")),
        "states": sorted(states.items()),
    }
    return _cache_response(request, render(request, "public/indicators.html", context))
