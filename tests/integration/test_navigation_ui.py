from __future__ import annotations

import ast
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import URLResolver, get_resolver, resolve, reverse

from core.models import AccessRole, Capability, Role, RoleAssignment
from core.navigation import (
    ITEMS,
    NAVIGABLE_LIST_DESTINATIONS,
    OVERVIEW_SECTIONS,
    ROUTES,
    SECTION_ICONS,
    command_palette_destinations,
    management_navigation_state,
    pinned_navigation,
    sidebar_navigation,
)
from core.unit_scope import UnitOption
from governance.models import GovernanceSettings
from governance.templatetags.govtic import management_nav_attrs, nav_attrs
from tests.support.paths import REPO_ROOT as REPO_ROOT

CONTEXTUAL_LISTS = {
    "management:architecture-list": {"kind": "elements"},
    "management:planning-value-list": {"kind": "needs"},
    "management:process-execution-list": {"key": "guiding-documents"},
    "management:service-management-list": {"kind": "improvements"},
}


def _request_for(route_name, *, kwargs=None, query=None):
    path = reverse(route_name, kwargs=kwargs)
    request = RequestFactory().get(path, query or {})
    request.resolver_match = resolve(path)
    request.user = AnonymousUser()
    request.organization_settings = GovernanceSettings()
    return request


def _render_management_base(route_name, *, kwargs=None, extra=None):
    request = _request_for(route_name, kwargs=kwargs)
    context = {
        "request": request,
        "current_roles": [],
        "global_roles": [],
        "show_compliance_navigation": True,
        "unread_notifications": 0,
    }
    context.update(extra or {})
    context["management_navigation"] = management_navigation_state(
        request,
        compliance_access=context["show_compliance_navigation"],
    )
    context["management_pinned"] = pinned_navigation(
        context["management_navigation"],
        compliance_access=context["show_compliance_navigation"],
    )
    # Unit-level items stay visible; global-only items need a listed global capability.
    global_capabilities = set(context.get("global_capabilities", ()))
    context["management_sidebar"] = sidebar_navigation(
        context["management_navigation"],
        compliance_access=context["show_compliance_navigation"],
        allows=lambda capability, action, global_only: not global_only or capability in global_capabilities,
    )
    return render_to_string("management/base.html", context)


def _sidebar(body):
    return body[body.index('<aside class="sidebar"') : body.index("</aside>")]


@pytest.mark.django_db
@pytest.mark.parametrize("superuser", [False, True])
def test_configuration_only_home_prioritizes_settings(client, user_factory, superuser):
    from urllib.parse import urlsplit

    user = user_factory(role=Role.ADMIN, superuser=superuser)
    client.force_login(user)
    if superuser:
        from django.utils import timezone

        from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
        from core.models import TotpCredential

        TotpCredential.objects.create(user=user, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
        session = client.session
        session[MFA_VERIFIED_USER_SESSION_KEY] = str(user.pk)
        session.save()
    response = client.get(reverse("management:index"), follow=True)
    assert response.status_code == 200
    assert urlsplit(response.redirect_chain[-1][0]).path == reverse("management:settings-overview")
    assert response.context["settings_first_navigation"]
    assert [item["key"] for item in response.context["management_pinned"]] == ["settings", "tasks"]
    assert response.context["management_sidebar"] == []
    sidebar = _sidebar(response.content.decode())
    assert sidebar.index(reverse("management:settings-overview")) < sidebar.index(
        reverse("management:task-list")
    )
    assert 'class="sidebar-settings' not in sidebar
    assert reverse("management:governance-overview") not in sidebar
    assert reverse("management:unit-list") in response.content.decode()
    assert reverse("management:governance-profile-edit") in response.content.decode()
    settings_entries = [
        entry
        for entry in response.context["command_palette_entries"]
        if urlsplit(entry["url"]).path == reverse("management:settings-overview")
    ]
    assert len(settings_entries) == 1
    for route in ("management:task-list", "management:user-list"):
        page = client.get(reverse(route))
        assert page.status_code == 200
        pinned = page.context["management_pinned"]
        assert pinned[0]["active"] is (route == "management:user-list")
        assert pinned[1]["active"] is (route == "management:task-list")
    assert 'aria-current="location"' in _sidebar(page.content.decode())


@pytest.mark.django_db
@pytest.mark.parametrize("admin", [False, True])
def test_business_roles_retain_tasks_home_and_navigation(client, user_factory, unit, admin):
    from urllib.parse import urlsplit

    user = user_factory(role=Role.ADMIN if admin else None)
    RoleAssignment.objects.create(user=user, role_id=Role.PROJECT_MANAGER, unit=unit)
    client.force_login(user)
    response = client.get(reverse("management:index"), follow=True)
    assert response.status_code == 200
    assert urlsplit(response.redirect_chain[-1][0]).path == reverse("management:task-list")
    assert not response.context["settings_first_navigation"]
    assert [item["key"] for item in response.context["management_pinned"]] == ["tasks"]
    sidebar = _sidebar(response.content.decode())
    assert reverse("management:project-list") in sidebar
    assert ('class="sidebar-settings' in sidebar) is admin


@pytest.mark.django_db
def test_settings_home_uses_active_effective_permissions(client, user_factory):
    from urllib.parse import urlsplit

    from core.models import ModuleConfiguration

    user = user_factory(role=None)
    client.force_login(user)
    assert urlsplit(client.get(reverse("management:index")).url).path == reverse("management:task-list")
    role = AccessRole.objects.create(code="SETTINGS_ONLY", name="Settings only")
    role.capabilities.set(Capability.objects.filter(code="settings.units.read"))
    assert role.capabilities.exists()
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    retired = AccessRole.objects.create(code="RETIRED_BUSINESS", name="Retired", active=False)
    retired.capabilities.set(Capability.objects.filter(code="portfolio.projects.read"))
    assert retired.capabilities.exists()
    RoleAssignment.objects.create(user=user, role=retired, unit=None)
    ModuleConfiguration.objects.create(disabled_keys=["section-governance", "section-management"])
    response = client.get(reverse("management:index"), follow=True)
    assert response.status_code == 200
    assert urlsplit(response.redirect_chain[-1][0]).path == reverse("management:settings-overview")
    assert [item["key"] for item in response.context["management_pinned"]] == ["settings"]


@pytest.mark.parametrize(
    ("route_name", "current"),
    [
        ("management:index", None),
        ("management:settings-overview", "page"),
        ("management:user-list", "location"),
        ("management:integration-list", "location"),
        ("management:reference-value-list", "location"),
    ],
)
def test_settings_gear_links_to_overview_and_marks_current_section(route_name, current):
    sidebar = _sidebar(
        _render_management_base(
            route_name,
            extra={"show_settings_navigation": True},
        )
    )
    footer = sidebar[sidebar.index('<div class="sidebar-footer">') :]
    gear = re.search(r'<a class="sidebar-settings[^>]+>', footer).group()
    assert f'href="{reverse("management:settings-overview")}"' in gear
    assert 'aria-label="Configurações"' in gear
    assert "data-ui-tooltip" in gear
    assert "#settings" in footer
    assert "<summary>Configurações</summary>" not in sidebar
    if current:
        assert f'aria-current="{current}"' in gear
        assert 'class="sidebar-settings active"' in gear
    else:
        assert "aria-current" not in gear
    assert 'name="management-sections"' not in sidebar
    assert sidebar.count('<details class="sidebar-section') == 4


def test_settings_gear_hidden_without_permission():
    sidebar = _sidebar(
        _render_management_base(
            "management:index",
            extra={"show_settings_navigation": False},
        )
    )
    assert "sidebar-settings" not in sidebar
    assert reverse("management:settings-overview") not in sidebar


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
    assert nav_attrs(current, "target", base_class="ui-tab") == 'class="ui-tab active" aria-current="page"'
    assert nav_attrs(other, "target", base_class="ui-tab") == 'class="ui-tab"'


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


def test_every_html_list_route_has_a_registered_navigation_destination():
    list_routes = {
        f"{namespace}:{name}"
        for namespace, name in _namespaced_routes(get_resolver().url_patterns)
        if namespace in {"management", "compliance"} and name.endswith("-list")
    }

    assert list_routes == NAVIGABLE_LIST_DESTINATIONS


@pytest.mark.django_db
def test_every_internal_list_keeps_combinable_filter_controls_visible(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    data_role = AccessRole.objects.create(code="ALL_LIST_READ", name="Leitura das listas")
    data_role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=admin, role=data_role, unit=None)
    client.force_login(admin)

    for route_name in sorted(NAVIGABLE_LIST_DESTINATIONS):
        if route_name in CONTEXTUAL_LISTS:
            continue  # These lists select their scope in the URL, checked below.
        response = client.get(reverse(route_name))
        assert response.status_code == 200, route_name
        body = response.content.decode()
        get_forms = re.findall(
            r'<form\b(?=[^>]*\bmethod="get")[^>]*>(.*?)</form>',
            body,
            flags=re.DOTALL,
        )
        assert get_forms, f"{route_name} não exibe controles de filtro após a limpeza"
        assert any(len(re.findall(r'\bname="[^"]+"', form)) >= 2 for form in get_forms), (
            f"{route_name} não permite combinar critérios de filtro"
        )


@pytest.mark.django_db
@pytest.mark.parametrize(("route_name", "kwargs"), CONTEXTUAL_LISTS.items())
def test_contextual_lists_keep_search_and_navigation(client, user_factory, route_name, kwargs):
    reader = user_factory(role=None)
    data_role = AccessRole.objects.create(code="CONTEXT_LIST_READ", name="Leitura contextual")
    data_role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=reader, role=data_role, unit=None)
    client.force_login(reader)
    response = client.get(reverse(route_name, kwargs=kwargs), {"q": "verification"})
    assert response.status_code == 200
    body = response.content.decode()
    assert re.search(r'<input\b(?=[^>]*\bname="q")(?=[^>]*\bvalue="verification")', body)
    assert 'aria-current="page"' in body


@pytest.mark.django_db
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
        f'<a class="ui-tab active" aria-current="page" href="{reverse("public:services")}">Serviços</a>'
    ) in body


@pytest.mark.django_db
def test_public_home_marks_the_brand_as_current():
    body = render_to_string("base.html", {"request": _request_for("public:home")})

    assert body.count('aria-current="page"') == 1
    assert 'class="public-brand flex items-center gap-2 active" aria-current="page"' in body


@pytest.mark.django_db
def test_shared_layouts_declare_the_favicon():
    favicon = '<link rel="icon" href="/static/img/favicon.svg" type="image/svg+xml">'

    assert favicon in render_to_string("base.html", {"request": _request_for("public:home")})
    assert favicon in _render_management_base("management:index")


def test_management_scope_selection_requires_explicit_apply():
    options = [UnitOption(str(uuid4()), "TIC — TIC"), UnitOption(str(uuid4()), "ADM — Administração")]
    body = _render_management_base("management:index", extra={"management_unit_scope": {"units": options}})
    start = body.index('<form class="analysis-selector-panel"')
    form = body[start : body.index("</form>", start)]
    assert 'name="scope_unit"' in form
    assert 'name="scope_mode"' in form
    assert 'type="submit"' in form
    assert "data-auto-submit" not in form
    assert "data-analysis-form" in form


def test_legacy_favicon_url_redirects_to_the_static_asset():
    response = Client().get("/favicon.ico")

    assert response.status_code == 302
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
    assert f'<a class="active" aria-current="page" href="{reverse("management:service-list")}">' in sidebar
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 1
    assert re.search(
        r'<details class="sidebar-section current-branch" open>\s*'
        r'<summary>.*?<span class="sidebar-label">Portfólio</span></summary>',
        sidebar,
    )


def test_management_sections_are_collapsible_and_keep_the_existing_order():
    sidebar = _sidebar(_render_management_base("management:index"))
    labels = (
        ">Tarefas<",
        '<span class="sidebar-label">Governança</span>',
        '<span class="sidebar-label">Gestão</span>',
        '<span class="sidebar-label">Portfólio</span>',
        '<span class="sidebar-label">Operação</span>',
    )

    positions = [sidebar.index(label) for label in labels]
    assert positions == sorted(positions)
    assert 'name="management-sections"' not in sidebar
    assert sidebar.count('<details class="sidebar-section') == 4
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 0
    management = sidebar[
        sidebar.index('<span class="sidebar-label">Gestão</span>') : sidebar.index(
            '<span class="sidebar-label">Portfólio</span>'
        )
    ]
    assert ">Tarefas<" not in management
    nav = sidebar[sidebar.index("<nav ") : sidebar.index('<details class="sidebar-section')]
    assert f'href="{reverse("management:task-list")}">\n          <svg class="icon"' in nav
    assert "#inbox" in nav
    state = {"item": "dashboard", "area": "", "section": ""}
    pinned = pinned_navigation(state, compliance_access=True)
    destinations = command_palette_destinations(
        sidebar_navigation(state, compliance_access=True),
        show_settings=False,
        pinned=pinned,
    )
    assert [entry["label"] for entry in destinations[:2]] == ["Tarefas", "Visão geral"]
    assert destinations[0]["section"] == ""
    assert destinations[0]["url"] == reverse("management:task-list")


def test_task_pages_keep_tasks_pinned_and_leave_management_collapsed():
    request = RequestFactory().get(reverse("management:task-list"))
    request.resolver_match = resolve(request.path)
    assert management_navigation_state(request)["section"] == "management"
    body = _render_management_base("management:task-list")
    sidebar = _sidebar(body)
    breadcrumbs = _breadcrumbs(body)

    assert sidebar.count('aria-current="page"') == 1
    assert (f'<a class="active" aria-current="page" href="{reverse("management:task-list")}">') in sidebar
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 0
    assert 'class="sidebar-section current-branch"' not in sidebar
    assert "<span>Gestão</span>" not in breadcrumbs
    assert f'href="{reverse("management:task-list")}">Tarefas</a>' not in breadcrumbs
    assert '<li aria-current="page">\n        <span>Tarefas</span>' in breadcrumbs


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("management:planning-list", None),
        ("management:planning-cycle-detail", {"pk": uuid4()}),
        ("management:objective-list", None),
        ("management:objective-detail", {"pk": uuid4()}),
    ],
)
def test_planning_uses_one_navigation_entry_for_cycles_and_objectives(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)

    assert sidebar.count('aria-current="page"') == 1
    assert f'<a class="active" aria-current="page" href="{reverse("management:planning-list")}">' in sidebar
    assert "Objetivos estratégicos de TI" not in sidebar
    assert '<details class="sidebar-subsection current-branch" open>' not in sidebar
    breadcrumbs = _breadcrumbs(body)
    assert "Estratégia de TI" in breadcrumbs
    if route_name.startswith("management:objective"):
        assert "Objetivos estratégicos de TI" in breadcrumbs


def test_notification_page_marks_the_topbar_destination_as_current():
    body = _render_management_base("management:notification-list")

    assert (
        'class="notification-link active" aria-current="page" '
        f'href="{reverse("management:notification-list")}"'
    ) in body
    assert _breadcrumbs(body).count('aria-current="page"') == 1


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("compliance:program-list", None),
        ("compliance:program-control-edit", {"pk": uuid4()}),
        ("compliance:campaign-detail", {"pk": uuid4()}),
        ("compliance:assessment-execute", {"pk": uuid4()}),
        ("compliance:finding-reassess", {"pk": uuid4()}),
        ("compliance:evidence-list", None),
        ("compliance:external-audit-diligence-extension-request", {"pk": uuid4()}),
        ("compliance:external-finding-create", {"report_pk": uuid4()}),
        ("compliance:finding-deadline-extension-request", {"finding_pk": uuid4()}),
    ],
)
def test_compliance_uses_one_navigation_entry(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)

    assert sidebar.count('aria-current="page"') == 1
    assert f'<a class="active" aria-current="page" href="{reverse("compliance:program-list")}">' in sidebar
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 1
    assert '<span class="sidebar-label">Gestão</span>' in sidebar
    assert "<span>Conformidade</span>" in sidebar
    assert 'class="sidebar-subsection' not in sidebar
    assert 'class="sidebar-nav-branch' not in sidebar
    assert 'name="compliance-sections"' not in sidebar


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
        f'<a class="active" aria-current="page" href="{reverse("management:guiding-document-list")}">'
        in sidebar
    )
    assert re.search(
        r'<details class="sidebar-section current-branch" open>\s*'
        r'<summary>.*?<span class="sidebar-label">Governança</span></summary>',
        sidebar,
    )
    assert '<details class="sidebar-subsection current-branch" open>' not in sidebar
    assert "Catálogo SCF" not in sidebar
    assert "Catálogo SCF" in _breadcrumbs(body)


def test_compliance_horizontal_navigation_is_removed():
    body = _render_management_base("compliance:program-list")

    assert "compliance-nav" not in body
    assert "Áreas de conformidade" not in body


def test_planning_local_navigation_connects_cycles_and_objectives():
    body = _render_management_base("management:objective-list")

    assert 'aria-label="Navegação de Planejamento"' in body
    assert f'href="{reverse("management:planning-list")}">Ciclos e planos</a>' in body
    assert (
        f'class="active" aria-current="page" href="{reverse("management:objective-list")}">'
        "Objetivos estratégicos de TI</a>"
    ) in body
    assert '<details class="module-navigation-mobile">' in body


@pytest.mark.parametrize(
    ("route_name", "kwargs", "perspective", "current"),
    [
        ("planning-tactical-list", {}, "", "tactical-planning"),
        ("planning-tactical-detail", {"plan_pk": uuid4()}, "", "tactical-planning"),
        ("planning-cycle-edit", {"pk": uuid4()}, "tactical", "tactical-planning"),
        ("planning-value-list", {"kind": "needs"}, "", "planning-value"),
        ("planning-value-list", {"kind": "streams"}, "", "planning-value"),
        ("planning-value-detail", {"kind": "needs", "pk": uuid4()}, "", "planning-value"),
        ("planning-value-create", {"kind": "needs"}, "", "planning-value"),
    ],
)
def test_tactical_navigation_keeps_plans_and_needs_in_the_tactical_workspace(
    route_name, kwargs, perspective, current
):
    from core.module_access import ModuleAvailability

    request = _request_for(f"management:{route_name}", kwargs=kwargs)
    request.planning_perspective = perspective
    request.module_availability = ModuleAvailability()
    navigation = management_navigation_state(request)["local_navigation"]
    links = navigation["primary"]
    assert [link["url"] for link in links] == [
        reverse("management:planning-tactical-list"),
        reverse("management:planning-value-list", args=["needs"]),
    ]
    assert [link["key"] for link in links if link["active"]] == [current]
    assert [link["key"] for link in links if link["mobile_current"]] == [current]
    body = render_to_string("management/_local_navigation.html", {"navigation": navigation})
    assert "Demandas e valor" in body
    assert "Objetivos estratégicos de TI" not in body
    assert body.count('aria-current="page"') == 2  # Desktop and mobile each identify one destination.

    for disabled in ("tactical-planning", "planning-cycles"):
        availability = ModuleAvailability([disabled])
        assert all(not availability.url_enabled(link["url"]) for link in links)
        request.module_availability = availability
        assert not management_navigation_state(request)["local_navigation"]["primary"]


@pytest.mark.parametrize(
    ("route_name", "expected_links"),
    [
        (
            "compliance:campaign-list",
            ("compliance:campaign-list", "compliance:assessment-list", "compliance:evidence-list"),
        ),
        (
            "compliance:external-report-list",
            (
                "compliance:external-audit-engagement-list",
                "compliance:external-report-list",
            ),
        ),
        (
            "compliance:finding-list",
            ("compliance:finding-list",),
        ),
    ],
)
def test_compliance_local_navigation_reaches_every_contextual_list(route_name, expected_links):
    body = _render_management_base(route_name)

    assert 'aria-label="Navegação de Conformidade"' in body
    assert ('aria-label="Seção atual de Conformidade"' in body) == (len(expected_links) > 1)
    for destination in expected_links:
        assert f'href="{reverse(destination)}"' in body


def test_compliance_programs_expose_the_persistent_local_navigation():
    body = _render_management_base("compliance:program-list")

    assert 'aria-label="Navegação de Conformidade"' in body
    assert (
        f'class="active" aria-current="page" href="{reverse("compliance:program-list")}">Programas</a>'
    ) in body

    local = body.split('aria-label="Navegação de Conformidade"', 1)[1].split("</nav>", 1)[0]
    assert "Visão geral" not in local


@pytest.mark.parametrize("route", ["test-revisions", "finding-disposition"])
def test_compliance_review_forms_keep_local_selection_and_parent_breadcrumbs(route):
    program = SimpleNamespace(pk=uuid4(), code="PRG-NAV")
    baseline = SimpleNamespace(pk=uuid4(), revision=3, program=program, program_id=program.pk)
    finding = SimpleNamespace(pk=uuid4(), title="Falha do controle")
    test = SimpleNamespace(program_control=SimpleNamespace(baseline=baseline, baseline_id=baseline.pk))
    body = _render_management_base(
        "compliance:" + route,
        kwargs={"pk": uuid4()},
        extra={"test": test, "finding": finding},
    )
    label, destination = (
        ("Programas", "compliance:program-list")
        if route == "test-revisions"
        else ("Resultados", "compliance:finding-list")
    )
    desktop = body.index('<div class="module-navigation-desktop">')
    mobile = body.index('<details class="module-navigation-mobile">', desktop)
    for navigation in (body[desktop:mobile], body[mobile : body.index("</details>", mobile)]):
        assert navigation.count('aria-current="page"') == 1
        assert f'class="active" aria-current="page" href="{reverse(destination)}">{label}</a>' in navigation
    breadcrumbs = _breadcrumbs(body)
    if route == "test-revisions":
        assert f'href="{reverse("compliance:program-detail", args=[program.pk])}">PRG-NAV</a>' in breadcrumbs
        assert (
            f'href="{reverse("compliance:baseline-detail", args=[baseline.pk])}">Linha de base r3</a>'
            in breadcrumbs
        )
    else:
        assert (
            f'href="{reverse("compliance:finding-detail", args=[finding.pk])}">Falha do controle</a>'
            in breadcrumbs
        )


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("compliance:finding-list", None),
        ("compliance:finding-detail", {"pk": uuid4()}),
        ("compliance:finding-edit", {"pk": uuid4()}),
        ("compliance:tracking-list", None),
    ],
)
def test_compliance_separates_audits_and_results_into_focused_groups(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    start = body.index('<div class="module-navigation-desktop">')
    end = body.index('<details class="module-navigation-mobile">', start)
    desktop = body[start:end]

    assert ">Auditoria</a>" in desktop
    assert ">Resultados</a>" in desktop
    assert desktop.count('class="module-navigation-row') == 1
    assert ">Achados</a>" not in desktop
    assert "module-navigation-secondary" not in body
    mobile = body[end : body.index("</details>", end)]
    assert "<summary>Conformidade: Resultados</summary>" in mobile
    assert "Nesta seção" not in mobile
    for navigation in (desktop, mobile):
        assert navigation.count('aria-current="page"') == 1
        assert (
            f'class="active" aria-current="page" href="{reverse("compliance:finding-list")}">Resultados</a>'
        ) in navigation
    for label in ("Exportações", "Auditorias", "Relatórios recebidos"):
        assert f">{label}</a>" not in desktop
    assert reverse("compliance:report-list") not in desktop


@pytest.mark.parametrize(
    ("route_name", "kwargs", "tab", "destination"),
    [
        ("management:export-list", None, "Exportações", "management:export-list"),
        ("management:export-detail", {"pk": uuid4()}, "Exportações", "management:export-list"),
        ("management:export-download", {"pk": uuid4()}, "Exportações", "management:export-list"),
        ("compliance:report-list", None, "Conformidade", "compliance:report-list"),
        ("compliance:report-request", {"program_pk": uuid4()}, "Conformidade", "compliance:report-list"),
        ("compliance:report-download", {"pk": uuid4()}, "Conformidade", "compliance:report-list"),
    ],
)
def test_exports_share_operation_navigation_on_desktop_and_mobile(route_name, kwargs, tab, destination):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)
    assert sidebar.count('aria-current="page"') == 1
    assert (f'<a class="active" aria-current="page" href="{reverse("management:export-list")}">') in sidebar
    assert "<span>Exportações e relatórios</span>" in sidebar
    assert "Exportações de contratos" not in sidebar
    assert re.search(
        r'<details class="sidebar-section current-branch" open>\s*'
        r'<summary>.*?<span class="sidebar-label">Operação</span></summary>',
        sidebar,
    )

    breadcrumbs = _breadcrumbs(body)
    assert f'href="{reverse("management:operation-overview")}">Operação</a>' in breadcrumbs
    assert "Exportações e relatórios" in breadcrumbs
    assert "<span>Gestão</span>" not in breadcrumbs
    assert "Resultados" not in breadcrumbs
    if route_name.endswith(("-list", "-request", "-detail")):
        assert tab in breadcrumbs
    if route_name == "compliance:report-request":
        assert f'href="{reverse("compliance:report-list")}">Conformidade</a>' in breadcrumbs

    desktop_start = body.index('<div class="module-navigation-desktop">')
    mobile_start = body.index('<details class="module-navigation-mobile">', desktop_start)
    for navigation in (
        body[desktop_start:mobile_start],
        body[mobile_start : body.index("</details>", mobile_start)],
    ):
        assert navigation.count('aria-current="page"') == 1
        assert (f'class="active" aria-current="page" href="{reverse(destination)}">{tab}</a>') in navigation
        assert f'href="{reverse("management:export-list")}">Exportações</a>' in navigation
        assert f'href="{reverse("compliance:report-list")}">Conformidade</a>' in navigation
    assert f"<summary>Exportações e relatórios: {tab}</summary>" in body


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role,can_access", [(Role.COMPLIANCE_MANAGER, True), (Role.SERVICE_ARCHITECT, False)]
)
def test_export_tabs_follow_compliance_access(client, user_factory, role, can_access):
    user = user_factory(role=role)
    RoleAssignment.objects.create(user=user, role=Role.CONTRACT_MANAGER, unit=None)
    client.force_login(user)
    response = client.get(reverse("management:export-list"))
    assert response.status_code == 200
    assert (
        '<h1 id="management-export-list-heading">Exportações e relatórios</h1>' in response.content.decode()
    )
    navigation = response.context["management_navigation"]["local_navigation"]
    assert [link["label"] for link in navigation["primary"]] == (
        ["Exportações", "Conformidade"] if can_access else []
    )
    assert ('class="module-navigation"' in response.content.decode()) == can_access
    assert (reverse("compliance:report-list") in response.content.decode()) == can_access

    compliance = client.get(reverse("compliance:report-list"))
    assert compliance.status_code == (200 if can_access else 403)
    if can_access:
        assert (
            '<h1 id="compliance-report-list-heading">Exportações e relatórios</h1>'
            in compliance.content.decode()
        )


def test_local_navigation_has_one_current_item_per_visible_navigation_row():
    body = _render_management_base("compliance:evidence-list")
    start = body.index('<div class="module-navigation-desktop">')
    end = body.index('<details class="module-navigation-mobile">', start)
    desktop = body[start:end]
    rows = desktop.split('<nav class="module-navigation-row')[1:]

    assert len(rows) == 2
    assert all(row.split("</nav>", 1)[0].count('aria-current="page"') == 1 for row in rows)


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
    assert '<summary class="ui-button ui-button-primary">Nova campanha</summary>' in multiple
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
    assert '<a class="ui-button ui-button-primary" href="/p1/">Nova campanha</a>' in single


def test_sidebar_preserves_role_visibility_without_empty_sections():
    body = _render_management_base("management:publication-list", extra={"show_compliance_navigation": False})
    sidebar = _sidebar(body)

    assert "Conformidade" not in sidebar
    assert "Páginas institucionais" not in sidebar
    assert "Importações" not in sidebar
    assert "Fila de erros" not in sidebar
    assert "Integrações" not in sidebar
    assert "Cadastros auxiliares" not in sidebar
    assert "Auditoria" not in sidebar
    assert "Publicações" in sidebar
    assert '<span class="sidebar-label">Operação</span>' in sidebar


def test_breadcrumbs_use_dynamic_object_labels_and_link_to_the_parent_list():
    body = _render_management_base(
        "management:service-detail",
        kwargs={"pk": uuid4()},
        extra={"service": SimpleNamespace(name="Rede corporativa")},
    )
    breadcrumbs = _breadcrumbs(body)

    assert f'href="{reverse("management:index")}">Área de gestão</a>' in breadcrumbs
    assert f'href="{reverse("management:portfolio-overview")}">Portfólio</a>' in breadcrumbs
    assert f'href="{reverse("management:service-list")}">Serviços</a>' in breadcrumbs
    assert '<li aria-current="page">\n        <span>Rede corporativa</span>' in breadcrumbs


def test_breadcrumbs_resolve_dynamic_cycle_and_contract_parents():
    cycle_id = uuid4()
    cycle = SimpleNamespace(pk=cycle_id, code="TACT-2027")
    planning = _render_management_base(
        "management:planning-cycle-edit",
        kwargs={"pk": cycle_id},
        extra={"navigation_cycle": cycle},
    )
    planning_breadcrumbs = _breadcrumbs(planning)
    assert (
        f'href="{reverse("management:planning-cycle-detail", args=[cycle_id])}">TACT-2027</a>'
    ) in planning_breadcrumbs

    contract_id = uuid4()
    contract = SimpleNamespace(pk=contract_id, display_number="42/2026")
    contract_body = _render_management_base(
        "management:contract-review-create",
        kwargs={"pk": contract_id},
        extra={"contract": contract},
    )
    contract_breadcrumbs = _breadcrumbs(contract_body)
    assert (
        f'href="{reverse("management:contract-detail", args=[contract_id])}">42/2026</a>'
    ) in contract_breadcrumbs


def test_breadcrumbs_resolve_plan_period_indicator_and_continuity_parents():
    cycle_id = uuid4()
    plan_id = uuid4()
    cycle = SimpleNamespace(pk=cycle_id, code="STRAT-TACT-2027")
    plan = SimpleNamespace(pk=plan_id, code="TACT-2027", cycle=cycle, cycle_id=cycle_id)
    plan_form = _render_management_base(
        "management:planning-plan-revision-edit",
        kwargs={"plan_pk": plan_id, "pk": uuid4()},
        extra={"navigation_cycle": cycle, "navigation_plan": plan},
    )
    plan_breadcrumbs = _breadcrumbs(plan_form)
    assert plan_breadcrumbs.index("STRAT-TACT-2027") < plan_breadcrumbs.index("TACT-2027")
    assert (
        f'href="{reverse("management:planning-cycle-detail", args=[cycle_id])}?tab=plan&amp;section=strategy">'
        "TACT-2027</a>"
    ) in plan_breadcrumbs

    period_id = uuid4()
    period = SimpleNamespace(
        pk=period_id,
        plan_revision=SimpleNamespace(plan=plan),
    )
    period_body = _render_management_base(
        "management:planning-monitoring-detail",
        kwargs={"pk": period_id},
        extra={
            "period": period,
            "navigation_period_label": "01/2027–03/2027",
        },
    )
    period_breadcrumbs = _breadcrumbs(period_body)
    assert (
        period_breadcrumbs.index("STRAT-TACT-2027")
        < period_breadcrumbs.index("TACT-2027")
        < period_breadcrumbs.index("01/2027–03/2027")
    )

    indicator_id = uuid4()
    indicator = SimpleNamespace(pk=indicator_id, name="Disponibilidade")
    measurement_body = _render_management_base(
        "management:measurement-create",
        kwargs={"pk": indicator_id},
        extra={"indicator": indicator},
    )
    assert (
        f'href="{reverse("management:indicator-detail", args=[indicator_id])}">Disponibilidade</a>'
    ) in _breadcrumbs(measurement_body)

    continuity_id = uuid4()
    continuity = SimpleNamespace(pk=continuity_id, title="Continuidade do portal")
    exercise_body = _render_management_base(
        "management:continuity-exercise-create",
        kwargs={"pk": continuity_id},
        extra={"plan": continuity},
    )
    assert (
        f'href="{reverse("management:continuity-detail", args=[continuity_id])}">Continuidade do portal</a>'
    ) in _breadcrumbs(exercise_body)


def test_breadcrumbs_name_nested_work_items_in_edit_flows():
    cycle_id = uuid4()
    period_id = uuid4()
    plan = SimpleNamespace(
        code="TACT-2027",
        cycle_id=cycle_id,
        cycle=SimpleNamespace(pk=cycle_id, code="STRAT-TACT-2027"),
    )
    period = SimpleNamespace(
        pk=period_id,
        plan_revision=SimpleNamespace(plan=plan),
    )
    monitoring = _render_management_base(
        "management:planning-monitoring-update-edit",
        kwargs={"period_pk": period_id, "kind": "objective", "pk": uuid4()},
        extra={
            "navigation_cycle": plan.cycle,
            "navigation_period": period,
            "navigation_period_label": "01/2027–03/2027",
        },
    )
    monitoring_breadcrumbs = _breadcrumbs(monitoring)
    assert (
        monitoring_breadcrumbs.index("STRAT-TACT-2027")
        < monitoring_breadcrumbs.index("TACT-2027")
        < monitoring_breadcrumbs.index("01/2027–03/2027")
    )

    contract_id = uuid4()
    contract = SimpleNamespace(pk=contract_id, display_number="42/2026")
    review_body = _render_management_base(
        "management:contract-review-edit",
        kwargs={"pk": contract_id, "review_pk": uuid4()},
        extra={
            "contract": contract,
            "navigation_review_label": "Fiscalização 08/2026",
        },
    )
    review_breadcrumbs = _breadcrumbs(review_body)
    assert review_breadcrumbs.index("42/2026") < review_breadcrumbs.index("Fiscalização 08/2026")

    indicator_id = uuid4()
    measurement_body = _render_management_base(
        "management:measurement-edit",
        kwargs={"pk": indicator_id, "measurement_pk": uuid4()},
        extra={
            "indicator": SimpleNamespace(pk=indicator_id, name="Disponibilidade"),
            "navigation_measurement_label": "Medição 01/08/2026–31/08/2026",
        },
    )
    measurement_breadcrumbs = _breadcrumbs(measurement_body)
    assert measurement_breadcrumbs.index("Disponibilidade") < measurement_breadcrumbs.index(
        "Medição 01/08/2026–31/08/2026"
    )

    continuity_id = uuid4()
    exercise_body = _render_management_base(
        "management:continuity-exercise-edit",
        kwargs={"pk": continuity_id, "exercise_pk": uuid4()},
        extra={
            "plan": SimpleNamespace(pk=continuity_id, title="Continuidade do portal"),
            "navigation_exercise_label": "Exercício 20/08/2026",
        },
    )
    exercise_breadcrumbs = _breadcrumbs(exercise_body)
    assert exercise_breadcrumbs.index("Continuidade do portal") < exercise_breadcrumbs.index(
        "Exercício 20/08/2026"
    )


def test_compliance_breadcrumbs_resolve_program_baseline_campaign_and_assessment():
    program_id = uuid4()
    baseline_id = uuid4()
    campaign_id = uuid4()
    program = SimpleNamespace(pk=program_id, code="PRG-2027")
    baseline = SimpleNamespace(
        pk=baseline_id,
        revision=3,
        program=program,
        program_id=program_id,
    )
    campaign = SimpleNamespace(
        pk=campaign_id,
        name="Campanha anual",
        program=program,
        program_id=program_id,
        baseline=baseline,
        baseline_id=baseline_id,
    )
    assessment = SimpleNamespace(
        campaign=campaign,
        campaign_id=campaign_id,
        program_control=SimpleNamespace(control=SimpleNamespace(code="AC-01")),
    )
    body = _render_management_base(
        "compliance:assessment-detail",
        kwargs={"pk": uuid4()},
        extra={"assessment": assessment},
    )
    breadcrumbs = _breadcrumbs(body)

    expected = (
        ("compliance:program-detail", [program_id], "PRG-2027"),
        ("compliance:baseline-detail", [baseline_id], "Linha de base r3"),
        ("compliance:campaign-detail", [campaign_id], "Campanha anual"),
    )
    positions = []
    for url_name, args, label in expected:
        fragment = f'href="{reverse(url_name, args=args)}">{label}</a>'
        assert fragment in breadcrumbs
        positions.append(breadcrumbs.index(fragment))
    assert positions == sorted(positions)


def test_compliance_breadcrumbs_resolve_audit_diligence_report_and_finding():
    engagement_id = uuid4()
    diligence_id = uuid4()
    report_id = uuid4()
    finding_id = uuid4()
    program = SimpleNamespace(pk=uuid4(), code="AUD-PROG")
    engagement = SimpleNamespace(
        pk=engagement_id,
        reference="AUD-01",
        program=program,
        program_id=program.pk,
    )
    diligence = SimpleNamespace(
        pk=diligence_id,
        reference="DIL-01",
        engagement=engagement,
        engagement_id=engagement_id,
    )
    extension = _render_management_base(
        "compliance:external-audit-diligence-extension-request",
        kwargs={"pk": diligence_id},
        extra={"diligence": diligence},
    )
    extension_breadcrumbs = _breadcrumbs(extension)
    assert extension_breadcrumbs.index("AUD-01") < extension_breadcrumbs.index("DIL-01")

    report = SimpleNamespace(
        pk=report_id,
        reference="REL-01",
        engagement=engagement,
        engagement_id=engagement_id,
        program=program,
        program_id=program.pk,
    )
    report_body = _render_management_base(
        "compliance:external-finding-create",
        kwargs={"report_pk": report_id},
        extra={"report": report},
    )
    report_breadcrumbs = _breadcrumbs(report_body)
    assert (
        report_breadcrumbs.index("AUD-PROG")
        < report_breadcrumbs.index("AUD-01")
        < report_breadcrumbs.index("REL-01")
    )

    finding = SimpleNamespace(
        pk=finding_id,
        title="Controle sem evidência",
        program=program,
        program_id=program.pk,
        external_report=report,
        external_report_id=report_id,
    )
    finding_body = _render_management_base(
        "compliance:finding-edit",
        kwargs={"pk": finding_id},
        extra={"finding": finding},
    )
    finding_breadcrumbs = _breadcrumbs(finding_body)
    assert (
        f'href="{reverse("compliance:finding-detail", args=[finding_id])}">Controle sem evidência</a>'
    ) in finding_breadcrumbs
    assert (
        finding_breadcrumbs.index("AUD-PROG")
        < finding_breadcrumbs.index("AUD-01")
        < finding_breadcrumbs.index("REL-01")
        < finding_breadcrumbs.index("Controle sem evidência")
    )


def test_compliance_breadcrumbs_show_the_full_nested_path():
    assessment = SimpleNamespace(program_control=SimpleNamespace(control=SimpleNamespace(code="AC-01")))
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
        "Avaliação de controle",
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
    assert '<li class="ui-page-item active" aria-current="page">' in body
    assert '<span class="ui-page-link">Página 2 de 3</span>' in body
    assert "ui-page-item active disabled" not in body
    assert "?q=rede&amp;page=1" in body
    assert "?q=rede&amp;page=3" in body

    first_page = Paginator(range(25), 10).page(1)
    first_body = render_to_string(
        "management/_pagination.html",
        {"page": first_page},
        request=request,
    )
    assert (
        '<li class="ui-page-item disabled"><span class="ui-page-link" aria-disabled="true" aria-label="Anterior">'
        in first_body
    )

    grouped_request = _request_for(
        "compliance:finding-list",
        query={"internal_page": 2, "external_page": 3},
    )
    grouped_body = render_to_string(
        "management/_pagination.html",
        {"page": page, "page_parameter": "internal_page"},
        request=grouped_request,
    )
    assert "?internal_page=1&amp;external_page=3" in grouped_body
    assert "?internal_page=3&amp;external_page=3" in grouped_body


def test_every_generic_form_render_declares_a_deterministic_cancel_destination():
    root = REPO_ROOT
    for relative_path, template_name in (
        *(
            (str(path.relative_to(root)), "management/form.html")
            for path in (root / "governance/management_views").glob("*.py")
        ),
        ("compliance/views.py", "compliance/form.html"),
    ):
        tree = ast.parse((root / relative_path).read_text())
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            if not (
                isinstance(call.func, ast.Name)
                and call.func.id == "render"
                and len(call.args) >= 3
                and isinstance(call.args[1], ast.Constant)
                and call.args[1].value == template_name
                and isinstance(call.args[2], ast.Dict)
            ):
                continue
            keys = {key.value for key in call.args[2].keys if isinstance(key, ast.Constant)}
            assert "cancel_url" in keys, f"{relative_path}:{call.lineno}"

    assert "data-history-back" not in (root / "templates/management/form.html").read_text()
    assert "window.history.back" not in (root / "static/js/app.js").read_text()


@pytest.mark.parametrize(
    "route",
    [
        "management:guiding-document-list",
        "management:decision-list",
        "management:organization",
    ],
)
def test_governance_navigation_starts_with_documents_and_has_one_current_item(route):
    sidebar = _sidebar(_render_management_base(route))
    branch = sidebar[sidebar.index('<span class="sidebar-label">Governança</span>') :].split("</details>", 1)[
        0
    ]
    labels = re.findall(r"<span>([^<]+)</span>", branch)
    assert labels == [
        "Visão geral",
        "Documentos direcionadores",
        "Arquitetura Empresarial",
        "Decisões e supervisão",
        "Organização",
    ]
    assert branch.count('aria-current="page"') == 1
    assert f'href="{reverse(route)}"' in branch
    assert "Visão da governança" not in sidebar
    assert 'href="/manage/governance/"' not in sidebar


@pytest.mark.parametrize(
    "route_name,kwargs",
    [
        ("management:ppm-dashboard", {}),
        ("management:ppm-create", {"kind": "portfolio"}),
        ("management:ppm-detail", {"kind": "portfolio", "pk": uuid4()}),
    ],
)
def test_programs_and_portfolios_use_the_existing_projects_menu(route_name, kwargs):
    state = management_navigation_state(_request_for(route_name, kwargs=kwargs))
    assert state["item"] == "projects"
    sections = sidebar_navigation(state, compliance_access=True)
    items = [item for section in sections for item in section["items"]]
    assert not any(item["key"] == "ppm" for item in items)
    assert [item["key"] for item in items if item["active"]] == ["projects"]
    projects = next(item for item in items if item["key"] == "projects")
    assert projects["url"] == reverse("management:project-list")


def test_program_and_portfolio_crumbs_name_the_subject_under_projects():
    kwargs = {"kind": "portfolio", "pk": uuid4()}
    breadcrumbs = _breadcrumbs(
        _render_management_base("management:ppm-detail", kwargs=kwargs, extra={"subject": "PORT-1"})
    )
    assert breadcrumbs.count("Projetos") == 1
    assert '<li aria-current="page">\n        <span>PORT-1</span>' in breadcrumbs
    fallback = _breadcrumbs(_render_management_base("management:ppm-detail", kwargs=kwargs))
    assert "<span>Programas e portfólios</span>" in fallback


def test_architecture_navigation_and_module_parent_are_governance():
    from core.module_access import MODULES

    request = _request_for("management:architecture")
    state = management_navigation_state(request, compliance_access=True)
    assert state["section"] == "governance"
    assert state["item"] == "architecture"
    assert MODULES["architecture"].parent == "section-governance"
    body = _render_management_base("management:architecture")
    sidebar = _sidebar(body)
    sections = dict(re.findall(r'data-navigation-section="([^"]+)"[^>]*>(.*?)</div>', sidebar, re.S))
    url = reverse("management:architecture")
    assert url in sections["governance"]
    assert url not in sections["management"]
    assert reverse("management:governance-overview") in _breadcrumbs(body)


@pytest.mark.django_db
def test_every_list_destination_is_reachable_from_the_section_overviews(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    data_role = AccessRole.objects.create(code="ALL_NAVIGATION_READ", name="Leitura da navegação")
    data_role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=admin, role=data_role, unit=None)
    client.force_login(admin)
    # CONTEXTUAL_LISTS take their scope as a URL argument, so only their parent record links them.
    lists = {reverse(name): name for name in NAVIGABLE_LIST_DESTINATIONS if name not in CONTEXTUAL_LISTS}
    # Follow links between the menu destinations and list pages, starting from the section hubs.
    pages = set(lists) | {reverse(item.url_name) for item in ITEMS.values() if item.section}
    pending = [reverse(f"management:{section}-overview") for section in (*OVERVIEW_SECTIONS, "settings")]
    reached = set(pending)
    visited = set(pending)
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    while pending:
        url = pending.pop()
        response = client.get(url)
        assert response.status_code == 200, url
        for href in re.findall(r'href="([^"#]*)', response.content.decode()):
            parts = urlsplit(unescape(href))
            destination = parts.path
            if parse_qs(parts.query).get("scope_content") == ["institutional"]:
                destination += "?scope_content=institutional"
            if parts.path in pages and destination not in visited:
                reached.add(parts.path)
                visited.add(destination)
                pending.append(destination)
    assert sorted(name for url, name in lists.items() if url not in reached) == []


def test_sidebar_icons_are_unique_and_exist_in_the_sprite():
    sprite = set(re.findall(r'<symbol id="([^"]+)"', (REPO_ROOT / "static/img/icons.svg").read_text()))
    # Each section's "Overview" entry deliberately shares the dashboard icon.
    icons = [item.icon for item in ITEMS.values() if item.icon and not item.key.endswith("-overview")]
    assert sorted({icon for icon in icons if icons.count(icon) > 1}) == []
    assert {item.icon for item in ITEMS.values() if item.icon} | set(SECTION_ICONS.values()) <= sprite
