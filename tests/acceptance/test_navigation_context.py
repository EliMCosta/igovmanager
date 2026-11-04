import json
import os
import subprocess
from urllib.parse import urlencode

import pytest
from django.forms.models import model_to_dict
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from compliance.services.diligences import create_external_audit_engagement
from compliance.services.findings import create_external_audit_report, create_external_finding
from core.models import AccessRole, Capability, RoleAssignment, UserIdentity
from tests.support import institutional_grc, scrum
from tests.support.paths import REPO_ROOT
from tests.support.planning import _approved_foundation, _cycle, _revision, _tactical_plan
from tests.support.project_workspace import project_setup as project_setup

catalog_factory = institutional_grc.catalog_factory
grc_case = institutional_grc.grc_case
scrum_setup = scrum.scrum_setup


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.locale("en")
def test_navigation_context_in_all_browsers(
    client, user_factory, unit, live_server, grc_case, scrum_setup, tmp_path, settings
):
    manager = user_factory(superuser=True)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    UserIdentity.objects.filter(user=manager).update(preferred_language="")
    role = AccessRole.objects.create(code="NAV_BROWSER", name="Browser navigation")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=role)
    directory_user = user_factory(role=None)
    directory_user.first_name = "Responsive Directory"
    directory_user.last_name = "Person"
    directory_user.save(update_fields=["first_name", "last_name"])
    directory_role = AccessRole.objects.create(
        code="NAV_LONG_DIRECTORY_ROLE", name="A long responsibility in an organizational unit"
    )
    RoleAssignment.objects.create(user=directory_user, role=directory_role, unit=unit)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    consolidated = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="CONS")
    foundation, _ = _approved_foundation(consolidated, manager, approver, unit)
    historical = _revision(consolidated.plans.get(), foundation, manager)
    type(historical).objects.filter(pk=historical.pk).update(state="SUPERSEDED")
    historical.refresh_from_db()
    _revision(consolidated.plans.get(), foundation, manager, predecessor=historical)
    assessment = institutional_grc.failed_assessment(grc_case)
    finding = assessment.findings.get()
    # Only the finding owner decides its destination.
    type(finding).objects.filter(pk=finding.pk).update(owner=manager)
    client.force_login(manager)
    edit = reverse("management:planning-cycle-edit", args=[cycle.pk])
    form = client.get(edit).context["form"]
    create_data = model_to_dict(cycle, fields=form._meta.fields)
    forms = []
    for selected_cycle, plan, revision in (
        (cycle, cycle.plans.get(kind="STRATEGIC"), None),
        (cycle, _tactical_plan(cycle), None),
        (consolidated, consolidated.plans.get(), historical),
    ):
        query = {"plan": plan.pk}
        if revision:
            query["revision"] = revision.pk
        for route, pk in (
            ("planning-cycle-edit", selected_cycle.pk),
            ("planning-profile", selected_cycle.template_id),
        ):
            path = reverse("management:" + route, args=[pk]) + "?" + urlencode(query)
            response = client.get(path)
            assert response.status_code == 200
            forms.append({"path": path, "destination": response.context["cancel_url"], "kind": route})
    _, _, baseline, procedure, _ = grc_case
    settings.MEDIA_ROOT = tmp_path / "media"
    engagement = create_external_audit_engagement(
        program=baseline.program,
        actor=manager,
        reference="AUD-NAV",
        title="Navigation audit",
        audit_firm="Independent audit",
        scope="Control findings",
        starts_on=timezone.localdate(),
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=manager,
        reference="REP-NAV",
        title="Navigation report",
        issued_on=timezone.localdate(),
        received_on=timezone.localdate(),
        response_due_date=timezone.localdate(),
        upload=institutional_grc.pdf_upload(),
    )
    external_finding = create_external_finding(
        report=report,
        actor=manager,
        reference="EXT-NAV",
        title="External control finding",
        description="Finding reached from its source report.",
        owner=manager,
    )
    project_actor, project = scrum_setup
    RoleAssignment.objects.create(user=project_actor, role=role)
    UserIdentity.objects.filter(user=project_actor).update(preferred_language="")
    project_client = Client()
    project_client.force_login(project_actor)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "projectSession": project_client.session.session_key,
        "lists": [reverse("management:planning-list")],
        "userDirectory": reverse("management:user-list")
        + "?"
        + urlencode(
            {
                "q": "Responsive Directory",
                "page": "2",
                "scope_unit": "all",
                "scope_mode": "subtree",
                "scope_content": "local",
            }
        ),
        "directoryUser": "Responsive Directory Person",
        "createData": create_data,
        "forms": forms,
        "service": [
            reverse("management:service-management"),
            reverse("management:service-management-list", args=["improvements"]),
        ],
        "serviceFilter": str(unit.pk),
        "compliance": [
            {
                "path": reverse("compliance:test-revisions", args=[procedure.pk]),
                "selected": "Prepare",
                # Programs have a second row (programs and baselines | exceptions); the phone menu
                # marks the sub-item under "In this section", as for every branch with sub-items.
                "mobileSelected": "Programs and baselines",
                "parent": reverse("compliance:baseline-detail", args=[baseline.pk]),
            },
            {
                "path": reverse("compliance:finding-disposition", args=[finding.pk]),
                "selected": "Assess",
                "mobileSelected": "Control assessments",
                "parent": reverse("compliance:finding-detail", args=[finding.pk]),
            },
        ],
        "scrum": reverse("management:project-workspace", args=[project.pk, "backlog"]),
        "findingJourneys": [
            {
                "source": reverse("compliance:assessment-detail", args=[assessment.pk]),
                "sourceLabel": assessment.program_control.control.code,
                "detail": reverse("compliance:finding-detail", args=[finding.pk]),
                "title": finding.display_title,
                "selected": "Assess",
                "mobileSelected": "Control assessments",
            },
            {
                "source": reverse("compliance:external-report-detail", args=[report.pk]),
                "sourceLabel": report.reference,
                "detail": reverse("compliance:finding-detail", args=[external_finding.pk]),
                "title": external_finding.display_title,
                "selected": "External audits",
                "mobileSelected": "Audit reports",
            },
        ],
        "projects": reverse("management:project-list"),
    }
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--shm-size=1g",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{tmp_path}:/screenshots",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "/app/tests/acceptance/navigation-context.browser.cjs",
        ],
        input=json.dumps(payload, default=str),
        text=True,
        capture_output=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
