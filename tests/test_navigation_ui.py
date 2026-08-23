from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import URLResolver, get_resolver, resolve, reverse

from core.navigation import ROUTES, management_navigation_state
from governance.templatetags.govtic import management_nav_attrs, nav_attrs


def _request_for(route_name, *, kwargs=None, query=None):
    path = reverse(route_name, kwargs=kwargs)
    request = RequestFactory().get(path, query or {})
    request.resolver_match = resolve(path)
    request.user = AnonymousUser()
    return request


def _render_management_base(route_name, *, kwargs=None, extra=None):
    request = _request_for(route_name, kwargs=kwargs)
    context = {
        "request": request,
        "current_roles": [],
        "global_roles": [],
        "management_navigation": management_navigation_state(request),
        "show_compliance_navigation": True,
        "unread_notifications": 0,
    }
    context.update(extra or {})
    return render_to_string("management/base.html", context)


def _sidebar(body):
    return body[body.index('<aside class="sidebar"') : body.index("</aside>")]


def _breadcrumbs(body):
    start = body.index('<nav class="management-breadcrumbs"')
    return body[start : body.index("</nav>", start)]


def _namespaced_routes(patterns, namespaces=()):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            namespace = pattern.namespace or pattern.app_name
            yield from _namespaced_routes(
                pattern.url_patterns,
                (*namespaces, namespace) if namespace else namespaces,
            )
        elif pattern.name:
            yield ":".join(namespaces), pattern.name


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


def test_management_nav_attrs_uses_the_central_route_owner():
    current = {"management_navigation": {"item": "services"}}
    other = {"management_navigation": {"item": "processes"}}

    assert management_nav_attrs(current, "services") == 'class="active" aria-current="page"'
    assert management_nav_attrs(other, "services") == ""


def test_navigation_map_covers_every_management_and_compliance_route():
    application_routes = {
        route
        for route in _namespaced_routes(get_resolver().url_patterns)
        if route[0] in {"management", "compliance"}
    }

    assert application_routes == set(ROUTES)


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


def test_shared_layouts_declare_the_favicon():
    favicon = '<link rel="icon" href="/static/img/favicon.svg" type="image/svg+xml">'

    assert favicon in render_to_string("base.html", {"request": _request_for("public:home")})
    assert favicon in _render_management_base("management:dashboard")


def test_legacy_favicon_url_redirects_to_the_static_asset():
    response = Client().get("/favicon.ico")

    assert response.status_code == 301
    assert response["Location"] == "/static/img/favicon.svg"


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
    sidebar = _sidebar(body)

    assert sidebar.count('aria-current="page"') == 1
    assert (
        f'<a class="active" aria-current="page" href="{reverse("management:service-list")}">'
        in sidebar
    )
    assert sidebar.count('name="management-sections" open') == 1
    assert (
        '<details class="sidebar-section current-branch" name="management-sections" open>'
        "\n          <summary>Portfólio</summary>"
    ) in sidebar


def test_management_sections_are_collapsible_and_keep_the_existing_order():
    sidebar = _sidebar(_render_management_base("management:dashboard"))
    labels = (
        "<summary>Governança</summary>",
        "<summary>Gestão</summary>",
        "<summary>Portfólio</summary>",
        "<summary>Operação</summary>",
    )

    positions = [sidebar.index(label) for label in labels]
    assert positions == sorted(positions)
    assert sidebar.count('name="management-sections"') == 4
    assert sidebar.count('name="management-sections" open') == 0


def test_notification_page_marks_the_topbar_destination_as_current():
    body = _render_management_base("management:notification-list")

    assert (
        'class="notification-link active" aria-current="page" '
        f'href="{reverse("management:notification-list")}"'
    ) in body
    assert _breadcrumbs(body).count('aria-current="page"') == 1


@pytest.mark.parametrize(
    ("route_name", "kwargs", "branch", "target_route", "label"),
    [
        (
            "compliance:compliance-dashboard",
            None,
            "",
            "compliance:compliance-dashboard",
            "Visão geral",
        ),
        (
            "compliance:program-control-edit",
            {"pk": uuid4()},
            "",
            "compliance:program-list",
            "Programas e baselines",
        ),
        (
            "compliance:campaign-detail",
            {"pk": uuid4()},
            "compliance-assessment",
            "compliance:campaign-list",
            "Campanhas",
        ),
        (
            "compliance:assessment-execute",
            {"pk": uuid4()},
            "compliance-assessment",
            "compliance:assessment-list",
            "Avaliações",
        ),
        (
            "compliance:evidence-list",
            None,
            "compliance-assessment",
            "compliance:evidence-list",
            "Evidências",
        ),
        (
            "compliance:external-audit-diligence-extension-request",
            {"pk": uuid4()},
            "compliance-external-audit",
            "compliance:external-audit-engagement-list",
            "Auditorias e diligências",
        ),
        (
            "compliance:external-finding-create",
            {"report_pk": uuid4()},
            "compliance-external-audit",
            "compliance:external-report-list",
            "Relatórios recebidos",
        ),
        (
            "compliance:finding-deadline-extension-request",
            {"finding_pk": uuid4()},
            "compliance-results",
            "compliance:finding-list",
            "Achados e providências",
        ),
        (
            "compliance:report-request",
            {"program_pk": uuid4()},
            "compliance-results",
            "compliance:report-list",
            "Relatórios gerados",
        ),
    ],
)
def test_compliance_navigation_opens_the_current_hierarchy(
    route_name, kwargs, branch, target_route, label
):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)

    assert sidebar.count('aria-current="page"') == 1
    assert (
        f'<a class="active" aria-current="page" href="{reverse(target_route)}">{label}</a>'
        in sidebar
    )
    assert sidebar.count('name="management-sections" open') == 1
    assert '<summary>Gestão</summary>' in sidebar
    assert '<details class="sidebar-subsection current-branch" open>' in sidebar
    if branch:
        assert sidebar.count('name="compliance-sections" open') == 1
    else:
        assert sidebar.count('name="compliance-sections" open') == 0


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("compliance:catalog-list", None),
        ("compliance:catalog-detail", {"pk": uuid4()}),
        ("compliance:control-detail", {"pk": uuid4()}),
    ],
)
def test_catalog_navigation_is_owned_by_normatives(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)

    assert sidebar.count('aria-current="page"') == 1
    assert (
        f'<a class="active" aria-current="page" href="{reverse("management:normative-list")}">'
        in sidebar
    )
    assert (
        '<details class="sidebar-section current-branch" name="management-sections" open>'
        "\n          <summary>Governança</summary>"
    ) in sidebar
    assert '<details class="sidebar-subsection current-branch" open>' not in sidebar
    assert "Catálogo SCF" not in sidebar
    assert "Catálogo SCF" in _breadcrumbs(body)


def test_compliance_horizontal_navigation_is_removed():
    body = _render_management_base("compliance:compliance-dashboard")

    assert "compliance-nav" not in body
    assert "Áreas de conformidade" not in body


def test_contextual_creation_menu_uses_native_expansion_only_when_selection_is_needed():
    request = _request_for("compliance:campaign-list")
    multiple = render_to_string(
        "compliance/_creation_menu.html",
        {
            "label": "Nova campanha",
            "prompt": "Escolha o programa.",
            "options": [
                {"label": "P1", "description": "Institucional", "url": "/p1/"},
                {"label": "P2", "description": "Unidade", "url": "/p2/"},
            ],
        },
        request=request,
    )
    assert '<details class="creation-menu">' in multiple
    assert '<summary class="btn btn-primary">Nova campanha</summary>' in multiple
    assert 'href="/p1/"' in multiple
    assert 'href="/p2/"' in multiple

    single = render_to_string(
        "compliance/_creation_menu.html",
        {
            "label": "Nova campanha",
            "prompt": "Escolha o programa.",
            "options": [{"label": "P1", "description": "", "url": "/p1/"}],
        },
        request=request,
    )
    assert "<details" not in single
    assert '<a class="btn btn-primary" href="/p1/">Nova campanha</a>' in single


def test_sidebar_preserves_role_visibility_without_empty_sections():
    request = _request_for("management:publication-list")
    body = render_to_string(
        "management/base.html",
        {
            "request": request,
            "current_roles": [],
            "global_roles": [],
            "management_navigation": management_navigation_state(request),
            "show_compliance_navigation": False,
            "unread_notifications": 0,
        },
    )
    sidebar = _sidebar(body)

    assert "Conformidade" not in sidebar
    assert "Páginas institucionais" not in sidebar
    assert "Importações" not in sidebar
    assert "Fila de erros" not in sidebar
    assert "Integrações" not in sidebar
    assert "Cadastros auxiliares" not in sidebar
    assert "Auditoria" not in sidebar
    assert "Publicações" in sidebar
    assert "<summary>Operação</summary>" in sidebar


def test_breadcrumbs_use_dynamic_object_labels_and_link_to_the_parent_list():
    body = _render_management_base(
        "management:service-detail",
        kwargs={"pk": uuid4()},
        extra={"service": SimpleNamespace(name="Rede corporativa")},
    )
    breadcrumbs = _breadcrumbs(body)

    assert f'href="{reverse("management:dashboard")}">Área de gestão</a>' in breadcrumbs
    assert "<span>Portfólio</span>" in breadcrumbs
    assert f'href="{reverse("management:service-list")}">Serviços</a>' in breadcrumbs
    assert '<li aria-current="page">\n        <span>Rede corporativa</span>' in breadcrumbs


def test_compliance_breadcrumbs_show_the_full_nested_path():
    assessment = SimpleNamespace(
        program_control=SimpleNamespace(control=SimpleNamespace(code="AC-01"))
    )
    body = _render_management_base(
        "compliance:assessment-detail",
        kwargs={"pk": uuid4()},
        extra={"assessment": assessment},
    )
    breadcrumbs = _breadcrumbs(body)

    labels = (
        "Área de gestão",
        "Gestão",
        "Conformidade",
        "Avaliação de controles",
        "Avaliações",
        "AC-01",
    )
    positions = [breadcrumbs.index(label) for label in labels]
    assert positions == sorted(positions)
    assert breadcrumbs.count('aria-current="page"') == 1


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
    assert (
        '<li class="page-item disabled"><a class="page-link" aria-disabled="true">Anterior</a>'
        in first_body
    )
