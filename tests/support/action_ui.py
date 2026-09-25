from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve

from tests.support.paths import REPO_ROOT as REPO_ROOT
from work.forms import TaskAssignmentForm


@pytest.fixture
def action_pages():
    request = RequestFactory().get("/manage/")
    request.resolver_match = resolve("/manage/")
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
    with mock.patch("work.permissions.task_assignee_queryset", return_value=get_user_model().objects.none()):
        assignment_form = TaskAssignmentForm(task=task)
    task_context = task_base_context | {
        "can_execute": True,
        "can_assign": True,
        "can_cancel": True,
        "assignment_form": assignment_form,
    }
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
