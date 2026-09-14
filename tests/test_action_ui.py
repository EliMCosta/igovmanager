from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve
from django.views.i18n import JavaScriptCatalog


@pytest.fixture
def action_pages():
    request = RequestFactory().get("/management/")
    request.resolver_match = resolve("/management/")
    request.user = AnonymousUser()
    key = "00000000-0000-0000-0000-000000000001"
    common = {"request": request, "csrf_token": "action-test-token"}
    task = SimpleNamespace(
        pk=key,
        title="Revisar o inventário de serviços e dependências institucionais",
        status="IN_PROGRESS",
        is_terminal=False,
        source_managed=False,
        required_role="Gestor",
        checklist=SimpleNamespace(all=[], count=0),
        comments=SimpleNamespace(all=[]),
        activities=SimpleNamespace(all=[]),
    )
    task_base_context = common | {"task": task, "task_structure_label": "Tarefa"}
    task_context = task_base_context | {"can_execute": True, "can_assign": True, "can_cancel": True}
    notification = SimpleNamespace(
        pk=key, title="Contrato de infraestrutura próximo ao vencimento", severity="INFO", read_at=None
    )
    evidence = SimpleNamespace(
        pk=key, title="Relatório externo de auditoria", url="https://example.org/evidencia", file=None
    )
    rule = SimpleNamespace(
        pk=key,
        role_a=SimpleNamespace(name="Solicitante"),
        role_b=SimpleNamespace(name="Aprovador"),
        active=True,
    )
    pages = {
        "task": render_to_string("management/task_detail.html", task_context),
        "readonly": render_to_string("management/task_detail.html", task_base_context),
        "notifications": render_to_string(
            "management/notification_list.html", common | {"page": Paginator([notification], 10).page(1)}
        ),
        "evidence": render_to_string("compliance/evidence_list.html", common | {"evidence": [evidence]}),
        "rules": render_to_string("management/segregation_rule_list.html", common | {"rules": [rule]}),
        "contracts": render_to_string(
            "management/contract_list.html", common | {"page": Paginator([], 10).page(1)}
        ),
    }
    component = Template("""{% extends "management/base.html" %}{% block content %}
      <h1>Ações</h1><div class="ui-table-scroll" style="height:100px"><table class="ui-table"><tr><td>
      <div data-action-menu="Ações da conexão"><form method="post" action="/sync/">{% csrf_token %}<button>Sincronizar agora</button></form><a href="/task.html">Abrir tarefa</a></div>
      </td></tr></table></div>
      <div data-action-menu="Vazio"></div>
      <div data-action-menu="Duas ações" data-action-menu-scope data-action-row><a class="ui-button" href="/task.html">Editar linha</a><form data-secondary-action method="post"><button class="ui-button ui-button-destructive">Remover linha</button></form></div>
      <div data-action-menu="Três ações" data-action-menu-scope data-action-row><a class="ui-button" href="/task.html">Editar outra linha</a><a class="ui-button" data-secondary-action href="/task.html">Criar vínculo</a><form data-secondary-action method="post"><button class="ui-button ui-button-destructive">Remover outra linha</button></form></div><div id="dynamic"></div>
      {% include "management/_pagination.html" %}
      {% endblock %}""")
    pages["components"] = component.render(Context(common | {"page": Paginator(range(30), 10).page(2)}))
    return pages


def test_action_templates_preserve_semantics(action_pages):
    assert 'aria-label="Editar incompatibilidade entre Solicitante e Aprovador"' in action_pages["rules"]
    assert ">Remover</button>" in action_pages["rules"]
    assert 'aria-label="Abrir evidência externa: Relatório externo de auditoria"' in action_pages["evidence"]
    assert (
        'aria-label="Marcar como lida: Contrato de infraestrutura próximo ao vencimento"'
        in action_pages["notifications"]
    )
    assert "data-secondary-action" in action_pages["task"]
    assert "data-secondary-action" not in action_pages["readonly"]
    assert 'name="justification" required' in action_pages["task"]
    assert "/block/" in action_pages["task"] and "/cancel/" in action_pages["task"]


def test_action_menus_in_browsers(tmp_path, action_pages):
    if os.environ.get("GOVTIC_FRONTEND_BROWSER") != "1":
        pytest.skip("Set GOVTIC_FRONTEND_BROWSER=1 to run browsers in Podman.")
    root = Path(__file__).resolve().parents[1]
    for name, html in action_pages.items():
        (tmp_path / f"{name}.html").write_text(html)
    (tmp_path / "javascript-catalog.js").write_bytes(
        JavaScriptCatalog.as_view()(RequestFactory().get("/jsi18n/")).content
    )
    (tmp_path / "screenshots").mkdir()
    result = subprocess.run(
        [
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
            "acceptance/action-ui.browser.cjs",
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
