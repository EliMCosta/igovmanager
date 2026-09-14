from __future__ import annotations

import json
import os
import subprocess
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from django import forms
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings
from django.urls import resolve
from django.utils.translation import override
from django.views.i18n import JavaScriptCatalog

from core.form_presentation import field_presentation, form_layout
from core.forms import TotpAuthenticationForm
from core.navigation import management_navigation_state, sidebar_navigation
from governance.grc_forms import GRCReportForm
from governance.services.grc_reports import DEFAULT_COLUMNS, PERFORMANCE_COLUMNS, RISK_COLUMNS


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def assert_references_resolve(html):
    elements = Elements(html).elements
    ids = [attrs["id"] for _, attrs in elements if "id" in attrs]
    assert len(ids) == len(set(ids)), "Duplicate HTML IDs"
    for _, attrs in elements:
        for attribute in ("aria-describedby", "aria-labelledby", "for"):
            for reference in attrs.get(attribute, "").split():
                assert reference in ids, (attribute, reference)
        if attrs.get("href", "").startswith("#"):
            assert attrs["href"][1:] in ids


class ReviewForm(forms.Form):
    name = forms.CharField(label="Nome", help_text="Informe o nome.")
    groups = forms.MultipleChoiceField(
        label="Grupos",
        choices=[("one", "Primeiro"), ("two", "Segundo")],
        widget=forms.CheckboxSelectMultiple,
        help_text="Escolha um grupo.",
    )
    control = forms.CharField(label="Controle", help_text="Escolha um controle.")


def review_form(*, multiple=False, prefix=None):
    form = ReviewForm(data={}, prefix=prefix)
    form.control_picker = {
        "field_name": "control",
        "search_url": "/search/",
        "selected_items": [],
        "multiple": multiple,
        "release_field_id": "",
        "help": "Pesquise controles.",
    }
    return form


@pytest.mark.parametrize("multiple", [True, False])
@pytest.mark.parametrize("prefix", [None, "review"])
def test_form_errors_help_choices_and_picker_references(multiple, prefix):
    form = review_form(multiple=multiple, prefix=prefix)
    html = render_to_string("management/_form_errors.html", {"form": form})
    html += "".join(
        render_to_string("management/_form_field.html", {"form": form, "field": field}) for field in form
    )
    assert_references_resolve(html)
    assert f'id="{form["control"].auto_id}"' in html
    assert "data-control-picker" in html
    assert '<fieldset class="form-choice-group"' in html
    assert 'aria-invalid="true"' in html
    assert 'class="ui-input"' in html


@pytest.mark.parametrize("prefix", [None, "review"])
def test_contextual_sections_preserve_fields_values_and_error_references(prefix):
    class ContextForm(forms.Form):
        layout_sections = (
            {"title": "Identification", "fields": ("reference", "title", "removed")},
            {"title": "Optional", "fields": ("url", "amount"), "secondary": True},
        )
        field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}
        token = forms.CharField(widget=forms.HiddenInput)
        reference = forms.CharField(max_length=60)
        title = forms.CharField()
        url = forms.URLField(required=False, help_text="Use HTTPS.")
        amount = forms.IntegerField(required=False)
        added = forms.CharField(required=False)

    form = ContextForm(prefix=prefix, initial={"token": "keep", "amount": 0})
    form.fields["reference"].description = "A reference shared with the originating system."
    form.field_presentation["reference"]["guidance"] = "disclosure"
    layout = form_layout(form)
    assert layout["sections"][1]["open"] is True  # Zero is a saved value.
    assert [f.name for s in layout["sections"] for f in s["fields"]] == [
        "reference",
        "title",
        "url",
        "amount",
        "added",
    ]
    html = render_to_string("management/_form_fields.html", {"form": form})
    assert_references_resolve(html)
    assert html.count(f'id="{form["token"].auto_id}"') == 1
    assert 'value="keep"' in html
    assert '<details class="field-guidance">' in html
    assert f"{form['reference'].auto_id}_description" in html
    assert field_presentation(form["amount"])["size"] == "compact"

    data = {
        form.add_prefix("token"): "keep",
        form.add_prefix("reference"): "REF",
        form.add_prefix("title"): "Title",
        form.add_prefix("url"): "invalid",
    }
    bound = ContextForm(data=data, prefix=prefix)
    assert not bound.is_valid()
    assert form_layout(bound)["sections"][1]["open"] is True
    html = render_to_string("management/_form_fields.html", {"form": bound})
    assert_references_resolve(html)
    assert '<details class="form-section" open>' in html
    assert f'href="#{bound["url"].id_for_label}"' in html


def test_required_sections_never_collapse_and_bad_presentation_fails_clearly():
    class RequiredForm(forms.Form):
        layout_sections = ({"title": "Required", "fields": ("title",), "secondary": True},)
        title = forms.CharField()

    form = RequiredForm()
    assert not form_layout(form)["sections"][0]["secondary"]
    form.layout_sections *= 2
    with pytest.raises(ValueError, match="multiple form sections"):
        form_layout(form)
    form.field_presentation = {"title": {"size": "unknown"}}
    with pytest.raises(ValueError, match="Invalid field presentation"):
        field_presentation(form["title"])


def test_release_collection_preserves_hashes_and_supports_older_source_mtimes(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    css = source / "app.css"
    font = source / "font.woff2"
    css.write_text('@font-face { src: url("font.woff2"); }')
    font.write_bytes(b"font-v1")
    target = tmp_path / "collected"
    storages = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
    }
    with override_settings(
        STATICFILES_DIRS=[source],
        STATIC_ROOT=target,
        STORAGES=storages,
        STATICFILES_FINDERS=["django.contrib.staticfiles.finders.FileSystemFinder"],
    ):
        call_command("collectreleaseassets", verbosity=0)
        first = json.loads((target / "staticfiles.json").read_text())
        font.write_bytes(b"font-v2")
        os.utime(font, (1, 1))
        call_command("collectreleaseassets", verbosity=0)
        second = json.loads((target / "staticfiles.json").read_text())
        assert first["paths"]["font.woff2"] != second["paths"]["font.woff2"]
        assert first["paths"]["app.css"] != second["paths"]["app.css"]
        for manifest in (first, second):
            for asset in manifest["paths"].values():
                assert (target / asset).exists()
        font.write_bytes(b"font-v1")
        os.utime(font, (1, 1))
        call_command("collectreleaseassets", verbosity=0)
        assert json.loads((target / "staticfiles.json").read_text())["paths"] == first["paths"]
        css.write_text('body { background: url("missing.png"); }')
        with pytest.raises(ValueError):
            call_command("collectreleaseassets", verbosity=0)
        assert json.loads((target / "staticfiles.json").read_text())["paths"] == first["paths"]


@pytest.mark.django_db
@override("pt-br")
def test_frontend_interactions_in_all_browsers(tmp_path):
    if os.environ.get("GOVTIC_FRONTEND_BROWSER") != "1":
        pytest.skip("Set GOVTIC_FRONTEND_BROWSER=1 to run browsers in Podman.")
    root = Path(__file__).resolve().parents[1]
    request = RequestFactory().get("/management/")
    request.resolver_match = resolve("/management/")
    request.user = AnonymousUser()
    from core.context_processors import localization_context

    (tmp_path / "javascript-catalog.js").write_bytes(JavaScriptCatalog.as_view()(request).content)
    context = {
        **localization_context(request),
        "request": request,
        "management_navigation": management_navigation_state(request),
        "unread_notifications": 0,
        "counts": {"services": 6, "contracts": 12, "processes": 4, "suppliers": 8},
        "risk_count": 2,
        "filters": {"scope_label": "Todo o meu escopo"},
        "charts": {"compliance": {"state": "empty", "total_url": "/services.html"}},
        "kpis": [
            {
                "label": label,
                "value": 2,
                "detail": "Requer acompanhamento",
                "icon": icon,
                "url": "/services.html",
                "value_url": "/services.html",
                "detail_url": "/services.html",
            }
            for label, icon in [
                ("Objetivos em atenção", "target"),
                ("Riscos altos ou críticos", "risk"),
                ("Indicadores em atenção", "indicator"),
                ("Cobertura de conformidade", "check-circle"),
                ("Continuidade em atenção", "continuity"),
                ("Contratos críticos exigindo ação", "contracts"),
            ]
        ],
        "planning_overview": [
            {
                "label": label,
                "value": value,
                "url": "/dashboard.html#scope-priorities-title",
                "attention": value > 0 and label not in {"Ciclos acessíveis", "Planos aprovados"},
            }
            for label, value in [
                ("Ciclos acessíveis", 3),
                ("Planos aprovados", 2),
                ("Ciclos em atenção", 1),
                ("Autorizações pendentes", 5),
                ("Regularizações vencidas", 2),
                ("Melhorias abertas", 8),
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
                    "Direção e governança",
                    ["Decisões abertas", "Documentos direcionadores em atenção", "Lacunas RASCI"],
                ),
                (
                    "Portfólio",
                    [
                        "Projetos ativos",
                        "Projetos em atenção",
                        "Serviços ativos",
                        "Processos ativos",
                        "Fornecedores visíveis",
                        "Contratos ativos",
                    ],
                ),
                (
                    "Operação e resiliência",
                    [
                        "Mudanças aguardando decisão",
                        "Planos de continuidade em atenção",
                        "Ações de fornecedores vencidas",
                        "Nota média dos fornecedores",
                    ],
                ),
            ]
        ],
        "priorities": [
            {
                "domain": "PDCA",
                "tone": "danger",
                "title": "PDTI-2026 · revisão 2",
                "url": "/services.html",
                "unit": "TIC, INFRA",
                "state": "5 autorizações pendentes · 2 regularizações vencidas · 8 melhorias abertas",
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
            "units": [SimpleNamespace(pk="review", code="TIC", name="Unidade de tecnologia e governança")]
        },
    }
    context["management_sidebar"] = sidebar_navigation(
        context["management_navigation"],
        global_capabilities=context["global_capabilities"],
        compliance_access=False,
    )
    for multiple in [True, False]:
        form = review_form(multiple=multiple)
        form.fields["groups"].required = False
        form.data = {"groups": ["invalid"]}
        context.update(
            form=form,
            title="Revisão do formulário",
            cancel_url="/public/",
            form_sections=[
                {"title": "Dados", "fields": [form["name"]]},
                {"title": "Adicionais", "fields": [form["groups"]], "secondary": True},
                {"title": "Controles", "fields": [form["control"]]},
            ],
        )
        html = render_to_string("management/form.html", context)
        # Same catalog contract as GuidingDocumentForm, using disposable markup.
        catalog = '<label for="catalog">Catálogo</label><select id="catalog" name="catalog_release" data-control-catalog hx-get="/search/" hx-target="#id_control_results" hx-trigger="change" hx-sync="closest form:replace"><option value="old">Antigo</option><option value="new">Novo</option></select>'
        html = html.replace('<fieldset class="control-picker"', catalog + '<fieldset class="control-picker"')
        (tmp_path / f"form-{multiple}.html").write_text(html)
    (tmp_path / "public.html").write_text(render_to_string("public/home.html", context | {"form": None}))
    workflow_template = Template(
        '{% extends "management/base.html" %}{% block content %}'
        '<div class="content-heading"><div><h1>{{ workflow_title }}</h1></div>'
        '<div class="flex">{% include "management/_workflow_controls.html" %}</div></div>'
        '<section class="panel"><h2>Prévia pública</h2><p>Conteúdo para revisão.</p></section>'
        "{% endblock %}"
    )
    for label, title in [("short", "Publicação"), ("long", "ACE-PETIPDTI-2026 — PETI/PDTI 2026–2027")]:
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
                                    pk=1, username="revisor", get_full_name="Revisor responsável"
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
        '<h1>Resultados</h1>{% include "management/_pagination.html" %}{% endblock %}'
    )
    pagination_request = RequestFactory().get("/pagination.html", {"q": "rede", "results": "2"})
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
        title="Atendimento de tecnologia",
        revision=1,
        get_absolute_url="/detail.html",
        payload={
            "name": "Atendimento de tecnologia",
            "service_type": "Serviço técnico",
            "description": "Suporte aos serviços digitais da organização.",
            "request_instructions": "Acesse o portal de atendimento.",
            "audience": "Servidores e colaboradores",
            "request_url": "https://example.org/" + "atendimento" * 15,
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
                        "title": "Governança de tecnologia",
                        "body": "Informações sobre os serviços, processos e contratos de tecnologia da organização, com responsabilidade, transparência e acompanhamento público das decisões e dos investimentos realizados para atender às necessidades da sociedade e dos servidores.",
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
            "title": "Plano institucional de governança e transformação digital para serviços públicos acessíveis",
            "kind": "Plano institucional",
            "code": "PLAN-2026",
            "revision": 2,
            "summary": "Diretrizes para melhorar os serviços públicos de tecnologia.",
            "issuer": "Secretaria de Governança",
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
                "title": "Contratos",
                "resource_type": "CONTRACT",
                "query": "rede",
                "snapshots": [
                    SimpleNamespace(
                        get_absolute_url="/detail.html",
                        payload={
                            "number": "2026-001",
                            "supplier": "Fornecedor de infraestrutura e serviços de tecnologia da informação",
                            "object": "Operação dos serviços digitais e conectividade da organização.",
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
        public_request = RequestFactory().get("/contracts/", {"q": "rede"})
        public_request.resolver_match = resolve("/contracts/")
        public_request.user = AnonymousUser()
        (tmp_path / f"{filename}.html").write_text(
            render_to_string(template, context | extra | {"request": public_request})
        )
    for filename, template, route, extra in [
        (
            "report-form",
            "grc/report_form.html",
            "/management/",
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
            "/management/",
            {"form": review_form(), "title": "Avaliação de controles", "cancel_url": "/public.html"},
        ),
        ("dashboard", "management/dashboard.html", "/management/", {"tab": "summary"}),
        ("dashboard-planning", "management/dashboard.html", "/management/", {"tab": "planning"}),
        ("help", "management/help.html", "/management/help/", {}),
        (
            "settings",
            "management/settings_overview.html",
            "/management/settings/",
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
            "/management/settings/users/",
            {"page": Paginator([], 10).page(1)},
        ),
        (
            "tasks",
            "management/task_list.html",
            "/management/",
            {
                "page": Paginator([], 10).page(1),
                "selected_tab": "following",
                "statuses": [("TODO", "A fazer")],
                "priorities": [("HIGH", "Alta")],
            },
        ),
        (
            "project-workspace",
            "management/project_workspace.html",
            "/management/",
            {
                "project": SimpleNamespace(
                    pk="00000000-0000-0000-0000-000000000014",
                    code="PRJ-1",
                    title="Modernização",
                    approach="TRADITIONAL",
                    okr_enabled=True,
                    manager=SimpleNamespace(get_full_name="Ana Gestora", username="ana"),
                    _meta=SimpleNamespace(model_name="fixture", label_lower="fixture.project"),
                ),
                "tab": "work",
                "can_create_task": True,
                "priorities": [("HIGH", "Alta")],
            },
        ),
        (
            "topology-matrix",
            "management/topology_matrix.html",
            "/management/",
            {"dependency_kinds": [("CONTRACT", "Contrato")]},
        ),
        (
            "effective-controls",
            "compliance/effective_control_list.html",
            "/management/",
            {"page": Paginator([], 10).page(1), "total": 0},
        ),
        ("reports", "grc/report_list.html", "/management/", {"states": [("DRAFT", "Rascunho")]}),
        ("contract-reviews", "management/contract_review_list.html", "/management/", {"mine": True}),
        (
            "services",
            "management/service_list.html",
            "/management/services/",
            {
                "page": Paginator([], 10).page(1),
                "filter_id": "services",
                "filter_total": 0,
                "clear_filter_url": "/services.html",
                "filter_controls": [
                    {"id": "service-q", "name": "q", "type": "search", "label": "Pesquisar"},
                    {
                        "id": "service-type",
                        "name": "type",
                        "type": "select",
                        "label": "Tipo",
                        "empty_label": "Todos os tipos",
                        "choices": [("TECHNICAL", "Técnico")],
                    },
                ],
            },
        ),
        (
            "catalog",
            "public/resource_list.html",
            "/services/",
            {
                "title": "Serviços",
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
                "title": "Serviços",
                "resource_type": "SERVICE",
                "query": "inexistente",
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
        fixture_context["management_sidebar"] = sidebar_navigation(
            fixture_context["management_navigation"],
            global_capabilities=fixture_context["global_capabilities"],
            compliance_access=False,
        )
        (tmp_path / f"{filename}.html").write_text(
            render_to_string(template, fixture_context, request=fixture_request)
        )
    project = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000014",
        code="PRJ-UI",
        title="Padronização da navegação do projeto",
        approach="TRADITIONAL",
        okr_enabled=True,
        get_approach_display="Híbrido",
        get_status_display="Planejado",
        status="PLANNED",
        progress_percent=17,
        health="OVERDUE",
        planned_start=date(2026, 3, 1),
        planned_end=date(2027, 3, 14),
        unit=SimpleNamespace(code="TIC"),
        manager=SimpleNamespace(get_full_name="Ana Gestora", username="ana"),
        manager_id="00000000-0000-0000-0000-0000000000a1",
        okr_visible=True,
        created_by_id=None,
        unit_id=None,
        get_manager_role_display="Gestor do projeto",
        memberships=SimpleNamespace(count=0, all=[]),
        activities=SimpleNamespace(all=[]),
        description="",
        legacy_unplanned=False,
        _meta=SimpleNamespace(model_name="fixture", label_lower="fixture.project"),
    )
    for status, label in [
        ("ACTIVE", "Ativo"),
        ("PAUSED", "Pausado"),
        ("PLANNED", "Planejado"),
        ("COMPLETED", "Concluído"),
        ("CANCELLED", "Cancelado"),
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
        "okrs",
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
                    "title": "Custos",
                    "outcomes": {"execution": 0, "okr_progress": None, "measurement_coverage": 0},
                    "gantt_data": [],
                    "gantt_editor_data": {},
                    "calendar_data": [],
                    "priorities": [],
                    "workspace_summary": {"total": 0, "done": 0, "overdue": 0, "blocked": 0},
                    "columns": [("TODO", "A fazer", []), ("DONE", "Concluído", [])],
                },
                request=request,
            )
        )
    batch = SimpleNamespace(
        pk="00000000-0000-0000-0000-000000000013",
        original_name="contratos.csv",
        status="UPLOADED",
        summary={},
        error="",
        parameters={},
        get_status_display="Enviado",
    )
    for filename, ready in [("import-pending", False), ("import-ready", True)]:
        batch.status = "VALIDATED" if ready else "UPLOADED"
        batch.summary = {"rows": 1, "VALID": 1} if ready else {}
        batch.get_status_display = "Validado" if ready else "Enviado"
        rows = (
            [
                SimpleNamespace(
                    row_number=2,
                    contract=None,
                    normalized_data={
                        "number": "REV-UI",
                        "year": 2026,
                        "company": "Fornecedor",
                        "unit": "TIC",
                        "instruments": [],
                    },
                    status="VALID",
                    get_status_display="Válida",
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
                    "decision": "Executar o plano de resiliência e acompanhar as entregas mensalmente.",
                    "rationale": "Assegurar a continuidade dos serviços e reduzir o tempo de recuperação.",
                    "evidence_url": "https://example.org/decisions/2026-01",
                }
            )
            for field_name, choices in {
                "unit": [("unit", "TIC · Unidade de tecnologia, governança e transformação digital")],
                "decision_body": [
                    ("body", "CGTIC · Comitê de Governança de Tecnologia da Informação e Comunicação")
                ],
                "owner": [("owner", "Pessoa responsável pela implementação")],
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
            if language == "pt-br":
                invalid = GovernanceDecisionForm(data={"evidence_url": "invalid"})
                (tmp_path / "decision-errors.html").write_text(
                    render_to_string("management/form.html", decision_context | {"form": invalid})
                )
    (tmp_path / "screenshots").mkdir()
    # A real rendered pagination fragment with one selectable result.
    items = [
        SimpleNamespace(id=str(i), code=f"CTL-{i}", title=f"Controle {i}", domain="Domínio", selected=False)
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
        "acceptance/frontend.browser.cjs",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
    command[-1] = "acceptance/ui-refresh.browser.cjs"
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
