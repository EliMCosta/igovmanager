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

from compliance.models import ComplianceProgram, EvidenceArtifact
from tests.support.paths import REPO_ROOT as REPO_ROOT
from work.forms import TaskAssignmentForm


def render_action_pages():
    request = RequestFactory().get("/manage/")
    request.resolver_match = resolve("/manage/")
    request.user = AnonymousUser()
    key = "00000000-0000-0000-0000-000000000001"
    common = {"request": request, "csrf_token": "action-test-token"}
    task = SimpleNamespace(
        pk=key,
        title="Review the inventory of institutional services and dependencies",
        display_title="Review the inventory of institutional services and dependencies",
        status="IN_PROGRESS",
        is_terminal=False,
        source_managed=False,
        required_role="Manager",
        checklist=SimpleNamespace(all=[], count=0),
        comments=SimpleNamespace(all=[]),
        activities=SimpleNamespace(all=[]),
    )
    task_base_context = common | {"task": task, "task_structure_label": "Task"}
    with mock.patch("work.permissions.task_assignee_queryset", return_value=get_user_model().objects.none()):
        assignment_form = TaskAssignmentForm(task=task)
    task_context = task_base_context | {
        "can_execute": True,
        "can_assign": True,
        "can_cancel": True,
        "assignment_form": assignment_form,
    }
    notification = SimpleNamespace(
        pk=key,
        title="Infrastructure contract nearing expiration",
        display_title="Infrastructure contract nearing expiration",
        severity="INFO",
        read_at=None,
    )
    evidence = EvidenceArtifact(
        pk=key,
        title="External audit report",
        url="https://example.org/evidence",
        program=ComplianceProgram(code="AUDIT", name="Audit"),
    )
    rule = SimpleNamespace(
        pk=key,
        role_a=SimpleNamespace(name="Requester", display_name="Requester"),
        role_b=SimpleNamespace(name="Approver", display_name="Approver"),
        reason="",
        active=True,
    )
    pages = {
        "task": render_to_string("management/task_detail.html", task_context),
        "readonly": render_to_string("management/task_detail.html", task_base_context),
        "notifications": render_to_string(
            "management/notification_list.html", common | {"page": Paginator([notification], 10).page(1)}
        ),
        "evidence": render_to_string("compliance/evidence_list.html", common | {"evidence": [evidence]}),
        "rules": render_to_string(
            "management/segregation_rule_list.html",
            common | {"rules": [rule], "can_create": True, "can_update": True, "can_delete": True},
        ),
        "contracts": render_to_string(
            "management/contract_list.html", common | {"page": Paginator([], 10).page(1)}
        ),
    }
    component = Template("""{% extends "management/base.html" %}{% block content %}
      <h1>Actions</h1><div class="ui-table-scroll" style="height:100px"><table class="ui-table"><tr><td>
      <div data-action-menu="Connection actions"><form method="post" action="/sync/">{% csrf_token %}<button>Sync now</button></form><a href="/task.html">Open task</a></div>
      </td></tr></table></div>
      <div data-action-menu="Empty"></div>
      <div data-action-menu="Two actions" data-action-menu-scope data-action-row><a class="ui-button" href="/task.html">Edit row</a><form data-secondary-action method="post"><button class="ui-button ui-button-destructive">Remove row</button></form></div>
      <div data-action-menu="Three actions" data-action-menu-scope data-action-row><a class="ui-button" href="/task.html">Edit another row</a><a class="ui-button" data-secondary-action href="/task.html">Create link</a><form data-secondary-action method="post"><button class="ui-button ui-button-destructive">Remove another row</button></form></div><div id="dynamic"></div>
      {% include "management/_pagination.html" %}
      {% endblock %}""")
    pages["components"] = component.render(Context(common | {"page": Paginator(range(30), 10).page(2)}))
    page_wrapper = Template("""{% extends "management/base.html" %}{% block content %}
      {% include partial %}
    {% endblock %}""")
    pages["gantt-blocked"] = page_wrapper.render(
        Context(
            common
            | {
                "partial": "management/_project_gantt.html",
                "project": SimpleNamespace(pk=key),
                "gantt_editor_data": {"can_edit": False, "reason": "Management access is required."},
                "gantt_data": [],
                "calendar_data": [],
            }
        )
    )
    pages["gantt-editable"] = page_wrapper.render(
        Context(
            common
            | {
                "partial": "management/_project_gantt.html",
                "project": SimpleNamespace(pk=key),
                "gantt_editor_data": {
                    "project": key,
                    "can_edit": True,
                    "can_create": True,
                    "tasks": [],
                    "dependencies": [],
                    "users": [],
                },
                "gantt_data": [],
                "calendar_data": [],
            }
        )
    )
    pages["planning-downloads"] = page_wrapper.render(
        Context(
            common
            | {
                "partial": "management/_planning_plan.html",
                "section": "actions",
                "can_export_planning": True,
                "revision": SimpleNamespace(pk=key, plan=SimpleNamespace(kind="TACTICAL")),
            }
        )
    )
    checklist = SimpleNamespace(
        pk=key,
        title="Check the institutional service inventory and its evidence",
        completed=False,
        not_applicable=False,
    )
    full_task = SimpleNamespace(**(vars(task) | {"checklist": SimpleNamespace(all=[checklist], count=1)}))
    pages["task-full"] = render_to_string(
        "management/task_detail.html",
        task_context
        | {
            "task": full_task,
            "can_edit_content": True,
            "can_work_checklist": True,
            "checklist_total": 1,
            "checklist_done": 0,
            "task_level_attachments": [
                SimpleNamespace(
                    pk=key,
                    available=True,
                    original_name="Institutional service inventory.pdf",
                    size=2048,
                    can_remove=True,
                )
            ],
        },
    )
    showcase = Template("""{% extends "management/base.html" %}{% load i18n %}{% block content %}
      <header class="page-header"><h1>Action controls</h1>
        <div id="overflow-header" class="page-header-actions" data-action-overflow data-action-limit="3">
          <a class="ui-button ui-button-secondary" href="/task.html">{% include "_action_icon.html" with name="edit" label=_("Edit") %}</a>
          <a class="ui-button ui-button-secondary" href="/task.html">{% include "_action_icon.html" with name="history" label=_("History") %}</a>
          <form method="post" action="/remove/">{% csrf_token %}<button class="ui-button ui-button-destructive">{% include "_action_icon.html" with name="delete" label=_("Remove") %}</button></form>
          <a class="ui-button ui-button-secondary" href="/download/">{% include "_action_icon.html" with name="download" label=_("Download") %}</a>
          <form method="post" action="/approve/">{% csrf_token %}<button class="ui-button ui-button-success" data-action-keep>{% include "_action_icon.html" with name="check" label=_("Approve") %}</button></form>
        </div>
      </header>
      <section class="panel"><h2>Functional colors</h2><div class="flex flex-wrap gap-2" id="tones">
        <button class="ui-button ui-button-success" type="button">{% include "_action_icon.html" with name="check" label=_("Finish") %}</button>
        <button class="ui-button ui-button-warning" type="button">{% include "_action_icon.html" with name="warning" label=_("Block") %}</button>
        <button class="ui-button ui-button-destructive" type="button">{% include "_action_icon.html" with name="delete" label=_("Remove") %}</button>
        <button class="ui-button ui-button-primary" type="button">{% include "_action_icon.html" with name="save" label=_("Save") %}</button>
      </div></section>
      <section class="panel"><h2>Record actions</h2><div id="overflow-row" class="flex flex-wrap gap-2" data-action-overflow data-action-row data-action-limit="2">
        <a class="ui-button ui-button-secondary ui-button-icon" data-action-touch-label href="/task.html">{% include "_action_icon.html" with name="edit" label=_("Edit") action_context="Institutional service inventory" %}</a>
        <a class="ui-button ui-button-secondary ui-button-icon" data-action-touch-label href="/download/">{% include "_action_icon.html" with name="download" label=_("Download") action_context="Institutional service inventory.pdf" %}</a>
        <form method="post" action="/remove/">{% csrf_token %}<button class="ui-button ui-button-destructive">{% include "_action_icon.html" with name="delete" label=_("Remove") %}</button></form>
      </div></section>
      {% include "management/_pagination.html" %}
    {% endblock %}""")
    pages["showcase"] = showcase.render(Context(common | {"page": Paginator(range(30), 10).page(2)}))
    return pages


@pytest.fixture
def action_pages():
    return render_action_pages()
