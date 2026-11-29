from __future__ import annotations

import ast
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import Client
from django.urls import URLResolver, get_resolver, reverse

from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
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
from governance.templatetags.igovmanager import management_nav_attrs, nav_attrs
from tests.support.client import compact_html
from tests.support.navigation_ui import _breadcrumbs, _render_management_base, _request_for, _sidebar
from tests.support.paths import REPO_ROOT as REPO_ROOT

CONTEXTUAL_LISTS = {
    "management:scf-reference-kind-list": {"kind": "risks"},
    "management:architecture-list": {"kind": "elements"},
    "management:planning-value-list": {"kind": "needs"},
    "management:process-execution-list": {"key": "guiding-documents"},
    "management:service-management-list": {"kind": "improvements"},
}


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
    assert 'aria-label="Settings"' in gear
    assert "data-ui-tooltip" in gear
    assert "#settings" in footer
    assert "<summary>Settings</summary>" not in sidebar
    if current:
        assert f'aria-current="{current}"' in gear
        assert 'class="sidebar-settings active"' in gear
    else:
        assert "aria-current" not in gear
    assert 'name="management-sections"' not in sidebar
    assert sidebar.count('<details class="sidebar-section') == 6


def test_settings_gear_hidden_without_permission():
    sidebar = _sidebar(
        _render_management_base(
            "management:index",
            extra={"show_settings_navigation": False},
        )
    )
    assert "sidebar-settings" not in sidebar
    assert reverse("management:settings-overview") not in sidebar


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
    data_role = AccessRole.objects.create(code="ALL_LIST_READ", name="List reading")
    data_role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=admin, role=data_role, unit=None)
    client.force_login(admin)

    for route_name in sorted(NAVIGABLE_LIST_DESTINATIONS):
        if route_name in CONTEXTUAL_LISTS:
            continue  # These lists select their scope in the URL, checked below.
        # The workflow reference list redirects catalog readers to the managed processes screen.
        response = client.get(reverse(route_name), follow=route_name == "management:process-reference-list")
        assert response.status_code == 200, route_name
        body = response.content.decode()
        get_forms = re.findall(
            r'<form\b(?=[^>]*\bmethod="get")[^>]*>(.*?)</form>',
            body,
            flags=re.DOTALL,
        )
        assert get_forms, f"{route_name} does not show filter controls after clearing"
        assert any(len(re.findall(r'\bname="[^"]+"', form)) >= 2 for form in get_forms), (
            f"{route_name} does not allow combining filter criteria"
        )


@pytest.mark.django_db
@pytest.mark.parametrize(("route_name", "kwargs"), CONTEXTUAL_LISTS.items())
def test_contextual_lists_keep_search_and_navigation(client, user_factory, route_name, kwargs):
    reader = user_factory(role=None)
    data_role = AccessRole.objects.create(code="CONTEXT_LIST_READ", name="Contextual read")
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
        f'<a class="ui-tab active" aria-current="page" href="{reverse("public:services")}">Services</a>'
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
    options = [UnitOption(str(uuid4()), "TIC — TIC"), UnitOption(str(uuid4()), "ADM — Administration")]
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
        r'<summary>.*?<span class="sidebar-label">Portfolio</span></summary>',
        sidebar,
    )


def test_management_sections_are_collapsible_and_keep_the_existing_order():
    sidebar = _sidebar(_render_management_base("management:index"))
    labels = (
        ">Tasks<",
        '<span class="sidebar-label">Governance</span>',
        '<span class="sidebar-label">Risks and compliance</span>',
        '<span class="sidebar-label">Management</span>',
        '<span class="sidebar-label">Portfolio</span>',
        '<span class="sidebar-label">Transparency</span>',
        '<span class="sidebar-label">Data</span>',
    )

    positions = [sidebar.index(label) for label in labels]
    assert positions == sorted(positions)
    assert 'name="management-sections"' not in sidebar
    assert sidebar.count('<details class="sidebar-section') == 6
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 0
    management = sidebar[
        sidebar.index('<span class="sidebar-label">Management</span>') : sidebar.index(
            '<span class="sidebar-label">Portfolio</span>'
        )
    ]
    assert ">Tasks<" not in management
    nav = sidebar[sidebar.index("<nav ") : sidebar.index('<details class="sidebar-section')]
    assert f'href="{reverse("management:task-list")}"><svg class="icon"' in compact_html(nav)
    assert "#inbox" in nav
    state = {"item": "dashboard", "area": "", "section": ""}
    pinned = pinned_navigation(state, compliance_access=True)
    destinations = command_palette_destinations(
        sidebar_navigation(state, compliance_access=True),
        show_settings=False,
        pinned=pinned,
    )
    assert [entry["label"] for entry in destinations[:2]] == ["Tasks", "Overview"]
    assert destinations[0]["section"] == ""
    assert reverse("compliance:finding-list") in {entry["url"] for entry in destinations}
    assert reverse("compliance:tracking-list") not in {entry["url"] for entry in destinations}
    assert destinations[0]["url"] == reverse("management:task-list")
    assert destinations[0]["icon"] == "inbox"


@pytest.mark.locale("en")
def test_palette_offers_creation_only_with_the_create_capability():
    from core.navigation import command_palette_actions

    def tasks_only(capability, action, global_only):
        return capability == CapabilityCode.TASKS_MANAGE and action == "create"

    actions = command_palette_actions(allows=tasks_only)
    created = [entry["label"] for entry in actions if "url" in entry]
    assert created == ["New task"]
    assert actions[0]["url"] == reverse("management:task-create")
    assert [entry["action"] for entry in actions if "action" in entry] == [
        "scope",
        "theme:light",
        "theme:dark",
        "theme:system",
    ]
    assert not [entry for entry in command_palette_actions(allows=lambda *args: False) if "url" in entry]


def test_pagination_distinguishes_current_page_from_disabled_controls():
    request = _request_for("management:service-list", query={"q": "network", "page": 2})
    page = Paginator(range(25), 10).page(2)
    body = render_to_string(
        "management/_pagination.html",
        {"page": page},
        request=request,
    )

    assert body.count('aria-current="page"') == 1
    assert '<li class="ui-page-item active" aria-current="page">' in body
    assert '<span class="ui-page-link">Page 2 of 3</span>' in body
    assert "ui-page-item active disabled" not in body
    assert "?q=network&amp;page=1" in body
    assert "?q=network&amp;page=3" in body

    first_page = Paginator(range(25), 10).page(1)
    first_body = render_to_string(
        "management/_pagination.html",
        {"page": first_page},
        request=request,
    )
    assert (
        '<li class="ui-page-item disabled"><span class="ui-page-link" aria-disabled="true" aria-label="Prev">'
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
    branch = sidebar[sidebar.index('<span class="sidebar-label">Governance</span>') :].split("</details>", 1)[
        0
    ]
    labels = re.findall(r"<span>([^<]+)</span>", branch)
    assert labels == [
        "Overview",
        "Guiding documents",
        "Enterprise architecture",
        "Decisions and supervision",
        "Organization",
    ]
    assert branch.count('aria-current="page"') == 1
    assert f'href="{reverse(route)}"' in branch
    assert "Governance overview" not in sidebar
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
    data_role = AccessRole.objects.create(code="ALL_NAVIGATION_READ", name="Navigation reading")
    data_role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=admin, role=data_role, unit=None)
    client.force_login(admin)
    # CONTEXTUAL_LISTS take their scope as a URL argument, so only their parent record links them.
    # The retired findings tab keeps its URL for old links; records are reached through their sources.
    legacy_lists = {"compliance:finding-list"}
    lists = {
        reverse(name): name
        for name in NAVIGABLE_LIST_DESTINATIONS
        if name not in CONTEXTUAL_LISTS and name not in legacy_lists
    }
    # Follow links between the menu destinations and list pages, starting from the section hubs.
    pages = set(lists) | {reverse(item.url_name) for item in ITEMS.values() if item.section}
    pending = [reverse(f"management:{section}-overview") for section in (*OVERVIEW_SECTIONS, "settings")]
    reached = set(pending)
    visited = set(pending)
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    while pending:
        url = pending.pop()
        response = client.get(url, follow=url == reverse("management:process-reference-list"))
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


def test_template_icon_references_exist_in_the_sprite():
    sprite = set(re.findall(r'<symbol id="([^"]+)"', (REPO_ROOT / "static/img/icons.svg").read_text()))
    used = {
        name
        for template in (REPO_ROOT / "templates").rglob("*.html")
        for name in re.findall(r'icon_sprite }}#([a-z0-9_-]+)"', template.read_text())
    }
    assert sorted(used - sprite) == []


@pytest.mark.django_db
def test_command_palette_planning_tabs_and_cycle_create_capability_gating(client, unit, user_factory):
    from urllib.parse import urlsplit

    from core.navigation import PALETTE_TABS

    assert PALETTE_TABS["planning"] == ("planning-objectives", "planning-value")

    create_url = reverse("management:planning-cycle-create")
    needs_url = reverse("management:planning-value-list", args=["needs"])
    planning_url = reverse("management:planning-list")

    creator_role = AccessRole.objects.create(code="PALETTE_PLANNING_CREATOR", name="Planning creator")
    creator_role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "governance.planning.read",
                "governance.planning.create",
            ]
        )
    )
    contributor = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=contributor, role=creator_role, unit=unit)

    client.force_login(contributor)
    contributor_resp = client.get(planning_url)
    assert contributor_resp.status_code == 200
    contributor_paths = {
        urlsplit(entry["url"]).path for entry in contributor_resp.context["command_palette_entries"]
    }
    contributor_actions = {
        urlsplit(entry["url"]).path
        for entry in contributor_resp.context["command_palette_actions"]
        if "url" in entry
    }
    assert needs_url in contributor_paths
    assert create_url not in contributor_actions

    manager_role = AccessRole.objects.create(code="PALETTE_PLANNING_MANAGER", name="Planning manager")
    manager_role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "governance.planning.read",
                "governance.planning.create",
                "governance.planning.update",
            ]
        )
    )
    manager = user_factory(role=Role.VIEWER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=manager_role, unit=unit)

    client.force_login(manager)
    manager_resp = client.get(planning_url)
    assert manager_resp.status_code == 200
    manager_actions = {
        urlsplit(entry["url"]).path
        for entry in manager_resp.context["command_palette_actions"]
        if "url" in entry
    }
    assert create_url in manager_actions
