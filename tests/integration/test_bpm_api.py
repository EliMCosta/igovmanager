import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
from governance import models as m
from governance.bpm_models import ProcessBaselineAdoption, ProcessCycle
from governance.release_models import ItemVersion
from governance.services import bpm
from tests.support.bpm import (
    actors as _fixture_actors,
)
from tests.support.bpm import (
    process as _fixture_process,
)
from tests.support.bpm import (
    release_version,
    run_stage,
)
from tests.support.bpms import run_jobs
from tests.support.governance_oversight import join_change_board
from tests.support.planning_helpers import plan_execution
from tests.support.project_processes import begin
from tests.support.project_processes import world as _fixture_world
from work import services as work

actors = _fixture_actors
process = _fixture_process
world = _fixture_world

pytestmark = pytest.mark.django_db


def test_simplified_edit_on_critical_process_skips_analysis_route_and_measurement(
    client, actors, process, unit
):
    owner, reviewer = actors
    join_change_board(unit, reviewer)
    m.ITProcess.objects.filter(pk=process.pk).update(
        lifecycle=m.Lifecycle.PLANNED, criticality=m.Criticality.CRITICAL
    )
    process.refresh_from_db()

    draft = bpm.steps_draft(owner, process)
    cycle = draft.cycle
    assert cycle.light

    client.force_login(owner)
    model_page = client.get(reverse("management:bpm-model", args=[draft.pk]))
    assert model_page.status_code == 200
    assert model_page.context["needs_analysis"] is False
    assert "Record the analysis and baseline evidence" not in model_page.content.decode()

    cycle_page = client.get(reverse("management:bpm-cycle", args=[cycle.pk]))
    assert cycle_page.status_code == 200
    guidance = cycle_page.context["next_action"]
    assert not guidance.get("analysis")
    assert "Submit" in str(guidance["action"]) or "submit" in str(guidance["action"])
    assert not any("implementation route" in str(item) for item in guidance.get("pending", ()))

    # Submit, independently approve, and release through pilot + production stages.
    submitted = bpm.model_decision(owner, draft, "submit", "", draft.version)
    approved = bpm.model_decision(
        reviewer, submitted, "approve", "Steps verified for critical go-live", submitted.version
    )
    version = ItemVersion.objects.get(process_revision=approved)
    stages, _change = release_version(owner, reviewer, process, version)
    for stage in stages:
        run_stage(owner, stage, "Stage verified")

    cycle.refresh_from_db()
    process.refresh_from_db()
    assert ProcessBaselineAdoption.objects.filter(process=process, revision=approved).exists()
    assert process.lifecycle == m.Lifecycle.ACTIVE
    assert cycle.state == ProcessCycle.State.CLOSED


def test_sensitive_variables_are_redacted_in_instance_html_and_project_processes_api(client, world):
    w = world
    instance = begin(
        w,
        variables={"amount": 250, "api_secret": "plain-secret-value", "access_token": "tok-live-999"},
    )

    client.force_login(w.owner)
    html = client.get(reverse("management:process-instance-detail", args=[instance.pk])).content.decode()
    assert "plain-secret-value" not in html
    assert "tok-live-999" not in html
    assert "&lt;protected: omitted&gt;" in html
    assert "250" in html

    client.force_login(w.manager)
    rows = client.get(f"/api/v1/portfolio/projects/{w.project.pk}/processes/").json()
    matched = next(row for row in rows if row["id"] == str(instance.pk))
    assert matched["variables"] == {
        "amount": 250,
        "api_secret": "<protected: omitted>",
        "access_token": "<protected: omitted>",
    }


def test_process_detail_enforces_single_primary_cta_and_responsive_tables(client, actors, process):
    owner, _reviewer = actors
    client.force_login(owner)

    def primary_count():
        html = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
        workspace = html.split('class="process-workspace"', 1)[1].split("</main>", 1)[0]
        # Exclude closed modal dialogs and lifecycle popover forms so we count workspace CTAs.
        visible_workspace = re.sub(r"<dialog\b.*?</dialog>", "", workspace, flags=re.DOTALL)
        visible_workspace = re.sub(
            r'<details class="workflow-action">.*?</details>', "", visible_workspace, flags=re.DOTALL
        )
        return len(re.findall(r"\bui-button-primary\b", visible_workspace)), workspace

    count_initial, _ = primary_count()
    assert count_initial <= 1

    draft = bpm.steps_draft(owner, process)
    count_draft, _ = primary_count()
    assert count_draft == 1

    bpm.publish(owner, draft, version=draft.version)
    from governance.services import bpms_engine as engine

    engine.start(owner, process, business_key="RUN-1")
    run_jobs()
    count_live, workspace = primary_count()
    assert count_live == 1
    assert 'class="ui-table-scroll operational-table"' in workspace
    assert 'data-label="Started"' in workspace

    # Opening a new draft while a live deployment can run keeps Start instance as sole primary CTA.
    bpm.steps_draft(owner, process)
    count_live_with_draft, _ = primary_count()
    assert count_live_with_draft == 1


def test_bpm_improvement_lifecycle_rest_api_end_to_end(client, actors, process, unit, user_factory):
    owner, reviewer = actors
    client.force_login(owner)

    # 1. Start cycle via API with analysis & baseline evidence.
    due = str(timezone.localdate() + timedelta(days=30))
    created = client.post(
        "/api/v1/portfolio/process-cycles/",
        {
            "process": str(process.pk),
            "title": "Automate intake triage",
            "problem": "Manual sorting delays responses",
            "expected_outcome": "Same-day routing",
            "analysis": "Queue logs show 3-day intake delay",
            "baseline_evidence": "Median 4.2 days across 50 cases",
            "due_date": due,
        },
        content_type="application/json",
    )
    assert created.status_code == 201, created.json()
    cycle_id = created.json()["id"]
    assert created.json()["state"] == "ANALYZE"

    # 2. List & submit AS-IS model, enforce SoD on self-approval, then approve as reviewer.
    models = client.get("/api/v1/portfolio/process-models/", {"cycle": cycle_id, "purpose": "AS_IS"}).json()
    assert models["count"] == 1
    as_is_id = models["results"][0]["id"]

    sub = client.post(
        f"/api/v1/portfolio/process-models/{as_is_id}/submit/", {}, content_type="application/json"
    )
    assert sub.status_code == 200 and sub.json()["state"] == "REVIEW"

    self_approve = client.post(
        f"/api/v1/portfolio/process-models/{as_is_id}/approve/",
        {"evidence": "Trying to approve my own model"},
        content_type="application/json",
    )
    assert self_approve.status_code == 400

    client.force_login(reviewer)
    approved_as_is = client.post(
        f"/api/v1/portfolio/process-models/{as_is_id}/approve/",
        {"evidence": "AS-IS confirmed against interview notes"},
        content_type="application/json",
    )
    assert approved_as_is.status_code == 200 and approved_as_is.json()["state"] == "APPROVED"

    # 3. Assign a referral to a destination manager who has no process catalog access, decline, and waive.
    dest_role = AccessRole.objects.create(code="TASK_CREATOR_ONLY", name="Task creator")
    dest_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.TASKS_MANAGE))
    )
    dest_manager = user_factory(role=None)
    RoleAssignment.objects.create(user=dest_manager, role=dest_role, unit=unit)

    client.force_login(owner)
    referred = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/refer/",
        {
            "kind": "task",
            "reason": "Draft standard operating checklist",
            "assignee": dest_manager.pk,
            "key": "task:checklist",
        },
        content_type="application/json",
    )
    assert referred.status_code == 201, referred.json()
    referral_id = referred.json()["id"]

    client.force_login(dest_manager)
    mine = client.get("/api/v1/portfolio/process-referrals/", {"mine": "true"}).json()
    assert [row["id"] for row in mine["results"]] == [referral_id]
    declined = client.post(
        f"/api/v1/portfolio/process-referrals/{referral_id}/decline/",
        {"reason": "Checklist is owned by the operations team"},
        content_type="application/json",
    )
    assert declined.status_code == 200 and declined.json()["assignee"] is None

    client.force_login(owner)
    waived = client.post(
        f"/api/v1/portfolio/process-referrals/{referral_id}/waive/",
        {"reason": "Covered by main implementation task"},
        content_type="application/json",
    )
    assert waived.status_code == 200

    # Create required implementation task referral.
    task_ref = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/refer/",
        {"kind": "task", "reason": "Publish updated triage rules", "create": True},
        content_type="application/json",
    )
    assert task_ref.status_code == 201
    task_id = task_ref.json()["target_id"]
    assert task_id

    # A viewer who cannot read tasks sees the referral target masked as "Restricted record".
    process_reader_role = AccessRole.objects.create(code="PROC_READ_ONLY", name="Process reader")
    process_reader_role.capabilities.add(Capability.objects.get(code="portfolio.processes.read"))
    proc_reader = user_factory(role=None)
    RoleAssignment.objects.create(user=proc_reader, role=process_reader_role, unit=unit)
    client.force_login(proc_reader)
    masked = client.get(f"/api/v1/portfolio/process-referrals/{task_ref.json()['id']}/").json()
    assert masked["target_id"] is None and masked["target_name"] == "Restricted record"

    # 4. Submit & approve TO-BE model, complete task, adopt, and independently verify effectiveness.
    client.force_login(owner)
    to_be = client.get("/api/v1/portfolio/process-models/", {"cycle": cycle_id, "purpose": "TO_BE"}).json()[
        "results"
    ][0]
    sub_to_be = client.post(
        f"/api/v1/portfolio/process-models/{to_be['id']}/submit/", {}, content_type="application/json"
    )
    assert sub_to_be.status_code == 200

    client.force_login(reviewer)
    app_to_be = client.post(
        f"/api/v1/portfolio/process-models/{to_be['id']}/approve/",
        {"evidence": "TO-BE design approved"},
        content_type="application/json",
    )
    assert app_to_be.status_code == 200 and app_to_be.json()["state"] == "APPROVED"

    # Defer and resume via API before completing delivery & adopting.
    client.force_login(owner)
    deferred = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/defer/",
        {"evidence": "Waiting on team window"},
        content_type="application/json",
    )
    assert deferred.status_code == 200 and deferred.json()["state"] == "DEFERRED"
    resumed = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/resume/",
        {"evidence": "Window opened"},
        content_type="application/json",
    )
    assert resumed.status_code == 200 and resumed.json()["state"] == "IMPLEMENT"

    from work.models import Task

    impl_task = Task.objects.get(pk=task_id)
    plan_execution(task=impl_task)
    impl_task = work.transition_task(actor=owner, task=impl_task, target_status="IN_PROGRESS")
    work.transition_task(actor=owner, task=impl_task, target_status="DONE")

    adopted = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/adopt/",
        {"evidence": "Operational adoption accepted by process owner"},
        content_type="application/json",
    )
    assert adopted.status_code == 200 and adopted.json()["state"] == "MEASURE"

    # Owner cannot self-verify effectiveness.
    self_verify = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/verify/",
        {"outcome": "EFFECTIVE", "evidence": "Self-check"},
        content_type="application/json",
    )
    assert self_verify.status_code == 400

    client.force_login(reviewer)
    verified = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle_id}/verify/",
        {"outcome": "EFFECTIVE", "evidence": "Post-adoption triage logs confirm same-day routing"},
        content_type="application/json",
    )
    assert verified.status_code == 200
    assert verified.json()["state"] == "CLOSED"
    assert verified.json()["outcome"] == "EFFECTIVE"

    # Outsider in another unit cannot see the cycle; user without process capability gets 403.
    other_unit = m.OrganizationUnit.objects.create(code="OUT", name="Outside")
    client.force_login(user_factory(role=Role.VIEWER, unit=other_unit))
    assert client.get(f"/api/v1/portfolio/process-cycles/{cycle_id}/").status_code == 404
    client.force_login(user_factory(role=None))
    assert client.get(f"/api/v1/portfolio/process-cycles/{cycle_id}/").status_code == 403


def test_bpm_api_strict_payloads_previous_cycle_and_referral_validation(
    client, actors, process, unit, user_factory
):
    owner, _reviewer = actors
    client.force_login(owner)

    # Non-mapping JSON root (e.g. list) returns 400 instead of 500 in StrictSerializer.
    bad_root = client.post("/api/v1/portfolio/process-cycles/", [], content_type="application/json")
    assert bad_root.status_code == 400

    # Cross-process previous_cycle is rejected with 400.
    other_process = m.ITProcess.objects.create(
        code="PROC-OTHER",
        name="Other Process",
        description="Desc",
        purpose="Purpose",
        inputs="In",
        outputs="Out",
        category=process.category,
        unit=unit,
        owner=owner,
        next_review=process.next_review,
    )
    due = str(timezone.localdate() + timedelta(days=30))
    other_cycle = bpm.start(
        owner,
        other_process,
        title="Initial cycle",
        problem="Initial",
        expected_outcome="Better throughput",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    cancelled = client.post(
        f"/api/v1/portfolio/process-cycles/{other_cycle.pk}/cancel/",
        {"evidence": "Closed early"},
        content_type="application/json",
    )
    assert cancelled.status_code == 200
    cross_prev = client.post(
        "/api/v1/portfolio/process-cycles/",
        {
            "process": str(process.pk),
            "previous_cycle": str(other_cycle.pk),
            "title": "Cross follow-up",
            "problem": "Cross follow-up",
            "expected_outcome": "Outcome",
            "due_date": due,
        },
        content_type="application/json",
    )
    assert cross_prev.status_code == 400

    # Valid follow-up via previous_cycle succeeds, and referral values are validated cleanly (400 on missing title).
    followup = client.post(
        "/api/v1/portfolio/process-cycles/",
        {
            "process": str(other_process.pk),
            "previous_cycle": str(other_cycle.pk),
            "title": "Follow-up cycle",
            "problem": "Follow-up improvement",
            "expected_outcome": "Outcome",
            "due_date": due,
        },
        content_type="application/json",
    )
    assert followup.status_code == 201, followup.content
    assert followup.json()["previous_cycle"] == str(other_cycle.pk)

    bad_refer = client.post(
        f"/api/v1/portfolio/process-cycles/{followup.json()['id']}/refer/",
        {"kind": "task", "summary": "Missing required title", "values": {}},
        content_type="application/json",
    )
    assert bad_refer.status_code == 400


def test_bpm_api_change_referral_create_and_fulfil(client, actors, process, unit, user_factory):
    owner, reviewer = actors
    change_type = m.ReferenceValue.objects.get(kind="CHANGE_TYPE", code="NORMAL")
    cycle = bpm.start(
        owner,
        process,
        title="Roll out workflow change",
        problem="Manual step",
        expected_outcome="Automated",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    cycle.refresh_from_db()
    cycle = bpm.update_analysis(
        owner,
        cycle,
        version=cycle.version,
        values={"analysis": "Current step is manual", "baseline_evidence": "3-day queue"},
    )
    as_is = cycle.revisions.get(purpose="AS_IS")
    as_is = bpm.model_decision(owner, as_is, "submit", "", as_is.version)
    bpm.model_decision(reviewer, as_is, "approve", "Approved", as_is.version)

    client.force_login(owner)
    now = timezone.now()
    change_values = {
        "change_type": str(change_type.pk),
        "planned_start": (now + timedelta(days=2)).isoformat(),
        "planned_end": (now + timedelta(days=3)).isoformat(),
        "likelihood": 2,
    }
    # Creating a change referral must reject "title" cleanly with 400 (matching bpm.create_destination).
    with_title = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle.pk}/refer/",
        {
            "kind": "change",
            "reason": "Change with title",
            "create": True,
            "values": {**change_values, "title": "X"},
        },
        content_type="application/json",
    )
    assert with_title.status_code == 400

    # Creating a change referral via API succeeds with 201 and creates a ChangeAssessment.
    created = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle.pk}/refer/",
        {"kind": "change", "reason": "Assess deployment impact", "create": True, "values": change_values},
        content_type="application/json",
    )
    assert created.status_code == 201, created.content
    assert created.json()["target_id"]

    # Fulfilling a pending change referral assigned to a change manager succeeds with 200.
    change_role = AccessRole.objects.create(code="CHG_MGR", name="Change manager")
    change_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.CHANGES_MANAGE))
    )
    change_mgr = user_factory(role=None)
    RoleAssignment.objects.create(user=change_mgr, role=change_role, unit=unit)

    pending = client.post(
        f"/api/v1/portfolio/process-cycles/{cycle.pk}/refer/",
        {
            "kind": "change",
            "reason": "Secondary change assessment",
            "key": "change:secondary",
            "assignee": change_mgr.pk,
        },
        content_type="application/json",
    )
    assert pending.status_code == 201, pending.content
    referral_id = pending.json()["id"]

    client.force_login(change_mgr)
    fulfilled = client.post(
        f"/api/v1/portfolio/process-referrals/{referral_id}/fulfil/",
        {"values": change_values},
        content_type="application/json",
    )
    assert fulfilled.status_code == 200, fulfilled.content
    assert fulfilled.json()["target_id"]
