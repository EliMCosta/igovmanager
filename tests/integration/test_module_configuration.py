from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, SimpleTestCase
from django.urls import URLResolver, get_resolver, resolve, reverse

from core.models import AuditEvent, ModuleConfiguration, Role, RoleAssignment
from core.module_access import (
    FIXED_ITEMS,
    HTML_EXTRA_REQUIREMENTS,
    MODULES,
    ModuleAvailability,
    availability_for_request,
    html_requirements,
    route_requirements,
)
from core.module_api import API_ACTION_REQUIREMENTS, API_EXEMPT_ROUTES, API_EXEMPT_VIEWS, API_MODULES
from core.navigation import ROUTES, management_navigation_state, pinned_navigation, sidebar_navigation


@pytest.fixture
def admin_client(client, user_factory):
    # A global reader too: business pages answer 200 only when enabled and readable.
    user = user_factory(role=Role.ADMIN)
    RoleAssignment.objects.create(user=user, role_id=Role.VIEWER)
    client.force_login(user)
    return client


def selection(*disabled):
    return {"enabled_keys": [key for key in MODULES if key not in disabled]}


@pytest.mark.django_db
def test_default_configuration_needs_no_row_and_loads_once_per_request(django_assert_num_queries):
    request = RequestFactory().get("/manage/governance/overview/")
    with django_assert_num_queries(1):
        assert all(availability_for_request(request).enabled(key) for key in MODULES)
    assert not ModuleConfiguration.objects.exists()


@pytest.mark.django_db
def test_settings_save_reenable_and_audit(admin_client):
    url = reverse("management:module-settings")
    assert url == "/manage/settings/modules/"
    page = admin_client.get(url)
    assert page.status_code == 200
    assert set(page.context["form"]["enabled_keys"].value()) == set(MODULES)

    assert admin_client.post(url, selection("planning", "planning-objectives")).status_code == 302
    configuration = ModuleConfiguration.objects.get()
    assert configuration.disabled_keys == ["planning", "planning-objectives"]
    event = AuditEvent.objects.get(action="settings.modules.saved")
    assert event.before == {"disabled_keys": []}
    assert event.after == {"disabled_keys": configuration.disabled_keys}

    # The parent's selection does not overwrite a child's own setting.
    assert admin_client.post(url, selection("planning-objectives")).status_code == 302
    assert admin_client.get(reverse("management:planning-list")).status_code == 200
    assert admin_client.get(reverse("management:objective-list")).status_code == 403
    assert admin_client.post(url, selection()).status_code == 302
    assert admin_client.get(reverse("management:objective-list")).status_code == 200


@pytest.mark.django_db
def test_saving_empty_selection_keeps_fixed_navigation_and_public_portal(admin_client):
    assert admin_client.post(reverse("management:module-settings"), {"enabled_keys": []}).status_code == 302
    assert admin_client.get(reverse("management:index")).status_code == 302
    for name in ("help", "notification-list", "settings-overview", "module-settings"):
        assert admin_client.get(reverse(f"management:{name}")).status_code == 200
    assert admin_client.get(reverse("management:service-list")).status_code == 403
    assert admin_client.get(reverse("public:home")).status_code == 200
    assert admin_client.get(reverse("management:settings-overview")).context["management_sidebar"] == []


@pytest.mark.django_db
def test_non_admin_cannot_read_or_save(client, user_factory):
    user = user_factory(role=Role.VIEWER)
    client.force_login(user)
    url = reverse("management:module-settings")
    assert client.get(url).status_code == 403
    assert client.post(url, selection("services")).status_code == 403
    assert not ModuleConfiguration.objects.exists()


@pytest.mark.django_db
def test_verified_superuser_can_configure_but_cannot_bypass_disabled_module(client, user_factory):
    user = user_factory(superuser=True)
    client.force_login(user)
    # MFA has independent coverage; represent an already-verified session here.
    with patch("core.middleware.requires_totp", return_value=False):
        assert client.post(reverse("management:module-settings"), selection("services")).status_code == 302
        assert client.get(reverse("management:service-list")).status_code == 403
        assert client.get("/api/v1/portfolio/services/").status_code == 403


@pytest.mark.django_db
def test_csrf_required(user_factory):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user_factory(role=Role.ADMIN))
    assert client.post(reverse("management:module-settings"), selection("services")).status_code == 403
    assert not ModuleConfiguration.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("invalid", ["not-a-module", "settings-overview", "dashboard"])
def test_invalid_selection_does_not_change_configuration(admin_client, invalid):
    response = admin_client.post(reverse("management:module-settings"), {"enabled_keys": [invalid]})
    assert response.status_code == 200
    assert response.context["form"].errors
    assert not ModuleConfiguration.objects.exists()
    with pytest.raises(ValidationError):
        ModuleConfiguration(disabled_keys=[invalid]).save()


@pytest.mark.django_db
def test_audit_failure_rolls_back_configuration(admin_client):
    ModuleConfiguration.objects.create(disabled_keys=["risks"])
    with patch("core.models.AuditEvent.append", side_effect=RuntimeError("audit unavailable")):
        with pytest.raises(RuntimeError, match="audit unavailable"):
            admin_client.post(reverse("management:module-settings"), selection("services"))
    assert ModuleConfiguration.objects.get().disabled_keys == ["risks"]


@pytest.mark.django_db
def test_database_enforces_single_global_row():
    with transaction.atomic(), pytest.raises(IntegrityError):
        ModuleConfiguration.objects.bulk_create([ModuleConfiguration(pk=2)])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("disabled", "html", "api"),
    [
        ("services", "management:service-list", "/api/v1/portfolio/services/"),
        ("projects", "management:project-list", "/api/v1/portfolio/projects/"),
        ("section-grc", "management:risk-list", "/api/v1/management/risks/"),
        (
            "contract-reviews",
            "management:contract-review-list",
            "/api/v1/portfolio/contracts/performance-reviews/",
        ),
        (
            "compliance-assessments",
            "compliance:assessment-list",
            "/api/v1/management/compliance/assessments/",
        ),
        ("compliance", "compliance:report-list", "/api/v1/management/compliance/reports/"),
    ],
)
def test_disabled_modules_block_html_and_api_reads_and_writes(admin_client, disabled, html, api):
    ModuleConfiguration.objects.create(disabled_keys=[disabled])
    for method in (admin_client.get, admin_client.post):
        response = method(reverse(html))
        assert response.status_code == 403
        assert "This module has been disabled" in response.content.decode()
        response = method(api)
        assert response.status_code == 403
        assert response.json() == {"detail": "This module has been disabled by the administrator."}


@pytest.mark.django_db
def test_download_and_shared_actions_block_before_looking_up_objects(admin_client):
    ModuleConfiguration.objects.create(disabled_keys=["compliance-evidence", "projects", "tasks"])
    pk = uuid4()
    paths = [
        reverse("compliance:evidence-download", args=[pk]),
        f"/api/v1/management/compliance/evidence/{pk}/download/",
        reverse("management:planning-action-project-create", args=[pk]),
    ]
    for path in paths:
        assert admin_client.post(path).status_code == 403
    assert admin_client.post(f"/api/v1/portfolio/projects/{pk}/kanban/move/").status_code == 403


@pytest.mark.django_db
def test_project_actions_cannot_change_disabled_tasks(admin_client):
    ModuleConfiguration.objects.create(disabled_keys=["tasks"])
    pk = uuid4()
    for path in (
        f"/api/v1/portfolio/projects/{pk}/kanban/move/",
        f"/api/v1/portfolio/projects/{pk}/schedule/apply/",
        f"/api/v1/portfolio/projects/{pk}/schedule/simulate/",
        f"/api/v1/portfolio/projects/{pk}/gantt/simulate/",
        reverse("management:project-task-create", args=[pk]),
        reverse("management:project-card-move", args=[pk, uuid4()]),
    ):
        assert admin_client.post(path).status_code == 403
    assert admin_client.get(reverse("management:project-list")).status_code == 200
    assert admin_client.get(f"/api/v1/portfolio/projects/{pk}/gantt/data/").status_code == 403
    from work.jobs import reconcile_work, work_deadline_alerts

    assert reconcile_work({}) == work_deadline_alerts({}) == {"skipped": "tasks disabled"}


@pytest.mark.django_db
def test_project_processes_close_with_the_processes_module(admin_client):
    """As record flows: a project's Processes tab, its pages and API actions close with the module (G04)."""
    ModuleConfiguration.objects.create(disabled_keys=["processes"])
    pk, instance = uuid4(), uuid4()
    for path in (
        reverse("management:project-processes", args=[pk]),
        reverse("management:project-process-start", args=[pk]),
        reverse("management:project-process-cancel", args=[pk, instance]),
        reverse("management:project-process-responsibility", args=[pk, instance]),
        f"/api/v1/portfolio/projects/{pk}/processes/",
        f"/api/v1/portfolio/projects/{pk}/processes/{instance}/cancel/",
        f"/api/v1/portfolio/projects/{pk}/processes/{instance}/responsibilities/",
    ):
        assert admin_client.post(path).status_code == 403, path
    assert admin_client.get(reverse("management:project-list")).status_code == 200
    assert not ModuleAvailability(["processes"]).route_enabled(
        "management:project-processes"
    )  # the tab hides


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["needs", "solutions"])
def test_disabled_demands_module_also_closes_the_value_api(user_factory, client, kind):
    """The demand register pages require 'planning-demands', so its API does too (G24)."""
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = reverse("management:planning-value-list", args=[kind])
    api = f"/api/v1/management/planning/value/{kind}/"
    assert (client.get(page).status_code, client.get(api).status_code) == (200, 200)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["planning-demands"]})
    assert (client.get(page).status_code, client.get(api).status_code) == (403, 403)


@pytest.mark.django_db
def test_disabled_cycles_and_plans_module_closes_the_plan_objective_api(unit, user_factory, client):
    """A plan's ICT objective is edited on a 'Cycles and plans' page; its API honours that switch (G24)."""
    import json

    from governance.models import PlanningMode
    from tests.support.planning import _approved_foundation, _cycle, _revision, _strategic_content

    manager = user_factory(superuser=True, username="mod.manager")
    approver = user_factory(superuser=True, username="mod.approver")
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="MODULES")
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, _indicator = _strategic_content(revision, manager)
    manager.set_unusable_password()  # superusers otherwise need TOTP
    manager.save(update_fields=["password"])
    client.force_login(manager)
    page = reverse("management:planning-content-edit", args=["objective", revision.pk, objective.pk])
    api = f"/api/v1/management/strategy/ict-objective-versions/{objective.pk}/"
    assert (
        client.patch(api, json.dumps({"title": "Before"}), content_type="application/json").status_code == 200
    )
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["planning-cycles"]})
    assert client.get(page).status_code == 403
    response = client.patch(api, json.dumps({"title": "Changed while off"}), content_type="application/json")
    assert response.status_code == 403
    objective.refresh_from_db()
    assert objective.title == "Before"


@pytest.mark.django_db
def test_release_project_creation_requires_projects(admin_client):
    ModuleConfiguration.objects.create(disabled_keys=["projects"])
    path = reverse("management:release-project-create", args=[uuid4()])
    assert admin_client.post(path).status_code == 403


@pytest.mark.django_db
def test_disabled_findings_block_external_creation_on_web_and_api(admin_client):
    ModuleConfiguration.objects.create(disabled_keys=["compliance-findings"])
    for name in ("compliance:external-finding-create", "compliance-external-report-findings"):
        url = reverse(name, args=[uuid4()])
        assert admin_client.get(url).status_code == 403
        assert admin_client.post(url, {}).status_code == 403


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize(
    ("template_name", "chart_key", "module", "route"),
    [
        ("_dashboard_compliance_chart.html", "", "compliance-programs", "compliance:program-list"),
    ],
)
def test_dashboard_segments_remain_visible_when_destination_disabled(
    template_name, chart_key, module, route, disabled
):
    request = RequestFactory().get("/manage/governance/overview/")
    request.module_availability = ModuleAvailability([module] if disabled else [])
    url = reverse(route)
    chart = {
        "total": 1,
        "segments": [{"count": 1, "percent": 100, "tone": "success", "label": "Active", "url": url}],
    }
    context = (
        {"request": request, "charts": {chart_key: chart}}
        if chart_key
        else {"request": request, "chart": chart}
    )
    body = render_to_string(f"management/{template_name}", context)
    assert 'class="dashboard-segment dashboard-segment-success"' in body
    assert 'style="--segment-size: 100%"' in body
    assert 'title="Active: 1"' in body
    assert ('class="dashboard-segment-link"' in body) is not disabled
    assert (f'href="{url}"' in body) is not disabled


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("donut", [True, False])
def test_dashboard_donut_legend_links_follow_destination_module(disabled, donut):
    request = RequestFactory().get("/manage/portfolio/overview/")
    request.module_availability = ModuleAvailability(["contracts-register"] if disabled else [])
    url = reverse("management:contract-list")
    chart = {
        "title": "Renewal status",
        "total": 1,
        "donut": donut,
        "style": "background: conic-gradient(red 0% 100%)",
        "url": url,
        "segments": [{"count": 1, "percent": 100, "tone": "success", "label": "Active", "url": url}],
    }
    body = render_to_string(
        "management/_dashboard_donut.html", {"request": request, "chart": chart, "chart_id": "renewals"}
    )
    # Fewer than three slices with records draw one bar instead of the ring.
    assert ('class="dashboard-donut" style="background: conic-gradient(red 0% 100%)"' in body) is donut
    bar = '<span class="dashboard-segment dashboard-segment-success" style="--segment-size: 100%"></span>'
    assert (bar in body) is not donut
    assert "Active" in body
    assert (f'href="{url}"' in body) is not disabled


@pytest.mark.parametrize("disabled", [False, True])
def test_dashboard_objective_bars_remain_visible_when_destination_disabled(disabled):
    request = RequestFactory().get("/manage/management/overview/")
    request.module_availability = ModuleAvailability(["planning-objectives"] if disabled else [])
    url = reverse("management:objective-list")
    chart = {
        "total": 8,
        "segments": [
            {"count": 3, "percent": 37.5, "tone": "success", "label": "Active", "url": url},
            {"count": 5, "percent": 62.5, "tone": "neutral", "label": "Completed", "url": url},
        ],
    }
    body = render_to_string(
        "management/_dashboard_planning.html",
        {"request": request, "charts": {"objectives": chart}, "overview_section": "management"},
    )
    html = SimpleTestCase()
    for segment in chart["segments"]:
        share = (
            f'<span class="dashboard-segment dashboard-segment-{segment["tone"]}" '
            f'style="--segment-size: {segment["percent"]}%"></span>'
        )
        key = f"<span>{segment['label']}</span><strong>{segment['count']}</strong>"
        html.assertInHTML(share, body)
        html.assertInHTML(key if disabled else f'<a href="{url}">{key}</a>', body)
    assert (f'href="{url}"' in body) is not disabled


def test_tasks_stay_disableable_and_leave_the_sidebar_when_turned_off():
    assert "tasks" not in FIXED_ITEMS
    assert MODULES["tasks"].parent == "section-management"
    state = {"item": "", "area": "", "section": ""}
    pinned = pinned_navigation(state, compliance_access=True)
    assert [item["key"] for item in pinned] == ["tasks"]
    for disabled in (["tasks"], ["section-management"]):
        availability = ModuleAvailability(disabled)
        assert (
            pinned_navigation(
                state,
                compliance_access=True,
                availability=availability,
            )
            == []
        )
        sections = sidebar_navigation(state, compliance_access=True, availability=availability)
        assert all(item["key"] != "tasks" for section in sections for item in section["items"])


def test_navigation_chooses_available_submenu_and_omits_empty_branches():
    availability = ModuleAvailability(
        [
            "compliance-dashboard",
            "compliance-programs",
            "compliance-exceptions",
            "compliance-campaigns",
            "contracts-register",
        ]
    )
    state = {"item": "", "area": "", "section": ""}
    sections = sidebar_navigation(state, compliance_access=True, availability=availability)
    links = {item["key"]: item["url"] for section in sections for item in section["items"]}
    assert links["compliance"] == reverse("compliance:assessment-list")
    assert links["contracts"] == reverse("management:contract-review-list")
    request = RequestFactory().get(reverse("compliance:assessment-list"))
    request.resolver_match = resolve(request.path)
    request.module_availability = availability
    local = management_navigation_state(request, compliance_access=True)["local_navigation"]
    branch = next(link for link in local["primary"] if link["key"] == "compliance-assessment")
    assert branch["url"] == reverse("compliance:assessment-list")
    assert all(link["key"] != "compliance-programs" for link in local["primary"])
    assert all(link["key"] != "compliance-campaigns" for link in local["secondary"])


def test_export_list_stays_available_without_contract_exports():
    # The exports list also serves task, risk and finding exports, so turning off contract
    # exports keeps it; each export then checks its own resource module.
    availability = ModuleAvailability(["exports-contracts"])
    assert availability.destination("exports", compliance_access=False) == reverse("management:export-list")
    assert availability.destination("exports", compliance_access=True) == reverse("management:export-list")


def test_reference_links_keep_labels_but_actions_disappear():
    request = RequestFactory().get("/manage/governance/overview/")
    request.module_availability = ModuleAvailability(["services"])
    template = Template(
        "{% module_link 'management:service-list' %}<a href='/manage/portfolio/services/'>Existing service</a>{% endmodule_link %}"
        "{% module_link 'management:service-create' hide %}<a href='/manage/portfolio/services/create/'>New service</a>{% endmodule_link %}"
    )
    assert template.render(Context({"request": request})) == "Existing service"


def test_catalog_and_all_html_routes_have_valid_requirements():
    assert not set(MODULES) & FIXED_ITEMS
    for key in MODULES:
        ancestors = set()
        while key:
            assert key not in ancestors
            ancestors.add(key)
            key = MODULES[key].parent
    for namespace, name in ROUTES:
        assert set(html_requirements(namespace, name)) <= set(MODULES)
    assert set(HTML_EXTRA_REQUIREMENTS) <= set(ROUTES)
    with pytest.raises(ImproperlyConfigured):
        html_requirements("management", "unregistered-module")


def test_all_api_resources_and_actions_have_explicit_ownership():
    seen = set()
    actions = set()

    def visit(patterns):
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                visit(pattern.url_patterns)
                continue
            cls = getattr(pattern.callback, "cls", None)
            if cls is None:
                continue
            identifier = f"{cls.__module__}.{cls.__name__}"
            seen.add(identifier)
            actions.update(
                (identifier, action) for action in getattr(pattern.callback, "actions", {}).values()
            )
            requirements = route_requirements(SimpleNamespace(namespace="", func=pattern.callback))
            assert set(requirements) <= set(MODULES)

    visit(get_resolver().url_patterns)
    assert seen == set(API_MODULES) | API_EXEMPT_VIEWS
    assert set(API_ACTION_REQUIREMENTS) <= actions


def test_api_function_routes_require_explicit_exemption():
    seen = set()

    def visit(patterns, prefix="", namespace=""):
        for pattern in patterns:
            path = prefix + str(pattern.pattern)
            if isinstance(pattern, URLResolver):
                visit(pattern.url_patterns, path, pattern.namespace or namespace)
            elif path.startswith("api/v1/") and getattr(pattern.callback, "cls", None) is None:
                seen.add((namespace, pattern.name))
                assert (
                    route_requirements(
                        SimpleNamespace(
                            namespace=namespace, url_name=pattern.name, func=pattern.callback, route=path
                        )
                    )
                    == ()
                )

    visit(get_resolver().url_patterns)
    assert seen == API_EXEMPT_ROUTES
    with pytest.raises(ImproperlyConfigured, match="API without module"):
        route_requirements(
            SimpleNamespace(namespace="", url_name="new-api", func=lambda: None, route="api/v1/new/")
        )


def test_portfolios_are_a_feature_of_the_projects_module():
    assert MODULES["ppm"].parent == "projects"
    assert not ModuleAvailability(["projects"]).route_enabled("management:ppm-dashboard")
    assert not ModuleAvailability(["ppm"]).route_enabled("management:ppm-dashboard")
    assert ModuleAvailability(["ppm"]).route_enabled("management:project-list")
    assert not ModuleAvailability(["projects"]).allows(API_MODULES["work.ppm_api.PortfolioViewSet"])


def test_module_labels_follow_the_active_language():
    from django.utils import translation

    from core.module_access import MODULES

    with translation.override("es"):
        assert str(MODULES["ppm"].label) == "Programas y portafolios"
    with translation.override("pt-br"):
        assert str(MODULES["ppm"].label) == "Programas e portfólios"


@pytest.mark.django_db
def test_operation_split_keeps_module_switches(client, admin_client, user_factory):
    from importlib import import_module

    from django.apps import apps
    from django.db import connection

    availability = ModuleAvailability(["section-grc"])
    assert availability.route_enabled("management:audit-list")
    assert not availability.route_enabled("management:risk-list")

    # Standalone audit switch sits after the section panels without a redundant collapsible wrapper.
    import re

    settings_page = admin_client.get(reverse("management:module-settings"))
    assert [node["key"] for node in settings_page.context["sections"]][-1] == "audit"
    settings_html = settings_page.content.decode()
    assert "<summary>Audit trail" not in settings_html
    assert re.search(
        r'<div class="panel">\s*<div class="ui-check">\s*<input[^>]*name="enabled_keys"[^>]*value="audit"',
        settings_html,
    )

    # Disabling section-grc keeps audit reachable without linking breadcrumbs or landing redirects to a 403 overview.
    ModuleConfiguration.objects.create(disabled_keys=["section-governance", "section-grc"])
    client.force_login(user_factory(role=Role.AUDITOR, unit=None))
    landing = client.get(reverse("management:index"))
    assert landing.status_code == 302
    assert landing.url.split("?", 1)[0] == reverse("management:audit-list")
    audit_page = client.get(reverse("management:audit-list"))
    assert audit_page.status_code == 200
    assert reverse("management:grc-overview") not in audit_page.content.decode()
    assert audit_page.context["management_navigation"]["breadcrumbs"] == [
        {"label": "Management area", "url": reverse("management:index")},
        {"label": "Risks and compliance"},
        {"label": "Audit trail", "current": True},
    ]

    configuration = ModuleConfiguration.objects.get()
    configuration.disabled_keys = ["section-operation"]
    configuration.save(update_fields=["disabled_keys"])
    migration = import_module("core.migrations.0014_split_operation_modules")
    migration.forward(apps, SimpleNamespace(connection=connection))
    availability = ModuleAvailability(ModuleConfiguration.objects.get().disabled_keys)
    for route in ("management:publication-list", "management:page-list", "management:audit-list"):
        assert not availability.route_enabled(route)

    configuration = ModuleConfiguration.objects.get()
    configuration.disabled_keys = ["operation-overview"]
    configuration.save(update_fields=["disabled_keys"])
    migration.forward(apps, SimpleNamespace(connection=connection))
    availability = ModuleAvailability(ModuleConfiguration.objects.get().disabled_keys)
    assert not availability.route_enabled("management:transparency-overview")
    assert availability.route_enabled("management:publication-list")
