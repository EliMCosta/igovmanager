from __future__ import annotations

import os
import subprocess
from datetime import date
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve
from django.utils.translation import override

from core.forms import TotpAuthenticationForm
from core.list_filters import status_tabs_context
from core.navigation import management_navigation_state, pinned_navigation, sidebar_navigation
from core.translation_catalog import JavaScriptCatalog
from governance.grc_forms import GRCReportForm
from governance.models import Lifecycle
from governance.services.grc_reports import DEFAULT_COLUMNS, PERFORMANCE_COLUMNS, RISK_COLUMNS
from tests.support.frontend import Elements as Elements
from tests.support.frontend import ReviewForm as ReviewForm
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.frontend import review_form as review_form
from tests.support.paths import REPO_ROOT as REPO_ROOT


@pytest.mark.browser
@pytest.mark.django_db
@override("en")
def test_frontend_interactions_in_all_browsers(tmp_path):
    root = REPO_ROOT
    request = RequestFactory().get("/manage/")
    request.resolver_match = resolve("/manage/")
    request.user = AnonymousUser()
    from core.context_processors import localization_context

    (tmp_path / "javascript-catalog.js").write_bytes(JavaScriptCatalog.as_view()(request).content)
    context = {
        **localization_context(request),
        "request": request,
        "management_navigation": management_navigation_state(request),
        "unread_notifications": 0,
        "counts": {"services": 6, "contracts": 12, "processes": 4, "suppliers": 8},
        "filters": {"scope_label": "All units in my scope"},
        "charts": {"compliance": {"state": "empty", "total_url": "/services.html"}},
        "kpis": [
            {
                "label": label,
                "value": 2,
                "detail": "Requires follow-up",
                "icon": icon,
                "url": "/services.html",
                "value_url": "/services.html",
                "detail_url": "/services.html",
            }
            for label, icon in [
                ("Objectives needing attention", "target"),
                ("High or critical risks", "risk"),
                ("Indicators needing attention", "indicator"),
                ("Compliance coverage", "check-circle"),
                ("Continuity plans needing attention", "continuity"),
                ("Critical contracts requiring action", "contracts"),
            ]
        ],
        "planning_overview": [
            {
                "label": label,
                "value": value,
                "url": "/dashboard.html#scope-priorities-title",
                "attention": value > 0 and label not in {"Accessible planning cycles", "Approved plans"},
            }
            for label, value in [
                ("Accessible planning cycles", 3),
                ("Approved plans", 2),
                ("Cycles needing attention", 1),
                ("Pending authorizations", 5),
                ("Overdue regularizations", 2),
                ("Open improvements", 8),
            ]
        ],
        "domain_overview": [
            {
                "title": title,
                "icon": "governance",
                "url": "/services.html",
                "items": [{"label": label, "value": 12, "url": "/services.html"} for label in labels],
            }
            for title, labels in [
                (
                    "Directorate and governance",
                    ["Open decisions", "Guiding documents in attention", "RASCI gaps"],
                ),
                (
                    "Portfolio",
                    [
                        "Active projects",
                        "Projects at attention",
                        "Active services",
                        "Active processes",
                        "Displayed suppliers",
                        "Active contracts",
                    ],
                ),
                (
                    "Operation and resilience",
                    [
                        "Changes awaiting decision",
                        "Continuity Plans in Attention",
                        "Overdue supplier actions",
                        "Average supplier score",
                    ],
                ),
            ]
        ],
        "priorities": [
            {
                "domain": "PDCA",
                "tone": "danger",
                "title": "TACT-2026 · revision 2",
                "url": "/services.html",
                "unit": "TIC, INFRA",
                "state": "5 pending authorizations · 2 overdue regularizations · 8 open improvements",
            }
        ],
        "csrf_token": "review-token",
        "show_settings_navigation": True,
        "can_administer_access": True,
        "can_manage_users": True,
        "can_manage_access_roles": True,
        "can_manage_sod": True,
        "can_view_units": True,
        "can_view_integrations": True,
        "can_view_reference_data": True,
        "global_capabilities": [
            "settings.units.manage",
            "settings.integrations.view",
            "settings.reference-data.manage",
        ],
        "management_unit_scope": {
            "units": [SimpleNamespace(pk="review", code="TIC", name="Technology and governance unit")]
        },
    }
    context["management_pinned"] = pinned_navigation(
        context["management_navigation"],
        compliance_access=False,
    )
    context["management_sidebar"] = sidebar_navigation(
        context["management_navigation"],
        compliance_access=False,
    )
    for multiple in [True, False]:
        form = review_form(multiple=multiple)
        form.fields["groups"].required = False
        form.data = {"groups": ["invalid"]}
        context.update(
            form=form,
            title="Form review",
            cancel_url="/public/",
            form_sections=[
                {"title": "Data", "fields": [form["name"]]},
                {"title": "Additional", "fields": [form["groups"]], "secondary": True},
                {"title": "Controls", "fields": [form["control"]]},
            ],
        )
        html = render_to_string("management/form.html", context)
        # Same catalog contract as GuidingDocumentForm, using disposable markup.
        catalog = '<label for="catalog">Catalog</label><select id="catalog" name="catalog_release" data-control-catalog hx-get="/search/" hx-target="#id_control_results" hx-trigger="change" hx-sync="closest form:replace"><option value="old">Old</option><option value="new">New</option></select>'
        html = html.replace('<fieldset class="control-picker"', catalog + '<fieldset class="control-picker"')
        (tmp_path / f"form-{multiple}.html").write_text(html)
    (tmp_path / "public.html").write_text(render_to_string("public/home.html", context | {"form": None}))
    workflow_template = Template(
        '{% extends "management/base.html" %}{% block content %}'
        '<div class="content-heading"><div><h1>{{ workflow_title }}</h1></div>'
        '<div class="flex">{% include "management/_workflow_controls.html" %}</div></div>'
        '<section class="panel"><h2>Public preview</h2><p>Content for review.</p></section>'
        "{% endblock %}"
    )
    for label, title in [("short", "Publication"), ("long", "ACE-PLAN-2026 — IT Plans 2026–2027")]:
        (tmp_path / f"workflow-{label}.html").write_text(
            workflow_template.render(
                Context(
                    context
                    | {
                        "workflow_title": title,
                        "workflow": {
                            "can_edit": True,
                            "can_submit": True,
                            "reviewer_choices": [
                                SimpleNamespace(
                                    pk=1, username="reviewer", get_full_name="Responsible reviewer"
                                ),
                            ],
                        },
                        "submit_url": "/submit/",
                        "edit_url": "/edit/",
                    }
                )
            )
        )
    from django.core.paginator import Paginator

    pagination_template = Template(
        '{% extends "management/base.html" %}{% block content %}'
        '<h1>Results</h1>{% include "management/_pagination.html" %}{% endblock %}'
    )
    pagination_request = RequestFactory().get("/pagination.html", {"q": "network", "results": "2"})
    pagination_request.user = AnonymousUser()
    (tmp_path / "pagination.html").write_text(
        pagination_template.render(
            Context(
                context
                | {
                    "request": pagination_request,
                    "page": Paginator(range(25), 10).page(2),
                    "page_parameter": "results",
                }
            )
        )
    )

    snapshot = SimpleNamespace(
        title="Technology support",
        revision=1,
        get_absolute_url="/detail.html",
        payload={
            "name": "Technology support",
            "service_type": "Technical service",
            "description": "Support for the organization's digital services.",
            "request_instructions": "Go to the service portal.",
            "audience": "Staff and contractors",
            "request_url": "https://example.org/" + "service-desk" * 15,
        },
    )
    (tmp_path / "public-populated.html").write_text(
        render_to_string(
            "public/home.html",
            context
            | {
                "services": [snapshot, snapshot],
                "portfolio_value": "123456789012.34",
                "institutional": SimpleNamespace(
                    get_absolute_url="/detail.html",
                    payload={
                        "title": "Technology governance",
                        "body": "Information about the organization's technology services, processes and contracts, with accountability, transparency and public monitoring of the decisions and investments made to meet the needs of society and staff.",
                    },
                ),
            },
        )
    )
    (tmp_path / "public-single.html").write_text(
        render_to_string("public/home.html", context | {"services": [snapshot], "portfolio_value": "2400000"})
    )
    public_document = SimpleNamespace(
        slug="public-plan",
        revision=2,
        get_absolute_url="/document-detail.html",
        payload={
            "title": "Institutional governance and digital transformation plan for accessible public services",
            "kind": "Organizational plan",
            "code": "PLAN-2026",
            "revision": 2,
            "summary": "Guidelines to improve public technology services.",
            "issuer": "Governance Office",
            "source_sha256": "a" * 64,
            "snapshot_sha256": "b" * 64,
            "has_file": True,
        },
    )
    for filename, template, extra in [
        (
            "contracts-catalog",
            "public/resource_list.html",
            {
                "title": "Contracts",
                "resource_type": "CONTRACT",
                "query": "network",
                "snapshots": [
                    SimpleNamespace(
                        get_absolute_url="/detail.html",
                        payload={
                            "number": "2026-001",
                            "supplier": "Information technology infrastructure and services supplier",
                            "object": "Operation of the organization's digital services and connectivity.",
                        },
                    )
                ],
                "page": Paginator([snapshot, snapshot], 1).page(1),
            },
        ),
        (
            "documents-catalog",
            "public/guiding_document_list.html",
            {
                "snapshots": [public_document],
                "page": Paginator([public_document], 12).page(1),
            },
        ),
        ("document-detail", "public/guiding_document_detail.html", {"snapshot": public_document}),
        (
            "planning-detail",
            "public/planning_detail.html",
            {"snapshot": public_document, "history": [public_document]},
        ),
    ]:
        public_request = RequestFactory().get("/contracts/", {"q": "network"})
        public_request.resolver_match = resolve("/contracts/")
        public_request.user = AnonymousUser()
        (tmp_path / f"{filename}.html").write_text(
            render_to_string(template, context | extra | {"request": public_request})
        )
    for filename, template, route, extra in [
        (
            "report-form",
            "grc/report_form.html",
            "/manage/",
            {
                "form": GRCReportForm(),
                "risk_columns": list(RISK_COLUMNS.items()),
                "performance_columns": list(PERFORMANCE_COLUMNS.items()),
                "defaults": DEFAULT_COLUMNS,
            },
        ),
        ("login", "registration/login.html", "/account/login/", {"form": TotpAuthenticationForm()}),
        (
            "compliance-form",
            "compliance/form.html",
            "/manage/",
            {"form": review_form(), "title": "Control assessment", "cancel_url": "/public.html"},
        ),
        (
            "dashboard",
            "management/dashboard.html",
            "/manage/management/overview/",
            {
                "overview_section": "management",
                "overview_label": "Management",
                "kpis": context["kpis"][1:5],
                "domain_overview": [context["domain_overview"][2]],
            },
        ),
        (
            "dashboard-planning",
            "management/dashboard.html",
            "/manage/management/overview/",
            {
                "overview_section": "management",
                "overview_label": "Management",
                "kpis": context["kpis"][:1],
                "domain_overview": [context["domain_overview"][2]],
                "charts": context["charts"]
                | {"objectives": {"total": 0, "url": "/services.html"}, "indicators": {"total": 0}},
            },
        ),
        ("help", "management/help.html", "/manage/help/", {}),
        (
            "settings",
            "management/settings_overview.html",
            "/manage/settings/",
            {
                "user_count": 12,
                "role_count": 5,
                "unit_count": 3,
                "integration_count": 1,
                "reference_count": 18,
            },
        ),
        (
            "users",
            "management/user_list.html",
            "/manage/settings/users/",
            {"page": Paginator([], 10).page(1)},
        ),
        (
            "tasks",
            "management/task_list.html",
            "/manage/",
            {
                "page": Paginator([], 10).page(1),
                "selected_tab": "following",
                "statuses": [("TODO", "To do")],
                "priorities": [("HIGH", "High")],
            },
        ),
        (
            "project-workspace",
            "management/project_workspace.html",
            "/manage/",
            {
                "project": SimpleNamespace(
                    pk="00000000-0000-0000-0000-000000000014",
                    code="PRJ-1",
                    title="Modernization",
                    approach="TRADITIONAL",
                    default_work_view="gantt",
                    manager=SimpleNamespace(get_full_name="Ana Manager", username="ana"),
                    _meta=SimpleNamespace(model_name="fixture", label_lower="fixture.project"),
                ),
                "tab": "work",
                "can_create_task": True,
                "priorities": [("HIGH", "High")],
            },
        ),
        (
            "topology-matrix",
            "management/topology_matrix.html",
            "/manage/",
            {"dependency_kinds": [("CONTRACT", "Contract")]},
        ),
        (
            "effective-controls",
            "compliance/effective_control_list.html",
            "/manage/",
            {"page": Paginator([], 10).page(1), "total": 0},
        ),
        ("reports", "grc/report_list.html", "/manage/", {"states": [("DRAFT", "Draft")]}),
        ("contract-reviews", "management/contract_review_list.html", "/manage/", {"mine": True}),
        (
            "services",
            "management/service_list.html",
            "/manage/portfolio/services/",
            {
                "page": Paginator([], 10).page(1),
                "filter_id": "services",
                "filter_total": 0,
                "clear_filter_url": "/services.html",
                **status_tabs_context(
                    request.GET, parameter="lifecycle", choices=Lifecycle.choices, clear_url="/services.html"
                ),
                "filter_controls": [
                    {"id": "service-q", "name": "q", "type": "search", "label": "Search"},
                    {
                        "id": "service-type",
                        "name": "type",
                        "type": "select",
                        "label": "Type",
                        "empty_label": "All types",
                        "choices": [("TECHNICAL", "Technical")],
                    },
                ],
            },
        ),
        (
            "catalog",
            "public/resource_list.html",
            "/services/",
            {
                "title": "Services",
                "resource_type": "SERVICE",
                "snapshots": [snapshot],
                "page": Paginator([snapshot], 10).page(1),
            },
        ),
        (
            "catalog-empty",
            "public/resource_list.html",
            "/services/",
            {
                "title": "Services",
                "resource_type": "SERVICE",
                "query": "nonexistent",
                "page": Paginator([], 10).page(1),
            },
        ),
        (
            "detail",
            "public/resource_detail.html",
            "/services/",
            {"snapshot": snapshot, "resource_type": "SERVICE"},
        ),
    ]:
        fixture_request = RequestFactory().get(route)
        fixture_request.resolver_match = resolve(route)
        fixture_request.user = AnonymousUser()
        fixture_context = (
            context
            | {
                "request": fixture_request,
                "management_navigation": management_navigation_state(fixture_request),
            }
            | extra
        )
        fixture_context["management_pinned"] = pinned_navigation(
            fixture_context["management_navigation"],
            compliance_access=False,
        )
        fixture_context["management_sidebar"] = sidebar_navigation(
            fixture_context["management_navigation"],
            compliance_access=False,
        )
        (tmp_path / f"{filename}.html").write_text(
            render_to_string(template, fixture_context, request=fixture_request)
        )
    project = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000014",
        code="PRJ-UI",
        title="Project navigation standardization",
        approach="TRADITIONAL",
        default_work_view="gantt",
        get_approach_display="Hybrid",
        get_status_display="Planned",
        status="PLANNED",
        progress_percent=17,
        health="OVERDUE",
        planned_start=date(2026, 3, 1),
        planned_end=date(2027, 3, 14),
        unit=SimpleNamespace(code="TIC"),
        manager=SimpleNamespace(get_full_name="Ana Manager", username="ana"),
        manager_id="00000000-0000-0000-0000-0000000000a1",
        created_by_id=None,
        unit_id=None,
        get_manager_role_display="Project manager",
        memberships=SimpleNamespace(count=0, all=[]),
        activities=SimpleNamespace(all=[]),
        description="",
        legacy_unplanned=False,
        _meta=SimpleNamespace(model_name="fixture", label_lower="fixture.project"),
    )
    for status, label in [
        ("ACTIVE", "Active"),
        ("PAUSED", "Paused"),
        ("PLANNED", "Planned"),
        ("COMPLETED", "Completed"),
        ("CANCELLED", "Cancelled"),
    ]:
        for access in ["manager", "readonly", "restricted"]:
            variant = SimpleNamespace(**(vars(project) | {"status": status, "get_status_display": label}))
            (tmp_path / f"project-summary-{status}-{access}.html").write_text(
                render_to_string(
                    "management/project_detail.html",
                    context
                    | {
                        "project": variant,
                        "detailed": access != "restricted",
                        "can_execute_project": access == "manager",
                    },
                )
            )
    for tab in [
        "overview",
        "work",
        "kanban",
        "gantt",
        "team",
        "history",
        "management",
        "records",
    ]:
        template = (
            "project_detail"
            if tab == "overview"
            else "project_records"
            if tab == "records"
            else "project_workspace"
        )
        (tmp_path / f"project-{tab}.html").write_text(
            render_to_string(
                f"management/{template}.html",
                context
                | {
                    "project": project,
                    "detailed": True,
                    "tab": "" if tab == "overview" else "management" if tab == "records" else tab,
                    "title": "Costs",
                    "outcomes": {"execution": 0, "dependency_conflict": False},
                    "gantt_data": [],
                    "gantt_editor_data": {},
                    "calendar_data": [],
                    "priorities": [],
                    "workspace_summary": {
                        "total": 0,
                        "done": 0,
                        "overdue": 0,
                        "blocked": 0,
                        "pending_dependency": 0,
                    },
                    "columns": [
                        ("TODO", "To do", Paginator([], 10).page(1), None),
                        ("DONE", "Completed", Paginator([], 10).page(1), None),
                    ],
                },
                request=request,
            )
        )
    batch = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000013",
        original_name="contracts.csv",
        status="UPLOADED",
        summary={},
        error="",
        parameters={},
        get_status_display="Uploaded",
    )
    for filename, ready in [("import-pending", False), ("import-ready", True)]:
        batch.status = "VALIDATED" if ready else "UPLOADED"
        batch.summary = {"rows": 1, "VALID": 1} if ready else {}
        batch.get_status_display = "Validated" if ready else "Uploaded"
        rows = (
            [
                SimpleNamespace(
                    row_number=2,
                    contract=None,
                    normalized_data={
                        "number": "REV-UI",
                        "year": 2026,
                        "company": "Supplier",
                        "unit": "TIC",
                        "instruments": [],
                    },
                    status="VALID",
                    get_status_display="Valid",
                    messages=[],
                )
            ]
            if ready
            else []
        )
        (tmp_path / f"{filename}.html").write_text(
            render_to_string(
                "management/import_detail.html",
                context
                | {
                    "batch": batch,
                    "page": Paginator(rows, 10).page(1),
                    "row_status": "",
                },
            )
        )
    for language in ("en", "es"):
        with override(language):
            (tmp_path / f"public-{language}.html").write_text(
                render_to_string("public/home.html", context | localization_context(request))
            )
    from governance.forms import GovernanceDecisionForm

    for language in ("pt-br", "en", "es"):
        with override(language):
            form = GovernanceDecisionForm(
                initial={
                    "reference": "CGTIC-2026-01",
                    "title": "Prioritize service portal recovery",
                    "unit": "unit",
                    "decision_body": "body",
                    "owner": "owner",
                    "decided_on": date(2026, 7, 14),
                    "due_date": date(2026, 10, 30),
                    "decision": "Execute the resilience plan and track deliveries monthly.",
                    "rationale": "Ensure service continuity and reduce recovery time.",
                    "evidence_url": "https://example.org/decisions/2026-01",
                }
            )
            for field_name, choices in {
                "unit": [("unit", "TIC · Technology, governance and digital transformation unit")],
                "decision_body": [
                    ("body", "CGTIC · Information and Communication Technology Governance Committee")
                ],
                "owner": [("owner", "Person responsible for implementation")],
                "objective": [("", "---------")],
            }.items():
                form.fields[field_name].choices = choices
            decision_context = (
                context
                | localization_context(request)
                | {
                    "form": form,
                    "form_sections": None,
                    "title": form._meta.model._meta.verbose_name,
                    "cancel_url": "/public/",
                }
            )
            (tmp_path / f"decision-{language}.html").write_text(
                render_to_string("management/form.html", decision_context)
            )
            if language == "en":
                invalid = GovernanceDecisionForm(data={"evidence_url": "invalid"})
                (tmp_path / "decision-errors.html").write_text(
                    render_to_string("management/form.html", decision_context | {"form": invalid})
                )
    (tmp_path / "screenshots").mkdir()
    # A real rendered pagination fragment with one selectable result.
    items = [
        SimpleNamespace(id=str(i), code=f"CTL-{i}", title=f"Control {i}", domain="Domain", selected=False)
        for i in range(1, 3)
    ]
    for number in [1, 2]:
        page = Paginator(items, 1).page(number)
        (tmp_path / f"results-{number}.html").write_text(
            render_to_string(
                "management/_control_search_results.html",
                {
                    "page": page,
                    "query": "",
                    "release_id": "old",
                    "search_url": "/search/",
                },
            )
        )
    command = [
        "podman",
        "run",
        "--rm",
        "--shm-size=1g",
        "--security-opt",
        "label=disable",
        "--network",
        "none",
        "-v",
        f"{root}:/app:ro",
        "-v",
        f"{tmp_path}:/fixtures:ro",
        "-v",
        f"{tmp_path / 'screenshots'}:/screenshots",
        "-w",
        "/app",
        "-e",
        "NODE_PATH=/work/node_modules",
        os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
        "node",
        "tests/acceptance/frontend.browser.cjs",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
    command[-1] = "tests/acceptance/ui-refresh.browser.cjs"
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
