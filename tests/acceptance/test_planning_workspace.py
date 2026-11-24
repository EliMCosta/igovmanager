from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import Role, RoleAssignment
from tests.support.paths import ARTIFACTS
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning_workspace import _grant_planning_portfolio as _grant_planning_portfolio
from tests.support.planning_workspace import _grant_work_management as _grant_work_management
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from work.models import PlanningActionProjectLink

planning_case = _fixture_planning_case


def _record_ledger_execution(cycle, unit, today):
    """Commit and recognize 25,000 of the approved 50,000 tactical budget item, as finance would."""
    from decimal import Decimal

    from governance.models import BudgetAppropriation, FinancialEntry, PlanningBudgetItem, Supplier

    item = PlanningBudgetItem.objects.get(
        plan_revision__plan__cycle=cycle,
        plan_revision__state="APPROVED",
        category="Sustainment",
    )
    appropriation = BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit_id=unit,
        code="IT-SUSTAINMENT",
        name="IT sustainment",
        initial_amount=Decimal("100000"),
    )
    supplier = Supplier.objects.create(legal_name="Redundancy support supplier")
    for entry_type, reference in (("COMMITMENT", "NE-BROWSER"), ("SETTLEMENT", "NL-BROWSER")):
        FinancialEntry.objects.create(
            supplier=supplier,
            appropriation=appropriation,
            budget_item=item,
            description="Redundancy support services",
            entry_type=entry_type,
            amount=Decimal("25000"),
            reference=reference,
            occurred_on=today,
            fiscal_year=item.fiscal_year,
        )


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
@pytest.mark.parametrize("mode", ["CONSOLIDATED", "SEPARATE"])
def test_browser_planning_complete_journey(mode, planning_case, live_server, client, tmp_path):
    import json
    import os
    import subprocess
    from pathlib import Path

    from governance.models import ICTPlanRevision, PlanningCycle
    from governance.services.planning import generate_plan_artifacts

    manager, approver, source_cycle, foundation, _, source_revision, source_action = planning_case
    RoleAssignment.objects.get_or_create(user=manager, role_id=Role.EDITOR, unit=None)
    RoleAssignment.objects.get_or_create(user=approver, role_id=Role.PUBLISHER, unit=None)
    client.force_login(manager)
    manager_session = client.session.session_key
    from django.test import Client

    approver_client = Client()
    approver_client.force_login(approver)
    approver_session = approver_client.session.session_key
    from governance.models import PlanningGuidingDocument

    document_source = PlanningGuidingDocument.objects.get(foundation=foundation)
    today = timezone.localdate()
    import base64

    from tests.support.planning import _blank_pdf

    payload = {
        "decisionPdf": base64.b64encode(_blank_pdf().read()).decode(),
        "base": live_server.url,
        "managerSession": manager_session,
        "approverSession": approver_session,
        "manager": str(manager.pk),
        "approver": str(approver.pk),
        "body": str(source_cycle.final_body_id),
        "template": str(source_cycle.template_id),
        "source": str(document_source.document_revision_id),
        "oei": str(document_source.document_revision.institutional_objective_versions.first().pk),
        "indicator": str(source_revision.planningindicatorcommitments.first().indicator_id),
        "unit": str(foundation.need_campaign.needs.first().unit_id),
        "today": today.isoformat(),
        "collectionEnd": (today + timedelta(days=30)).isoformat(),
        "review": (today + timedelta(days=300)).isoformat(),
        "end": (today + timedelta(days=1095)).isoformat(),
        "code": "BROWSER-" + mode,
        "mode": mode,
        "createCycleUrl": reverse("management:planning-cycle-create"),
        "mobileEditUrl": reverse(
            "management:planning-content-edit", args=["action", source_revision.pk, source_action.pk]
        ),
    }
    root = REPO_ROOT
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", ARTIFACTS / "acceptance")) / (
        "planning-workspace-" + mode.lower()
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    command = [
        "podman",
        "run",
        "--rm",
        "-i",
        "--security-opt",
        "label=disable",
        "--network",
        "host",
        "-v",
        f"{root}:/app:ro",
        "-v",
        f"{artifacts}:/artifacts",
        "-w",
        "/app",
        "-e",
        "NODE_PATH=/work/node_modules",
        os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
        "node",
        "tests/acceptance/planning-workspace.browser.cjs",
    ]

    def run_stage(timeout):
        cidfile = tmp_path / f"{payload.get('stage', 'plan')}.cid"
        args = [*command[:2], "--cidfile", str(cidfile), *command[2:]]
        try:
            result = subprocess.run(
                args, input=json.dumps(payload), text=True, capture_output=True, timeout=timeout
            )
        except subprocess.TimeoutExpired:
            # Stopping the Podman client can leave a browser using the live SQLite database.
            if cidfile.exists():
                subprocess.run(["podman", "rm", "--force", "--ignore", "--cidfile", str(cidfile)], check=True)
            raise
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    # This phase creates and independently approves both plans in a separate-plan cycle.
    plan_output = run_stage(600)
    cycle = PlanningCycle.objects.get(code=payload["code"])
    _record_ledger_execution(cycle, payload["unit"], today)
    # A period closes only after it ends: end the first quarter today instead of waiting for it.
    ICTPlanRevision.objects.get(
        plan__cycle=cycle, plan__kind="TACTICAL" if mode == "SEPARATE" else "CONSOLIDATED"
    ).monitoring_periods.filter(period_start=today).update(period_end=today)
    payload.update(stage="monitoring", **json.loads(plan_output.strip().splitlines()[-1]))
    run_stage(300)
    approved = ICTPlanRevision.objects.get(
        plan__cycle=cycle, plan__kind="TACTICAL" if mode == "SEPARATE" else "CONSOLIDATED"
    )
    assert approved.state == "APPROVED"
    assert approved.monitoring_periods.filter(state="APPROVED").exists()
    generate_plan_artifacts(approved)
    internal = approved.artifacts.get(kind="GENERATED_INTERNAL")
    (artifacts / f"{mode}-plan.pdf").write_bytes(internal.file.read())
    payload.update(
        stage="publication",
        publicationPlan=str(approved.plan_id),
        historyUrl=reverse("management:planning-cycle-detail", args=[cycle.pk])
        + f"?tab=versions&revision={approved.pk}",
    )
    run_stage(90)


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_browser_tactical_portfolio_and_project(planning_case, live_server, client, tmp_path):
    import json
    import os
    import subprocess

    from django.utils.translation import gettext, override

    from work.models import ManagementPortfolio, Project

    manager, _, cycle, _, _, revision, action = planning_case
    _grant_planning_portfolio(manager)
    client.force_login(manager)
    root = REPO_ROOT
    artifacts = ARTIFACTS / "acceptance" / "planning-portfolio"
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "manager": manager.pk,
        "title": revision.plan.title,
        "start": str(revision.start_date),
        "end": str(revision.end_date),
        "planURL": reverse("management:planning-cycle-detail", args=[cycle.pk])
        + f"?tab=plan&revision={revision.pk}",
        "projectURL": reverse("management:planning-action-project-create", args=[action.pk]),
    }
    with override("en"):
        payload["labels"] = {
            key: gettext(message)
            for key, message in {
                "associate": "Associate IT tactical plan portfolio",
                "createPortfolio": "Create IT tactical plan portfolio",
                "associatedPlan": "Associated tactical IT plan",
            }.items()
        }
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-i",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{root}:/app:ro",
            "-v",
            f"{artifacts}:/artifacts",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/planning-portfolio.browser.cjs",
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    portfolio = ManagementPortfolio.objects.get(planning_plan=revision.plan)
    assert portfolio.title == revision.plan.title
    assert PlanningActionProjectLink.objects.filter(
        action=action, project=Project.objects.get(code="UI-TACT-PROJECT")
    ).exists()
