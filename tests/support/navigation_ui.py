"""Rendering helpers shared by the navigation UI tests."""

from __future__ import annotations

from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import resolve, reverse

from core.navigation import management_navigation_state, pinned_navigation, sidebar_navigation
from governance.models import GovernanceSettings
from tests.support.client import compact_html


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
    if finding := context.get("finding"):
        request.finding_navigation_source = (
            "compliance-external-reports"
            if getattr(finding, "external_report_id", None)
            else "compliance-assessments"
        )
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
    return compact_html(body[body.index('<aside class="sidebar"') : body.index("</aside>")])


def _breadcrumbs(body):
    start = body.index('<nav class="management-breadcrumbs"')
    return body[start : body.index("</nav>", start)]
