from __future__ import annotations

import os
import subprocess

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory

from core.translation_catalog import JavaScriptCatalog
from governance.forms import (
    AccessRoleForm,
    ChangeAssessmentForm,
    ContractForm,
    GLPIConnectionForm,
    GovernanceDecisionForm,
    ITProcessForm,
    PlanningCycleForm,
    ServiceForm,
)
from tests.support.paths import REPO_ROOT
from work.forms import ProjectForm, TaskForm
from work.ppm_forms import GroupForm


@pytest.mark.browser
@pytest.mark.django_db
@pytest.mark.locale("en")
def test_form_section_navigation_in_all_browsers(tmp_path):
    request = RequestFactory().get("/manage/")
    request.user = AnonymousUser()
    (tmp_path / "javascript-catalog.js").write_bytes(JavaScriptCatalog.as_view()(request).content)

    def render(name, form, sections=None):
        html = render_to_string(
            "management/form.html",
            {
                "request": request,
                "form": form,
                "form_sections": sections,
                "title": name,
                "cancel_url": "/",
                "csrf_token": "test",
            },
        )
        (tmp_path / f"{name}.html").write_text(html)

    # These modules all render the same contextual form menu.
    for form_class in (
        GovernanceDecisionForm,
        ServiceForm,
        ITProcessForm,
        ContractForm,
        PlanningCycleForm,
        AccessRoleForm,
        GLPIConnectionForm,
        ProjectForm,
        TaskForm,
        GroupForm,
        ChangeAssessmentForm,
    ):
        render(form_class.__name__, form_class())
    render("prefixed-change", ChangeAssessmentForm(prefix="chg"))
    from django.forms import modelform_factory

    from governance.forms import StyledModelForm
    from governance.models import PlanningImprovementProposal
    from governance.services.planning_workspace import planning_form_sections

    proposal = modelform_factory(
        PlanningImprovementProposal,
        form=StyledModelForm,
        exclude=["plan_revision", "improvement", "description"],
    )()
    render("PlanningImprovementProposal", proposal, planning_form_sections(proposal))

    # Use real server-side validation errors, including one outside Identification.
    invalid = GovernanceDecisionForm(data={"evidence_url": "invalid"})
    render("errors", invalid)
    later_error = GovernanceDecisionForm(data={"evidence_url": "invalid"})
    assert not later_error.is_valid()
    # Isolate an error in a later section without requiring related model fixtures.
    for field in list(later_error.errors):
        if field != "evidence_url":
            del later_error.errors[field]
    render("later-error", later_error)
    render("prefixed", GovernanceDecisionForm(prefix="decision"))
    # A refused change: Identification is complete, Scope and Implementation fail.
    refused = ChangeAssessmentForm(
        data={"title": "Patch", "description": "Patch the bus", "operational_class": "NORMAL"}
    )
    assert not refused.is_valid()
    render("change-errors", refused)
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
            f"{REPO_ROOT}:/app:ro",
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
            "tests/acceptance/form-sections.browser.cjs",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
