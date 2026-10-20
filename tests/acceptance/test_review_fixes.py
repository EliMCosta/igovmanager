"""Browser regressions for record-flow visibility, renewal replay and quoted custom text."""

import json
import subprocess
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import OrganizationUnit, Role
from governance.bpms_models import ProcessInstance
from governance.models import Contract
from governance.services import bpms_plan
from tests.support.bpms import run_jobs
from tests.support.builtin import builtin
from tests.support.contracts import contract as contract
from tests.support.contracts import supplier as supplier
from tests.support.paths import ARTIFACTS
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work import flows
from work.project_services import save_resource
from work.services import transition_task


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_review_fixes_in_the_browser(unit, contract, user_factory, project_setup, live_server):  # noqa: F811
    head = user_factory(role=None)
    builtin(unit, head)
    child = OrganizationUnit.objects.create(code="TIC-APP", name="Applications", parent=unit)
    starter = user_factory(role=Role.CONTRACT_MANAGER, unit=child)
    colleague = user_factory(role=Role.CONTRACT_MANAGER, unit=child)
    Contract.objects.filter(pk=contract.pk).update(
        unit=child, current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    instance = flows.start_run(
        actor=starter,
        flow_type_code="contract-renewal",
        subject=contract,
        target_date=contract.current_end_date - timedelta(days=5),
    )
    run_jobs()
    actor, project = project_setup
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "asset_code", "label": "Asset code", "field_type": "TEXT"},
    )
    wanted = task_for(actor, project, "Inventory 00123", custom_values={"asset_code": "00123"})
    task_for(actor, project, "Inventory 00456", custom_values={"asset_code": "00456"})
    artifacts = ARTIFACTS / "codebase-fixes-2026-10-20" / "browser"
    artifacts.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "artifacts": str(artifacts),
        "record": reverse("management:contract-detail", args=[contract.pk]),
        "listing": reverse("management:flow-run-list"),
        "start": reverse("management:flow-run-start", args=["contract-renewal", contract.pk]),
        "target": contract.current_end_date.isoformat(),
        "tasks": reverse("management:task-list"),
        "wanted": reverse("management:task-detail", args=[wanted.pk]),
    }

    def browse(person, step):
        browser_client = Client()
        browser_client.force_login(person)
        result = subprocess.run(
            ["node", "tests/acceptance/review-fixes.browser.cjs"],
            input=json.dumps({**payload, "session": browser_client.session.session_key, "step": step}),
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    browse(colleague, "overview")
    for title in (
        "Assess contract performance",
        "Confirm the supplier's interest",
        "Check prices",
        "Legal review",
        "Sign the addendum",
    ):
        task = next(
            t for ident, t in bpms_plan.tasks(instance).items() if instance.element_name(ident) == title
        )
        transition_task(actor=starter, task=task, target_status="DONE")
        run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    browse(starter, "renewal")
    assert not flows.running_run("contract-renewal", contract.pk)
    assert (
        ProcessInstance.objects.filter(context="contract-renewal", subject_id=str(contract.pk)).count() == 1
    )
    browse(actor, "query")
