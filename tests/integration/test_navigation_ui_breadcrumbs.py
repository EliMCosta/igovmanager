from __future__ import annotations

import re
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve, reverse

from core.models import Role, RoleAssignment
from core.navigation import management_navigation_state
from tests.support.client import compact_html
from tests.support.frontend import has_control
from tests.support.navigation_ui import _breadcrumbs, _render_management_base, _request_for, _sidebar


@pytest.mark.parametrize(
    "template",
    [
        "architecture_matrices",
        "finance_overview",
        "flow_calendar",
        "routine_form",
        "service_management_list",
        "invalid_scope",
        "module_disabled",
        "schedule_confirmation",
    ],
)
def test_page_heading_precedes_its_single_contextual_navigation(template):
    from tests.support.frontend import ReviewForm

    request = _request_for("management:task-list")
    navigation = {
        "label": "Context",
        "primary": [{"label": "Current section", "url": "/manage/tasks/", "active": True}],
    }
    body = render_to_string(
        f"management/{template}.html",
        {
            "request": request,
            "title": "Record context",
            "management_navigation": {"local_navigation": navigation},
            "form": ReviewForm(),
            "cancel_url": "/manage/tasks/",
            "kind": "agreements",
            "year": 2026,
            "preview": {"token": "review-token", "changes": []},
        },
    )
    content = body.split('<main id="content"', 1)[1].split("</main>", 1)[0]
    heading = re.search(r"<h1\b", content)
    assert heading is not None
    assert content.count('class="module-navigation-row"') == 1
    assert heading.start() < content.index('class="module-navigation-row"')
    if template == "schedule_confirmation":
        assert content.count("Review schedule changes</") == 1
        assert 'name="preview_token" value="review-token"' in content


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
    assert "<span>Management</span>" not in breadcrumbs
    assert f'href="{reverse("management:task-list")}">Tasks</a>' not in breadcrumbs
    assert '<li aria-current="page"><span>Tasks</span>' in compact_html(breadcrumbs)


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
    assert "Strategic IT objectives" not in sidebar
    assert '<details class="sidebar-subsection current-branch" open>' not in sidebar
    breadcrumbs = _breadcrumbs(body)
    assert "IT planning" in breadcrumbs
    if route_name.startswith("management:objective"):
        assert "Strategic IT objectives" in breadcrumbs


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
    # The compliance menu entry opens the compliance dashboard.
    assert f'<a class="active" aria-current="page" href="{reverse("compliance:dashboard")}">' in sidebar
    assert len(re.findall(r'<details class="sidebar-section[^"]*" open>', sidebar)) == 1
    assert '<span class="sidebar-label">Management</span>' in sidebar
    assert "<span>Compliance</span>" in sidebar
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
        r'<summary>.*?<span class="sidebar-label">Governance</span></summary>',
        sidebar,
    )
    assert '<details class="sidebar-subsection current-branch" open>' not in sidebar
    assert "SCF catalog" not in sidebar
    assert "SCF catalog" in _breadcrumbs(body)


def test_compliance_horizontal_navigation_is_removed():
    body = _render_management_base("compliance:program-list")

    assert "compliance-nav" not in body
    assert "Compliance areas" not in body


def test_planning_local_navigation_connects_cycles_and_objectives():
    body = _render_management_base("management:objective-list")

    assert 'aria-label="Navigation for IT planning"' in body
    assert f'href="{reverse("management:planning-list")}">Cycles</a>' in body
    assert f'href="{reverse("management:planning-value-list", args=["needs"])}">Demands and value</a>' in body
    assert (
        f'class="active" aria-current="page" href="{reverse("management:objective-list")}">'
        "Strategic IT objectives</a>"
    ) in body
    assert '<details class="module-navigation-mobile">' in body


PLAN_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.mark.parametrize(
    ("route_name", "kwargs", "current"),
    [
        ("planning-strategy-detail", {"plan_pk": PLAN_ID}, "planning-cycles"),
        ("planning-tactical-detail", {"plan_pk": PLAN_ID}, "planning-cycles"),
        ("planning-cycle-edit", {"pk": PLAN_ID}, "planning-cycles"),
        ("planning-value-list", {"kind": "needs"}, "planning-value"),
        ("planning-value-list", {"kind": "streams"}, "planning-value"),
        ("planning-value-detail", {"kind": "needs", "pk": PLAN_ID}, "planning-value"),
        ("planning-value-create", {"kind": "needs"}, "planning-value"),
    ],
)
def test_strategy_tactics_and_demands_share_one_planning_navigation(route_name, kwargs, current):
    from core.module_access import ModuleAvailability

    request = _request_for(f"management:{route_name}", kwargs=kwargs)
    request.module_availability = ModuleAvailability()
    state = management_navigation_state(request)
    assert state["item"] == "planning"
    links = state["local_navigation"]["primary"]
    assert [link["url"] for link in links] == [
        reverse("management:planning-list"),
        reverse("management:objective-list"),
        reverse("management:planning-value-list", args=["needs"]),
    ]
    assert [link["key"] for link in links if link["active"]] == [current]
    assert [link["key"] for link in links if link["mobile_current"]] == [current]
    body = render_to_string("management/_local_navigation.html", {"navigation": state["local_navigation"]})
    assert "Demands and value" in body
    assert body.count('aria-current="page"') == 2  # Desktop and mobile each identify one destination.

    request.module_availability = ModuleAvailability(["planning-demands"])
    remaining = management_navigation_state(request)["local_navigation"]["primary"]
    assert [link["key"] for link in remaining] == ["planning-cycles", "planning-objectives"]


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
    ],
)
def test_compliance_local_navigation_reaches_every_contextual_list(route_name, expected_links):
    body = _render_management_base(route_name)

    assert 'aria-label="Navigation for Compliance"' in body
    assert ('aria-label="Current section of Compliance"' in body) == (len(expected_links) > 1)
    for destination in expected_links:
        assert f'href="{reverse(destination)}"' in body


def test_compliance_programs_expose_the_persistent_local_navigation():
    body = _render_management_base("compliance:program-list")

    assert 'aria-label="Navigation for Compliance"' in body
    assert (
        f'class="active" aria-current="page" href="{reverse("compliance:program-list")}">Prepare</a>'
    ) in body

    local = body.split('aria-label="Navigation for Compliance"', 1)[1].split("</nav>", 1)[0]
    assert f'href="{reverse("compliance:dashboard")}">Summary</a>' in local


def test_settings_landing_breadcrumb_does_not_repeat_section_or_say_overview():
    state = management_navigation_state(_request_for("management:settings-overview"))
    assert [str(crumb["label"]) for crumb in state["breadcrumbs"]] == ["Management area", "Settings"]
    assert state["breadcrumbs"][-1]["current"] is True


@pytest.mark.parametrize("route", ["test-revisions", "finding-disposition"])
def test_compliance_review_forms_keep_local_selection_and_parent_breadcrumbs(route):
    program = SimpleNamespace(pk=uuid4(), code="PRG-NAV")
    baseline = SimpleNamespace(pk=uuid4(), revision=3, program=program, program_id=program.pk)
    finding = SimpleNamespace(pk=uuid4(), title="Control failure", display_title="Control failure")
    test = SimpleNamespace(program_control=SimpleNamespace(baseline=baseline, baseline_id=baseline.pk))
    body = _render_management_base(
        "compliance:" + route,
        kwargs={"pk": uuid4()},
        extra={"test": test, "finding": finding},
    )
    label, destination = (
        ("Programs and baselines", "compliance:program-list")
        if route == "test-revisions"
        else ("Control assessments", "compliance:assessment-list")
    )
    desktop = body.index('<div class="module-navigation-desktop">')
    mobile = body.index('<details class="module-navigation-mobile">', desktop)
    desktop, mobile = body[desktop:mobile], body[mobile : body.index("</details>", mobile)]
    # One current link per row: the Programs tab and, on program pages, its group row.
    assert desktop.count('aria-current="page"') == desktop.count('<nav class="module-navigation-row')
    assert mobile.count('aria-current="page"') == 1
    for navigation in (desktop, mobile):
        assert f'class="active" aria-current="page" href="{reverse(destination)}">{label}</a>' in navigation
    breadcrumbs = _breadcrumbs(body)
    if route == "test-revisions":
        assert f'href="{reverse("compliance:program-detail", args=[program.pk])}">PRG-NAV</a>' in breadcrumbs
        assert (
            f'href="{reverse("compliance:baseline-detail", args=[baseline.pk])}">Control list 3</a>'
            in breadcrumbs
        )
    else:
        assert (
            f'href="{reverse("compliance:finding-detail", args=[finding.pk])}">Control failure</a>'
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
def test_findings_list_keeps_its_destination_and_records_keep_their_source(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    start = body.index('<div class="module-navigation-desktop">')
    end = body.index('<details class="module-navigation-mobile">', start)
    desktop = body[start:end]

    assert ">External audits</a>" in desktop
    assert "Correct and verify" not in body
    assert f'href="{reverse("compliance:finding-list")}">Findings and actions</a>' in desktop
    is_record = route_name in {"compliance:finding-detail", "compliance:finding-edit"}
    assert desktop.count('class="module-navigation-row') == (2 if is_record else 1)
    mobile = body[end : body.index("</details>", end)]
    assert f'href="{reverse("compliance:finding-list")}">Findings and actions</a>' in mobile
    if is_record:
        assert "<summary>Compliance: Control assessments</summary>" in compact_html(mobile)
        for navigation in (desktop, mobile):
            assert (
                f'class="active" aria-current="page" href="{reverse("compliance:assessment-list")}">Control assessments</a>'
            ) in navigation
    else:
        assert "<summary>Compliance: Findings and actions</summary>" in compact_html(mobile)
        for navigation in (desktop, mobile):
            assert navigation.count('aria-current="page"') == 1
            assert (
                f'class="active" aria-current="page" href="{reverse("compliance:finding-list")}">Findings and actions</a>'
            ) in navigation
    for label in ("Exports", "Audits", "Audit reports"):
        assert f">{label}</a>" not in desktop


def test_findings_navigation_honors_module_availability():
    from core.module_access import ModuleAvailability

    request = _request_for("compliance:finding-list")
    request.module_availability = ModuleAvailability(["compliance-findings"])
    navigation = management_navigation_state(request, compliance_access=True)["local_navigation"]
    assert all(
        link["url"] != reverse("compliance:finding-list")
        for level in ("primary", "secondary")
        for link in navigation[level]
    )


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("management:export-list", None),
        ("management:export-detail", {"pk": uuid4()}),
        ("management:export-download", {"pk": uuid4()}),
    ],
)
def test_exports_keep_operation_navigation_without_compliance_tabs(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    sidebar = _sidebar(body)
    assert sidebar.count('aria-current="page"') == 1
    assert (f'<a class="active" aria-current="page" href="{reverse("management:export-list")}">') in sidebar
    assert re.search(
        r'<details class="sidebar-section current-branch" open>\s*'
        r'<summary>.*?<span class="sidebar-label">Data</span></summary>',
        sidebar,
    )
    breadcrumbs = _breadcrumbs(body)
    assert f'href="{reverse("management:operation-overview")}">Data</a>' in breadcrumbs
    assert ">Exports<" in breadcrumbs
    assert 'class="module-navigation"' not in body
    assert reverse("compliance:report-list") not in body


@pytest.mark.parametrize(
    ("route_name", "kwargs"),
    [
        ("compliance:report-list", None),
        ("compliance:report-request", {"program_pk": uuid4()}),
        ("compliance:report-download", {"pk": uuid4()}),
    ],
)
def test_compliance_reports_stay_in_the_compliance_area(route_name, kwargs):
    body = _render_management_base(route_name, kwargs=kwargs)
    breadcrumbs = _breadcrumbs(body)
    assert f'href="{reverse("compliance:dashboard")}">Compliance</a>' in breadcrumbs
    assert "Compliance reports" in breadcrumbs
    assert reverse("management:operation-overview") not in breadcrumbs
    assert "Exports and reports" not in breadcrumbs
    desktop = body.index('<div class="module-navigation-desktop">')
    mobile = body.index('<details class="module-navigation-mobile">', desktop)
    for navigation in (body[desktop:mobile], body[mobile : body.index("</details>", mobile)]):
        assert navigation.count('aria-current="page"') == 1
        assert (
            f'class="active" aria-current="page" href="{reverse("compliance:report-list")}">Reports</a>'
            in (navigation)
        )
    assert f'<a class="active" aria-current="page" href="{reverse("compliance:dashboard")}">' in _sidebar(
        body
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "role,can_access", [(Role.COMPLIANCE_MANAGER, True), (Role.SERVICE_ARCHITECT, False)]
)
def test_compliance_reports_follow_compliance_access(client, user_factory, role, can_access):
    user = user_factory(role=role)
    RoleAssignment.objects.create(user=user, role=Role.CONTRACT_MANAGER, unit=None)
    client.force_login(user)
    response = client.get(reverse("management:export-list"))
    assert response.status_code == 200
    assert response.context["management_navigation"]["local_navigation"] == {}

    compliance = client.get(reverse("compliance:report-list"))
    assert compliance.status_code == (200 if can_access else 403)
    if can_access:
        assert (
            '<h1 id="compliance-report-list-heading">Compliance reports</h1>' in compliance.content.decode()
        )


@pytest.mark.parametrize(
    ("route_name", "kwargs", "tab"),
    [
        ("management:risk-list", None, "management:risk-list"),
        ("management:risk-detail", {"pk": uuid4()}, "management:risk-list"),
        ("management:risk-program", None, "management:risk-program"),
        ("management:grc-report-detail", {"pk": uuid4()}, "management:grc-report-list"),
        ("management:risk-policy-create", None, "management:risk-policy-list"),
        ("management:scf-reference-list", None, "management:scf-reference-list"),
        (
            "management:scf-reference-detail",
            {"kind": "risks", "pk": uuid4()},
            "management:scf-reference-list",
        ),
    ],
)
def test_risk_pages_share_register_program_report_policy_and_catalog_tabs(route_name, kwargs, tab):
    state = management_navigation_state(_request_for(route_name, kwargs=kwargs))
    primary = state["local_navigation"]["primary"]
    assert [str(link["label"]) for link in primary] == [
        "Institutional risk register",
        "Sectoral IT risk matrix",
        "Periodic reports",
        "Risk policies",
        "SCF catalogs",
    ]
    assert [link["url"] for link in primary if link["active"]] == [reverse(tab)]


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
            "label": "New campaign",
            "prompt": "Choose the program.",
            "options": [
                {"label": "P1", "description": "Institutional", "url": "/p1/"},
                {"label": "P2", "description": "Unit", "url": "/p2/"},
            ],
        },
        request=request,
    )
    assert '<details class="creation-menu">' in multiple
    assert has_control(multiple, "New campaign", tag="summary", **{"class": "ui-button ui-button-primary"})
    assert 'href="/p1/"' in multiple
    assert 'href="/p2/"' in multiple

    single = render_to_string(
        "compliance/_creation_menu.html",
        {
            "label": "New campaign",
            "prompt": "Choose the program.",
            "options": [{"label": "P1", "description": "", "url": "/p1/"}],
        },
        request=request,
    )
    assert "<details" not in single
    assert has_control(
        single, "New campaign", tag="a", href="/p1/", **{"class": "ui-button ui-button-primary"}
    )


def test_sidebar_preserves_role_visibility_without_empty_sections():
    body = _render_management_base("management:publication-list", extra={"show_compliance_navigation": False})
    sidebar = _sidebar(body)

    assert "Compliance" not in sidebar
    assert "Institutional pages" not in sidebar
    assert "Imports" not in sidebar
    assert "Error queue" not in sidebar
    assert "Integrations" not in sidebar
    assert "Auxiliary registers" not in sidebar
    assert "Audit" not in sidebar
    assert "Publications" in sidebar
    assert '<span class="sidebar-label">Transparency</span>' in sidebar


def test_breadcrumbs_use_dynamic_object_labels_and_link_to_the_parent_list():
    body = _render_management_base(
        "management:service-detail",
        kwargs={"pk": uuid4()},
        extra={"service": SimpleNamespace(name="Corporate network")},
    )
    breadcrumbs = _breadcrumbs(body)

    assert f'href="{reverse("management:index")}">Management area</a>' in breadcrumbs
    assert f'href="{reverse("management:portfolio-overview")}">Portfolio</a>' in breadcrumbs
    assert f'href="{reverse("management:service-list")}">Services</a>' in breadcrumbs
    assert '<li aria-current="page"><span>Corporate network</span>' in compact_html(breadcrumbs)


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
    indicator = SimpleNamespace(pk=indicator_id, name="Availability")
    measurement_body = _render_management_base(
        "management:measurement-create",
        kwargs={"pk": indicator_id},
        extra={"indicator": indicator},
    )
    assert (
        f'href="{reverse("management:indicator-detail", args=[indicator_id])}">Availability</a>'
    ) in _breadcrumbs(measurement_body)

    continuity_id = uuid4()
    continuity = SimpleNamespace(pk=continuity_id, title="Portal continuity")
    exercise_body = _render_management_base(
        "management:continuity-exercise-create",
        kwargs={"pk": continuity_id},
        extra={"plan": continuity},
    )
    assert (
        f'href="{reverse("management:continuity-detail", args=[continuity_id])}">Portal continuity</a>'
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
            "navigation_review_label": "Review 08/2026",
        },
    )
    review_breadcrumbs = _breadcrumbs(review_body)
    assert review_breadcrumbs.index("42/2026") < review_breadcrumbs.index("Review 08/2026")

    indicator_id = uuid4()
    measurement_body = _render_management_base(
        "management:measurement-edit",
        kwargs={"pk": indicator_id, "measurement_pk": uuid4()},
        extra={
            "indicator": SimpleNamespace(pk=indicator_id, name="Availability"),
            "navigation_measurement_label": "Measurement 08/01/2026–08/31/2026",
        },
    )
    measurement_breadcrumbs = _breadcrumbs(measurement_body)
    assert measurement_breadcrumbs.index("Availability") < measurement_breadcrumbs.index(
        "Measurement 08/01/2026–08/31/2026"
    )

    continuity_id = uuid4()
    exercise_body = _render_management_base(
        "management:continuity-exercise-edit",
        kwargs={"pk": continuity_id, "exercise_pk": uuid4()},
        extra={
            "plan": SimpleNamespace(pk=continuity_id, title="Portal continuity"),
            "navigation_exercise_label": "Exercise 08/20/2026",
        },
    )
    exercise_breadcrumbs = _breadcrumbs(exercise_body)
    assert exercise_breadcrumbs.index("Portal continuity") < exercise_breadcrumbs.index("Exercise 08/20/2026")


def test_compliance_breadcrumbs_resolve_program_campaign_and_assessment():
    program_id = uuid4()
    campaign_id = uuid4()
    program = SimpleNamespace(pk=program_id, code="PRG-2027")
    campaign = SimpleNamespace(
        pk=campaign_id,
        name="Annual campaign",
        program=program,
        program_id=program_id,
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
        ("compliance:campaign-detail", [campaign_id], "Annual campaign"),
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
        title="Control without evidence",
        display_title="Control without evidence",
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
        f'href="{reverse("compliance:finding-detail", args=[finding_id])}">Control without evidence</a>'
    ) in finding_breadcrumbs
    assert (
        finding_breadcrumbs.index("AUD-PROG")
        < finding_breadcrumbs.index("AUD-01")
        < finding_breadcrumbs.index("REL-01")
        < finding_breadcrumbs.index("Control without evidence")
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
        "Management area",
        "Risks and compliance",
        "Compliance",
        "Control assessments",
        "AC-01",
    )
    positions = [breadcrumbs.index(label) for label in labels]
    assert positions == sorted(positions)
    # The branch is the active local tab, not another crumb.
    assert ">Control assessment<" not in breadcrumbs
    assert breadcrumbs.count('aria-current="page"') == 1


def test_program_and_portfolio_crumbs_name_the_subject_under_projects():
    kwargs = {"kind": "portfolio", "pk": uuid4()}
    breadcrumbs = _breadcrumbs(
        _render_management_base("management:ppm-detail", kwargs=kwargs, extra={"subject": "PORT-1"})
    )
    assert breadcrumbs.count("Projects") == 1
    assert '<li aria-current="page"><span>PORT-1</span>' in compact_html(breadcrumbs)
    fallback = _breadcrumbs(_render_management_base("management:ppm-detail", kwargs=kwargs))
    assert "<span>Programs and portfolios</span>" in fallback


def test_area_breadcrumb_is_not_linked_when_its_module_is_disabled():
    from core.module_access import ModuleAvailability

    request = _request_for("compliance:report-list")
    request.module_availability = ModuleAvailability(["compliance"])
    crumbs = management_navigation_state(request, compliance_access=True)["breadcrumbs"]
    area = next(crumb for crumb in crumbs if crumb["label"] == "Compliance")
    assert "url" not in area


@pytest.mark.parametrize(
    ("route", "label"),
    [("compliance:assessment-execute", "Run AC-01"), ("compliance:assessment-reassign", "Reassign AC-01")],
)
def test_breadcrumb_prefix_is_separated_from_the_object_label(route, label):
    program = SimpleNamespace(pk=uuid4(), code="PRG-2027")
    campaign = SimpleNamespace(pk=uuid4(), name="Annual", program=program, program_id=program.pk)
    assessment = SimpleNamespace(
        campaign=campaign,
        campaign_id=campaign.pk,
        program_control=SimpleNamespace(control=SimpleNamespace(code="AC-01"), program=program),
    )
    body = _render_management_base(route, kwargs={"pk": uuid4()}, extra={"assessment": assessment})
    assert f"<span>{label}</span>" in compact_html(_breadcrumbs(body))


RECORD_PK = UUID("8f9e2d1c-3b4a-4c5d-8e6f-7a8b9c0d1e2f")


@pytest.mark.parametrize(
    ("route_name", "kwargs", "record_page"),
    [
        ("management:risk-list", None, False),
        ("management:risk-create", None, False),
        ("management:grc-overview", None, False),
        ("management:risk-detail", {"pk": RECORD_PK}, True),
        ("management:risk-edit", {"pk": RECORD_PK}, True),
        ("management:objective-detail", {"pk": RECORD_PK}, True),
    ],
)
def test_only_pages_about_a_record_keep_the_page_eyebrow(route_name, kwargs, record_page):
    # The stylesheet hides the eyebrow where the breadcrumb already names the menu (frontend/components.css).
    body = _render_management_base(route_name, kwargs=kwargs)
    main = body[body.index('<main id="content"') :].split(">", 1)[0]
    assert ("data-record-page" in main) is record_page


@pytest.mark.django_db
def test_cycle_detail_honors_tactical_plan_query_and_preserves_plan_in_child_breadcrumbs(
    client, unit, other_unit, user_factory
):
    from django.utils import timezone

    from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
    from core.models import TotpCredential
    from governance.models import ICTPlanKind, PlanningMode
    from governance.services.planning import submit_plan_revision
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _decision,
        _revision,
        _strategic_content,
        _tactical_plan,
    )

    manager = user_factory(superuser=True, username="tactical.nav.manager")
    approver = user_factory(superuser=True, username="tactical.nav.approver")
    cycle = _cycle(mode=PlanningMode.SEPARATE, manager=manager, approver=approver, suffix="TACT-NAV")
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    strategic_plan = cycle.plans.get(kind=ICTPlanKind.STRATEGIC)
    strategic_revision = _revision(strategic_plan, foundation, manager)
    _strategic_content(strategic_revision, manager)
    submit_plan_revision(strategic_revision, manager, approver)
    _approve_plan(strategic_revision, approver, **_decision("ATA-STRAT"))
    strategic_revision.refresh_from_db()

    tactical_plan = _tactical_plan(cycle, other_unit)
    tactical_revision = _revision(tactical_plan, foundation, manager, strategic=strategic_revision)

    TotpCredential.objects.create(user=manager, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
    client.force_login(manager)
    session = client.session
    session[MFA_VERIFIED_USER_SESSION_KEY] = str(manager.pk)
    session.save()

    cycle_url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    selected = client.get(cycle_url, {"plan": str(tactical_plan.pk)})
    assert selected.status_code == 200
    assert selected.context["focused_plan"].pk == tactical_plan.pk
    assert client.get(cycle_url, {"plan": str(uuid4())}).status_code == 404

    pdca_page = client.get(reverse("management:planning-pdca", args=[tactical_revision.pk]))
    assert pdca_page.status_code == 200
    breadcrumbs = _breadcrumbs(pdca_page.content.decode())
    assert f'href="{cycle_url}?tab=plan&amp;plan={tactical_plan.pk}' in breadcrumbs
    assert tactical_plan.code in breadcrumbs
