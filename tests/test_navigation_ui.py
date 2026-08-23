from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve, reverse

from governance.templatetags.govtic import nav_attrs


def _request_for(route_name, *, kwargs=None, query=None):
    path = reverse(route_name, kwargs=kwargs)
    request = RequestFactory().get(path, query or {})
    request.resolver_match = resolve(path)
    request.user = AnonymousUser()
    return request


def _render_management_base(route_name, *, kwargs=None):
    request = _request_for(route_name, kwargs=kwargs)
    return render_to_string(
        "management/base.html",
        {
            "request": request,
            "current_roles": [],
            "global_roles": [],
            "show_compliance_navigation": True,
            "unread_notifications": 0,
        },
    )


def test_nav_attrs_preserves_existing_contract_and_supports_base_classes():
    current = {"request": SimpleNamespace(resolver_match=SimpleNamespace(url_name="target"))}
    other = {"request": SimpleNamespace(resolver_match=SimpleNamespace(url_name="other"))}

    assert nav_attrs(current, "target") == 'class="active" aria-current="page"'
    assert nav_attrs(other, "target") == ""
    assert (
        nav_attrs(current, "target", base_class="nav-link")
        == 'class="nav-link active" aria-current="page"'
    )
    assert nav_attrs(other, "target", base_class="nav-link") == 'class="nav-link"'


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("public:services", None),
        ("public:service-detail", {"slug": "servico-publicado"}),
    ],
)
def test_public_navigation_marks_list_and_detail_as_current(route_name, kwargs):
    body = render_to_string("base.html", {"request": _request_for(route_name, kwargs=kwargs)})

    assert body.count('aria-current="page"') == 1
    assert (
        f'<a class="nav-link active" aria-current="page" href="{reverse("public:services")}">'
        "Serviços</a>"
    ) in body


def test_public_home_marks_the_brand_as_current():
    body = render_to_string("base.html", {"request": _request_for("public:home")})

    assert body.count('aria-current="page"') == 1
    assert 'class="navbar-brand d-flex align-items-center gap-2 active" aria-current="page"' in body


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("management:service-list", None),
        ("management:service-create", None),
        ("management:service-detail", {"pk": uuid4()}),
        ("management:service-edit", {"pk": uuid4()}),
    ],
)
def test_management_sidebar_keeps_parent_current_across_child_pages(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)

    assert body.count('aria-current="page"') == 1
    assert (
        f'<a class="active" aria-current="page" href="{reverse("management:service-list")}">'
        in body
    )


def test_notification_page_marks_the_topbar_destination_as_current():
    body = _render_management_base("management:notification-list")

    assert body.count('aria-current="page"') == 1
    assert (
        'class="notification-link active" aria-current="page" '
        f'href="{reverse("management:notification-list")}"'
    ) in body


@pytest.mark.parametrize(
    ("route_name", "kwargs", "target_route", "label"),
    [
        ("compliance:compliance-dashboard", None, "compliance:compliance-dashboard", "Painel"),
        (
            "compliance:program-control-edit",
            {"pk": uuid4()},
            "compliance:program-list",
            "Programas",
        ),
        ("compliance:control-detail", {"pk": uuid4()}, "compliance:catalog-list", "Catálogo SCF"),
        (
            "compliance:campaign-detail",
            {"pk": uuid4()},
            "compliance:campaign-list",
            "Campanhas",
        ),
        (
            "compliance:assessment-execute",
            {"pk": uuid4()},
            "compliance:assessment-list",
            "Avaliações",
        ),
        ("compliance:evidence-list", None, "compliance:evidence-list", "Evidências"),
        (
            "compliance:external-audit-diligence-extension-request",
            {"pk": uuid4()},
            "compliance:external-audit-engagement-list",
            "Auditorias externas",
        ),
        (
            "compliance:external-finding-create",
            {"report_pk": uuid4()},
            "compliance:external-report-list",
            "Relatórios externos",
        ),
        (
            "compliance:finding-deadline-extension-request",
            {"finding_pk": uuid4()},
            "compliance:finding-list",
            "Achados",
        ),
        (
            "compliance:report-request",
            {"program_pk": uuid4()},
            "compliance:report-list",
            "Relatórios",
        ),
    ],
)
def test_compliance_navigation_marks_each_route_family_current(
    route_name, kwargs, target_route, label
):
    request = _request_for(route_name, kwargs=kwargs)
    body = render_to_string("compliance/_nav.html", {"request": request})

    assert body.count('aria-current="page"') == 1
    assert (
        f'<a class="btn btn-sm btn-outline-primary compliance-nav-link active" aria-current="page" '
        f'href="{reverse(target_route)}">{label}</a>'
    ) in body


def test_pagination_distinguishes_current_page_from_disabled_controls():
    request = _request_for("management:service-list", query={"q": "rede", "page": 2})
    page = Paginator(range(25), 10).page(2)
    body = render_to_string(
        "management/_pagination.html",
        {"page": page},
        request=request,
    )

    assert body.count('aria-current="page"') == 1
    assert '<li class="page-item active" aria-current="page">' in body
    assert '<span class="page-link">Página 2 de 3</span>' in body
    assert "page-item active disabled" not in body
    assert '?q=rede&amp;page=1' in body
    assert '?q=rede&amp;page=3' in body

    first_page = Paginator(range(25), 10).page(1)
    first_body = render_to_string(
        "management/_pagination.html",
        {"page": first_page},
        request=request,
    )
    assert '<li class="page-item disabled"><a class="page-link" aria-disabled="true">Anterior</a>' in first_body
