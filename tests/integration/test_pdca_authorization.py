from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import BaselineRevision, ComplianceProgram
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from governance import models as m
from governance.services import pdca
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.pdca import approve as approve
from tests.support.pdca import commitment_case as commitment_case
from tests.support.planning import _blank_pdf as _blank_pdf
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case

pytestmark = pytest.mark.django_db


def test_baseline_requires_approved_plan_and_internal_campaign_is_covered(planning_case, catalog_factory):
    manager, approver, revision, action, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    with pytest.raises(ValidationError, match="still a draft"):
        activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.state == "DRAFT"
    approve(revision, manager, approver)
    frozen = revision.snapshot["restricted"]["management"]["commitments"][0]["baseline"]
    assert frozen["controls"][0]["code"] == item.control.code
    assert not revision.snapshot["public"]["management"]["commitments"]
    activate_baseline(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Planned internal assessment",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=20),
        actor=manager,
    )
    assert campaign.assessments.count() == 1
    assert pdca.require_baseline(baseline).action_id == action.pk


def test_catalog_copy_is_atomic_idempotent_and_keeps_local_configuration(planning_case, catalog_factory):
    manager, _, revision, _, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    item.local_title = "Institutional control"
    item.save()
    control = item.control
    source_hash = control.content_hash
    result = pdca.copy_catalog_controls(
        actor=manager,
        revision=revision,
        baseline=baseline,
        control_ids=[control.pk, control.pk],
        rationale="Cycle priority",
    )
    assert result == {"selected": 1, "created": 0}
    item.refresh_from_db()
    assert item.local_title == "Institutional control"
    assert item.owner == manager
    control.refresh_from_db()
    assert control.content_hash == source_hash
    _, other_control, _ = catalog_factory()
    with pytest.raises(ValidationError, match="same SCF version"):
        pdca.copy_catalog_controls(
            actor=manager,
            revision=revision,
            baseline=baseline,
            control_ids=[control.pk, other_control.pk],
            rationale="Invalid batch",
        )
    assert baseline.controls.count() == 1
    second = type(control).objects.create(
        release=control.release,
        domain=control.domain,
        code="GOV-02",
        title="Responsibilities",
        description="Define responsibilities",
        weight=control.weight,
        cadence=control.cadence,
        content_hash="a" * 64,
    )
    result = pdca.copy_catalog_controls(
        actor=manager,
        revision=revision,
        baseline=baseline,
        control_ids=[control.pk, second.pk],
        rationale="Multiple cycle selection",
    )
    assert result == {"selected": 2, "created": 1}
    assert baseline.controls.count() == 2
    assert baseline.controls.get(control=second).classification == "DSR"
    item.refresh_from_db()
    assert item.local_title == "Institutional control"


def test_changed_baseline_cannot_use_old_approval(planning_case, catalog_factory):
    manager, approver, revision, _, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    item.target_maturity = 5
    item.save()
    with pytest.raises(ValidationError, match="configuration corresponding"):
        activate_baseline(baseline, manager)
    revision.refresh_from_db()
    assert (
        revision.snapshot["restricted"]["management"]["commitments"][0]["baseline"]["controls"][0][
            "target_maturity"
        ]
        == 3
    )


def test_authorization_reason_explains_each_cause_and_links_to_the_fix(planning_case):
    from governance.services.planning_workspace import cycle_url

    manager, approver, cycle, _, _, revision, action = planning_case

    # Cause 1: the action's own date window.
    outside = action.planned_end + timedelta(days=1)
    window_issue = pdca.authorization_reason(action, on_date=outside)
    assert action.code in window_issue
    assert window_issue.url == reverse(
        "management:planning-content-edit", args=["action", revision.pk, action.pk]
    )

    # Not started yet is not out of the window (R6-PLAN-06).
    from core.localization import localized_date

    before = pdca.authorization_reason(action, on_date=action.planned_start - timedelta(days=1))
    assert before == f"Action {action.code} starts on {localized_date(action.planned_start)}."

    # Cause 2: the revision is still a draft: submit it for deliberation (or request an urgent start).
    draft_issue = pdca.authorization_reason(action)
    assert draft_issue == (
        f"Revision {revision.revision} of {revision.plan.code} is still a draft: "
        "submit it for deliberation, or request an urgent start."
    )
    assert draft_issue.url == cycle_url(cycle, "plan", revision=revision, section="approvals")

    # Authorized once the plan revision is approved and current: no reason left to explain.
    approve(revision, manager, approver)
    action.refresh_from_db()
    assert pdca.authorization_reason(action) is None


def test_authorization_reason_names_the_deliberation_a_submitted_revision_awaits(planning_case, client):
    from core.forms import person_label
    from governance.services.planning import decide_plan_revision, submit_plan_revision
    from tests.support.pdca import _decision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    pdca_url = reverse("management:planning-pdca", args=[revision.pk])
    for step, stage in enumerate(("Committee appraisal", "Final draft"), start=1):
        # Nothing to request while the revision is in deliberation: it says whom it waits for.
        issue = pdca.authorization_reason(m.PlanningAction.objects.get(pk=action.pk))
        assert issue == f"Revision {revision.revision} awaits {stage} by {person_label(approver)}."
        assert issue.url == pdca_url
        # The deliberation form names the stage being recorded.
        client.force_login(approver)
        title = client.get(reverse("management:planning-plan-decide", args=[revision.pk])).context["title"]
        assert str(title) == f"Deliberation of {revision.plan.code} — {stage} ({step} of 2)"
        revision.refresh_from_db()
        decide_plan_revision(revision, approver, **_decision(f"PDCA-{step}"))


def test_authorization_reason_of_a_deliberation_without_a_recorder_names_the_decision_body(planning_case):
    *_, revision, action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPRAISAL", decision_recorder=None)
    issue = pdca.authorization_reason(m.PlanningAction.objects.get(pk=action.pk))
    assert issue == f"Revision {revision.revision} awaits Committee appraisal by the decision body."


def test_authorization_reason_flags_a_plan_revision_that_is_not_approved_and_current(planning_case):
    from governance.services.planning_workspace import cycle_url

    manager, _, cycle, _, _, revision, action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    action = m.PlanningAction.objects.get(pk=action.pk)
    revision.refresh_from_db()
    stale_issue = pdca.authorization_reason(action)
    assert "regulariz" in stale_issue.lower()
    assert stale_issue.url == cycle_url(cycle, "plan", revision=revision, section="approvals")


def test_require_actions_lists_the_specific_reason_per_action(planning_case):
    manager, _, _, _, _, revision, action = planning_case
    with pytest.raises(ValidationError) as excinfo:
        pdca.require_actions(m.PlanningAction.objects.filter(pk=action.pk))
    # A draft revision is the reason: it names the revision to submit.
    assert any(
        f"Revision {revision.revision} of {revision.plan.code} is still a draft" in message
        for message in excinfo.value.messages
    )


def test_require_actions_flags_a_missing_link_when_no_action_exists(planning_case):
    with pytest.raises(ValidationError, match="planned action"):
        pdca.require_actions(m.PlanningAction.objects.none())


def test_action_coverage_reports_the_specific_reason(planning_case):
    _, _, _, _, _, revision, action = planning_case
    coverage = pdca.action_coverage(action)
    assert coverage["authorized"] is False
    assert revision.plan.code in coverage["reason"]


def test_a_scope_edited_in_the_next_draft_does_not_block_work_on_the_approved_action(planning_case, unit):
    from governance.services.planning import create_plan_revision, submit_plan_revision
    from tests.support.planning import _approve_plan, _decision
    from work.execution import link_execution, require_task_start
    from work.services import create_task

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-SCOPE"))
    task = create_task(actor=manager, title="Running activity", assignee=manager, unit=unit)
    link_execution(actor=manager, action=action, target=task, kind="tasks")
    draft = create_plan_revision(revision.plan, manager)
    draft_action = m.PlanningAction.objects.get(plan_revision=draft, predecessor_action=action)
    assert draft_action.task_links.filter(task=task).exists()
    draft_action.execution_scope = "A scope still under discussion"
    draft_action.save()
    require_task_start(task)
    assert task.planning_started_at


@pytest.mark.locale("en")
def test_an_edited_approved_continuity_plan_stays_covered_with_a_notice(client, unit, user_factory):
    from core.models import Role
    from tests.support.governance_oversight import reference
    from tests.support.planning_helpers import plan_execution

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = m.Service.objects.create(
        name="Portal", service_type=m.ServiceType.BUSINESS, description="Service", unit=unit
    )
    plan = m.ContinuityPlan.objects.create(
        code="PC-EDIT",
        title="Portal recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(m.ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability.",
        recovery_procedure="Restore.",
        communication_plan="Notify.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    plan_execution(continuity=plan)
    commitment = pdca.require_continuity(plan)
    assert not pdca.continuity_changed(plan)

    # Revised and re-approved in its own workflow after the IT plan froze it.
    m.ContinuityPlan.objects.filter(pk=plan.pk).update(communication_plan="Notify the press office too.")
    plan.refresh_from_db()
    assert pdca.require_continuity(plan) == commitment
    assert pdca.continuity_changed(plan)
    coverage = pdca.action_coverage(commitment.action)
    assert coverage["authorized"] and "next revision" in coverage["notice"]
    client.force_login(owner)
    html = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    assert "Changed since the IT plan approval" in html and 'id="planning-gate"' not in html


def test_urgent_authorization_is_segregated_bounded_and_definition_specific(planning_case, catalog_factory):
    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Demonstrated urgency",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(ValidationError, match="differ"):
        pdca.decide_authorization(
            actor=manager,
            authorization=auth,
            approve=True,
            reference="URG-1",
            evidence_url="https://minutes.example.invalid/urgency",
        )
    pdca.decide_authorization(
        actor=approver,
        authorization=auth,
        approve=True,
        reference="URG-1",
        evidence_url="https://minutes.example.invalid/urgency",
    )
    activate_baseline(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Urgent",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=2),
        actor=manager,
    )
    assert campaign.assessments.exists()
    with pytest.raises(ValidationError, match="still a draft"):
        prepare_procedures(baseline.program)
        start_campaign(
            program=baseline.program,
            name="After deadline",
            starts_on=timezone.localdate() + timedelta(days=6),
            due_date=timezone.localdate() + timedelta(days=8),
            actor=manager,
        )
    action.description = "Expanded scope"
    action.save()
    assert not pdca.action_authorized(action)


def test_urgent_authorization_decision_accepts_pdf_only_evidence(planning_case, catalog_factory, client):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Demonstrated urgency",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    decided_on = timezone.localdate()
    client.force_login(approver)
    response = client.post(
        reverse("management:planning-authorization-decide", args=[revision.pk, auth.pk]),
        {
            "outcome": "yes",
            "reference": "URG-PDF",
            "decided_on": decided_on.isoformat(),
            "opinion": "Approved at an extraordinary meeting.",
            "evidence": _blank_pdf("urgency-minutes.pdf"),
        },
    )
    assert response.status_code == 302, (
        response.context["form"].errors if response.status_code == 200 else None
    )
    auth.refresh_from_db()
    assert auth.decision == "APPROVED"
    assert auth.decided_on == decided_on
    assert auth.opinion == "Approved at an extraordinary meeting."
    assert auth.evidence
    assert auth.evidence_name == "urgency-minutes.pdf"
    assert auth.evidence_sha256
    assert not auth.evidence_url


def test_urgent_authorization_evidence_download_is_protected(
    planning_case, catalog_factory, client, user_factory
):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Demonstrated urgency",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=auth,
        approve=True,
        reference="URG-DOWNLOAD",
        decided_on=timezone.localdate(),
        opinion="Approved.",
        evidence=_blank_pdf("download-minutes.pdf"),
    )
    url = reverse("management:planning-authorization-evidence", args=[revision.pk, auth.pk])

    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(url).status_code in {403, 404}

    client.force_login(manager)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Disposition"].endswith('download-minutes.pdf"')
    assert b"".join(response.streaming_content).startswith(b"%PDF")


def test_annex_is_part_of_plan_and_frozen_with_approval(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    annex = m.PlanningAnnex.objects.create(
        plan_revision=revision, title="Controls plan", purpose="Govern controls"
    )
    action.annex = annex
    with pytest.raises(ValidationError, match="visibility"):
        action.save()
    action.visibility = "INTERNAL"
    action.save()
    approve(revision, manager, approver)
    assert revision.snapshot["restricted"]["management"]["annexes"][0]["title"] == annex.title
    annex.title = "Improper change"
    with pytest.raises(ValidationError, match="cannot be changed"):
        annex.save()


def test_external_audit_does_not_require_planning(user_factory):
    from compliance.services.diligences import create_external_audit_engagement
    from core.models import Role

    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXTERNO", name="External response")
    from compliance.services.diligences import (
        create_external_audit_diligence,
        review_diligence_response,
        submit_diligence_response,
    )

    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=manager,
        reference="AUD-1",
        title="External inspection",
        audit_firm="Oversight body",
        scope="TI",
        starts_on=today,
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=manager,
        reference="DIL-1",
        title="Information",
        request_text="Provide documents",
        received_on=today,
        response_due_date=today + timedelta(days=10),
        owner=manager,
    )
    response = submit_diligence_response(diligence, manager, response_text="Documentation provided")
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    response = review_diligence_response(response, reviewer, approve=True)
    assert response.status == "APPROVED"
    assert not BaselineRevision.objects.filter(program=program).exists()


def test_expired_urgency_blocks_new_tasks_but_allows_existing_work(planning_case, monkeypatch):
    from core.models import AccessRole, Capability
    from work.models import ProjectStatus, TaskStatus
    from work.planning import create_linked_project
    from work.services import create_task, transition_project, transition_task

    manager, approver, _, _, _, _, action = planning_case
    AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST").capabilities.add(
        Capability.objects.get(code="portfolio.products.read")
    )
    today = timezone.localdate()
    action.products.add(
        m.Product.objects.create(
            name="Urgent delivery product",
            unit=action.execution_unit,
            owner=manager,
            description="Existing product",
            purpose="Urgent delivery",
            expected_results="Continuity",
        )
    )
    project = create_linked_project(
        actor=manager,
        action=action,
        code="URG-PROJECT",
        title="Urgent initiative",
        description="Urgent delivery",
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=20),
        products=list(action.products.all()),
    )
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Defined delivery",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-2",
        evidence_url="https://minutes.example.invalid/urgency-2",
    )
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    running = create_task(actor=manager, project=project, title="In progress", assignee=manager)
    pending = create_task(actor=manager, project=project, title="Not started", assignee=manager)
    transition_task(actor=manager, task=running, action="start")
    transition_task(actor=manager, task=running, action="block", justification="Dependency")
    transition_task(actor=manager, task=pending, action="block", justification="Awaiting start")
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    assert pdca.schedule_authorization_alerts() == 1
    transition_project(
        actor=manager, project=project, target_status=ProjectStatus.PAUSED, justification="Dependency"
    )
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    for operation in ("start", "done"):
        with pytest.raises(ValidationError, match="still a draft"):
            transition_task(actor=manager, task=pending, action=operation)
    transition_task(actor=manager, task=running, action="start")
    transition_task(actor=manager, task=running, action="done")
    running.refresh_from_db()
    assert running.status == TaskStatus.DONE


def test_authorization_expiry_alert_notifies_each_recipient_individually(planning_case, monkeypatch):
    from core.models import Notification

    manager, approver, _, _, _, _, action = planning_case
    today = timezone.localdate()
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-3",
        evidence_url="https://minutes.example.invalid/urgency-3",
    )
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    assert pdca.schedule_authorization_alerts() == 1
    # Cycle owner, action owner and requester all resolve to manager; recorder and chair to approver.
    # Both distinct recipients must land their own row, not share one dedup key.
    for recipient in (manager, approver):
        assert (
            Notification.objects.filter(
                recipient=recipient, dedup_key__startswith=f"planning-urgency-expired:{authorization.pk}:"
            ).count()
            == 1
        )


def test_regularization_alerts_stop_once_the_regularizing_revision_is_superseded(planning_case, monkeypatch):
    from tests.support.planning_workspace import revise

    manager, approver, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-4",
        evidence_url="https://minutes.example.invalid/urgency-4",
    )
    approve(revision, manager, approver)
    revise(revision, manager)
    revision.refresh_from_db()
    assert revision.state == "SUPERSEDED"
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    assert pdca.schedule_authorization_alerts() == 0


def test_urgent_authorization_api_ignores_decision_fields_on_create(planning_case, client):
    manager, *_rest, action = planning_case
    client.force_login(manager)
    response = client.post(
        "/api/v1/management/planning/authorizations/",
        {
            "action": str(action.pk),
            "justification": "Immediate need",
            "scope": "Execute the defined commitment",
            "regularize_by": str(timezone.localdate() + timedelta(days=5)),
            "opinion": "Self-approved",
            "decided_on": str(timezone.localdate()),
            "evidence_name": "minutes.pdf",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    authorization = m.PlanningExecutionAuthorization.objects.get(pk=response.json()["id"])
    assert (authorization.opinion, authorization.decided_on, authorization.evidence_name) == ("", None, "")


def test_authorization_request_notifies_and_tasks_the_recorder_decision_closes_it_lapse_expires_it(
    planning_case, monkeypatch
):
    from core.models import Notification
    from work.models import Task, TaskStatus

    manager, approver, _, _, _, _, action = planning_case
    today = timezone.localdate()
    due = today + timedelta(days=5)

    item = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=due,
    )
    # cycle.final_body has a single eligible recorder (the chair, approver) in this fixture.
    assert Notification.objects.filter(
        recipient=approver, dedup_key=f"planning-urgency-request:{item.pk}:{approver.pk}"
    ).exists()
    task = Task.objects.get(source_key=f"governance.planningexecutionauthorization:{item.pk}:grc-pending")
    assert task.assignee == approver
    assert task.due_date == due

    pdca.decide_authorization(
        actor=approver,
        authorization=item,
        approve=True,
        reference="URG-4",
        evidence_url="https://minutes.example.invalid/urgency-4",
    )
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE

    lapsed = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=today + timedelta(days=2),
    )
    lapsed_task = Task.objects.get(
        source_key=f"governance.planningexecutionauthorization:{lapsed.pk}:grc-pending"
    )
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    pdca.schedule_authorization_alerts()
    lapsed.refresh_from_db()
    lapsed_task.refresh_from_db()
    assert lapsed.decision == "EXPIRED"
    assert lapsed_task.status == TaskStatus.DONE
    assert Notification.objects.filter(
        recipient=manager, dedup_key=f"planning-urgency-request-expired:{lapsed.pk}"
    ).exists()


@pytest.mark.parametrize("relation", ["governance_risks", "plan_risks"])
def test_urgent_authorization_requires_new_decision_for_added_risk(planning_case, relation):
    manager, approver, _, _, need, _, action = planning_case
    today = timezone.localdate()
    risk = m.GovernanceRisk.objects.create(
        code="URG-RISK",
        title="Risk to treat",
        description="New operational risk",
        category=m.ReferenceValue.objects.create(
            kind=m.ReferenceValueKind.RISK_CATEGORY, code="URG-RISK", label="Operational"
        ),
        unit=need.unit,
        owner=manager,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response="MITIGATE",
        treatment_plan="Deploy controls",
        next_review=today + timedelta(days=30),
    )

    def authorize():
        authorization = pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Immediate need",
            scope="Execute the defined commitment",
            regularize_by=today + timedelta(days=5),
        )
        return pdca.decide_authorization(
            actor=approver,
            authorization=authorization,
            approve=True,
            reference="URG-RISK",
            evidence_url="https://minutes.example.invalid/urgency-risk",
        )

    authorize()
    assert pdca.action_authorized(action)
    if relation == "governance_risks":
        action.governance_risks.add(risk)
    else:
        planned_risk = action.plan_risks.get()
        planned_risk.linked_risk = risk
        planned_risk.save()
    with pytest.raises(ValidationError, match="still a draft"):
        pdca.require_risk(risk)
    # The status-only projection must reject the same stale authorization without exposing its details.
    with pytest.raises(ValidationError, match="authorized planning action"):
        pdca.require_risk(risk, explain=False)

    authorization = authorize()
    assert authorization.snapshot["risks"] == [str(risk.pk)]
    assert pdca.require_risk(risk).pk == action.pk
    assert pdca.require_risk(risk, explain=False).pk == action.pk
    # The same risk linked through both paths does not expand the authorized scope.
    action.governance_risks.add(risk)
    planned_risk = action.plan_risks.get()
    planned_risk.linked_risk = risk
    planned_risk.save()
    assert pdca.require_risk(risk).pk == action.pk
    assert pdca.require_risk(risk, explain=False).pk == action.pk


def test_pending_urgent_start_is_shown_to_the_requester_and_queued_for_whoever_deliberates(
    planning_case, user_factory, client, monkeypatch
):
    from types import SimpleNamespace

    from core.forms import person_label
    from governance.services.grc_work import waiting_decisions

    manager, approver, _, _, _, revision, action = planning_case
    pdca_url = reverse("management:planning-pdca", args=[revision.pk])
    item = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )

    reason = pdca.authorization_reason(action)
    assert person_label(approver) in reason
    assert "Immediate need" not in reason and "still a draft" not in reason
    assert reason.url == pdca_url

    def planning_entries(user):
        return [entry for entry in waiting_decisions(user) if entry["domain"] == "planejamento"]

    (entry,) = planning_entries(approver)
    assert (entry["count"], entry["url"]) == (1, pdca_url)
    assert planning_entries(manager) == []
    assert planning_entries(user_factory()) == []

    client.force_login(approver)
    tasks = client.get(reverse("management:task-list")).text
    assert "Decisions waiting for you" in tasks and "Urgent starts to deliberate (1)" in tasks
    focused = client.get(reverse("management:planning-list"), {"focus": "urgent-decisions"})
    assert planning_case[2].code in focused.text
    assert "cycles with urgent starts to deliberate" in focused.text

    # Several revisions: one link to the list, on every unit, as the count is.
    with monkeypatch.context() as patch:
        patch.setattr(
            pdca,
            "authorizations_to_deliberate",
            lambda user: [SimpleNamespace(action=SimpleNamespace(plan_revision_id=pk)) for pk in (1, 2)],
        )
        (many,) = planning_entries(approver)
    assert many["count"] == 2
    assert many["url"] == reverse("management:planning-list") + "?focus=urgent-decisions&scope_unit=all"

    pdca.decide_authorization(
        actor=approver,
        authorization=item,
        approve=True,
        reference="URG-9",
        evidence_url="https://minutes.example.invalid/urgency-9",
    )
    assert planning_entries(approver) == []


def test_changed_urgent_start_request_can_be_rejected_but_not_approved_and_is_not_called_pending(
    planning_case, user_factory, client
):
    from governance.services.grc_work import waiting_decisions

    manager, approver, cycle, _, _, _, action = planning_case
    item = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    action.description = "Changed after the request"
    action.save()

    assert "still a draft" in pdca.authorization_reason(action)

    def queued():
        return [e for e in waiting_decisions(approver) if e["domain"] == "planejamento"]

    assert len(queued()) == 1
    with pytest.raises(ValidationError, match="commitment has changed"):
        pdca.decide_authorization(actor=approver, authorization=item, approve=True, reference="URG-X")
    pdca.decide_authorization(
        actor=approver,
        authorization=item,
        approve=False,
        reference="URG-X",
        evidence_url="https://minutes.example.invalid/urgency-x",
    )
    item.refresh_from_db()
    assert item.decision == "REJECTED" and queued() == []

    client.force_login(user_factory())
    focused = client.get(reverse("management:planning-list"), {"focus": "urgent-decisions"})
    assert focused.status_code == 200 and cycle.code not in focused.text


def test_discarding_a_draft_revision_closes_its_urgent_starts_and_frees_the_plan(
    planning_case, user_factory, client, monkeypatch
):
    from core.models import AuditEvent
    from governance.models import ExecutionState, ProcessExecution
    from governance.services import planning
    from governance.services.planning_workspace import cycle_url
    from tests.support.risk_governance import create_risk
    from work.models import Task, TaskStatus

    manager, approver, cycle, _, need, revision, action = planning_case
    plan = revision.plan
    risk = create_risk(need.unit, manager, code="DISCARD-RISK")
    action.governance_risks.add(risk)

    def request():
        return pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Immediate need",
            scope="Execute the defined commitment",
            regularize_by=timezone.localdate() + timedelta(days=5),
        )

    pdca.decide_authorization(
        actor=approver,
        authorization=request(),
        approve=True,
        reference="URG-D",
        evidence_url="https://minutes.example.invalid/urgency-d",
    )
    pending = request()
    assert pdca.action_authorized(action) and pdca.risk_actions(risk).exists()

    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPRAISAL")
    with pytest.raises(ValidationError, match="Withdraw it from deliberation first"):
        planning.discard_plan_revision(revision, manager)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")

    url = reverse("management:planning-plan-revision-discard", args=[plan.pk, revision.pk])
    client.force_login(user_factory())
    assert client.post(url).status_code == 403
    client.force_login(manager)
    assert url in client.get(cycle_url(cycle, "plan", revision=revision, section="approvals")).text
    response = client.post(url)
    assert response.status_code == 302

    revision.refresh_from_db()
    pending.refresh_from_db()
    assert revision.state == "DISCARDED" and pending.decision == "EXPIRED"
    task = Task.objects.get(source_key=f"governance.planningexecutionauthorization:{pending.pk}:grc-pending")
    assert task.status == TaskStatus.CANCELLED
    assert not pdca.action_authorized(m.PlanningAction.objects.get(pk=action.pk))
    assert not pdca.risk_actions(risk).exists()
    assert pdca.authorizations_to_deliberate(approver) == []
    assert AuditEvent.objects.filter(
        action="WORKFLOW_PLANNING_PLAN_DISCARD", object_id=str(revision.pk)
    ).exists()
    execution = ProcessExecution.objects.get(
        subject_type="governance.ictplanrevision", subject_id=str(revision.pk)
    )
    assert execution.state == ExecutionState.CANCELLED

    with pytest.raises(ValidationError, match="Discarded revisions cannot be changed"):
        revision.save()

    create_page = client.get(reverse("management:planning-plan-revision-create", args=[plan.pk])).text
    assert "While it is open no other revision of the plan can be started" in create_page
    assert f'data-confirm="Open a new revision of {plan.code}?"' in create_page
    texts = {"presentation": "Presentation", "introduction": "Introduction"}
    assert planning.create_plan_revision(plan, manager, **texts).revision == revision.revision + 1

    # Its approved urgent start can no longer be regularized: no daily regularization alerts.
    later = timezone.localdate() + timedelta(days=6)
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: later)
    assert pdca.schedule_authorization_alerts() == 0


def test_discarded_revision_page_says_its_urgent_starts_are_no_longer_in_effect(
    planning_case, user_factory, client
):
    from django.utils.translation import gettext

    from governance.services import planning

    manager, approver, _, _, _, revision, action = planning_case
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-N",
        evidence_url="https://minutes.example.invalid/urgency-n",
    )
    pending = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Another",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    client.force_login(manager)
    page = reverse("management:planning-pdca", args=[revision.pk])
    notice = gettext("no longer in effect: revision discarded")
    assert notice not in client.get(page).text

    planning.discard_plan_revision(revision, manager)
    text = client.get(page).text
    assert notice in text
    assert reverse("management:planning-authorization-decide", args=[revision.pk, pending.pk]) not in text


def test_opening_a_revision_says_which_revision_was_opened(planning_case, client):
    from django.utils.translation import gettext

    from governance.services import planning

    manager, *_, revision, _ = planning_case
    planning.discard_plan_revision(revision, manager)
    client.force_login(manager)
    url = reverse("management:planning-plan-revision-create", args=[revision.plan_id])
    initial = client.get(url).context["form"].initial
    data = {key: value for key, value in initial.items() if value not in (None, "")}
    data.setdefault("presentation", "Presentation")
    data.setdefault("introduction", "Introduction")
    response = client.post(url, data, follow=True)
    flash = [str(item) for item in response.context["messages"]][-1]
    assert flash == gettext("Plan revision %(revision)s opened as a draft.") % {
        "revision": revision.revision + 1
    }


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_urgent_start_services_lock_the_task_graph_first(planning_case):
    from governance.services.planning import discard_plan_revision
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    # Request, decision and discard all close or open tasks: graph lock, then rows, then audit.
    manager, approver, _, _, _, revision, action = planning_case

    def request():
        return pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Immediate need",
            scope="Execute the defined commitment",
            regularize_by=timezone.localdate() + timedelta(days=5),
        )

    with advisory_lock_before_rows("governance_ictplanrevision", GRAPH_LOCK), graph_before_audit():
        item = request()
    with (
        advisory_lock_before_rows("governance_planningexecutionauthorization", GRAPH_LOCK),
        graph_before_audit(),
    ):
        pdca.decide_authorization(
            actor=approver,
            authorization=item,
            approve=True,
            reference="URG-L",
            evidence_url="https://minutes.example.invalid/urgency-l",
        )
    request()
    with advisory_lock_before_rows("governance_ictplanrevision", GRAPH_LOCK), graph_before_audit():
        discard_plan_revision(revision, manager)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_authorization_alerts_job_locks_the_task_graph_first(planning_case, monkeypatch):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    manager, _, _, _, _, _, action = planning_case
    pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    later = timezone.localdate() + timedelta(days=6)
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: later)
    with (
        advisory_lock_before_rows("governance_planningexecutionauthorization", GRAPH_LOCK),
        graph_before_audit(),
    ):
        pdca.schedule_authorization_alerts()
    assert m.PlanningExecutionAuthorization.objects.get(action=action).decision == "EXPIRED"


def test_commitment_form_offers_neither_discarded_baselines_nor_archived_programs(
    planning_case, catalog_factory, client
):
    manager, _, revision, _, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    discarded = BaselineRevision.objects.create(
        program=baseline.program, release=baseline.release, revision=2, created_by=manager
    )
    BaselineRevision.objects.filter(pk=discarded.pk).update(state="SUPERSEDED")
    archived = BaselineRevision.objects.create(
        program=ComplianceProgram.objects.create(code="ARCHIVED-PROG", name="Archived"),
        release=baseline.release,
        revision=1,
        created_by=manager,
    )
    # The historical baseline exists before its program becomes read-only.
    from compliance.services.programs import archive_program

    archive_program(archived.program, manager, reason="Retired program")
    client.force_login(manager)
    form = client.get(
        reverse("management:planning-content-create", args=["commitment", revision.pk])
    ).context["form"]
    offered = set(form.fields["baseline"].queryset)
    assert baseline in offered
    assert discarded not in offered and archived not in offered


def test_improvement_refuses_a_task_assigned_to_someone_else(planning_case, unit, client):
    from work.execution import link_execution
    from work.services import create_task

    manager, approver, _, _, _, revision, action = planning_case
    approve(revision, manager, approver)
    review = m.PlanningManagementReview.objects.create(
        period=revision.monitoring_periods.order_by("period_start").first(),
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    others = create_task(actor=manager, title="Someone else's activity", assignee=approver, unit=unit)
    link_execution(actor=manager, action=action, target=others, kind="tasks")
    unrelated = create_task(actor=manager, title="Activity of another plan", assignee=manager, unit=unit)

    with pytest.raises(ValidationError, match="Choose a task assigned to the improvement owner"):
        pdca.create_improvement(
            actor=manager,
            review=review,
            description="Fix configuration and test",
            owner=manager,
            due_date=timezone.localdate() + timedelta(days=10),
            task=others,
        )
    assert not m.PlanningImprovement.objects.filter(review=review).exists()

    # The picker offers only the action's own work.
    client.force_login(manager)
    form = client.get(
        reverse("management:planning-improvement-create", args=[revision.pk, review.pk])
    ).context["form"]
    offered = set(form.fields["task"].queryset)
    assert others in offered
    assert unrelated not in offered
    # Each option names its origin and assignee; leaving it empty creates the owner's task.
    from core.forms import picker_label

    assert picker_label(approver) in form.fields["task"].label_from_instance(others)
    assert "Leave it empty to create one" in str(form.fields["task"].description)


def test_authorization_history_names_the_applicant_and_the_recorder(planning_case, client):
    manager, approver, _, _, _, revision, action = planning_case
    for user, first in ((manager, "Marta"), (approver, "Aurora")):
        user.first_name, user.last_name = first, "Planner"
        user.save()
    item = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Execute the defined commitment",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=item,
        approve=True,
        reference="URG-1",
        evidence_url="https://minutes.example.invalid/urgency-1",
    )
    client.force_login(approver)
    page = client.get(reverse("management:planning-pdca", args=[revision.pk])).content.decode()
    assert "· applicant: Marta Planner" in page and "· register: Aurora Planner" in page
    assert f"applicant: {manager.username}" not in page and f"register: {approver.username}" not in page


def test_regularized_authorization_stops_alerting_after_the_plan_term(planning_case, monkeypatch):
    from core.models import Notification

    manager, approver, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Urgent",
        scope="Scope",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG",
        evidence_url="https://minutes.example.invalid/urgency",
    )
    approve(revision, manager, approver)
    # The approval regularized it for good, also once the plan's term ended (G02).
    for day in (today + timedelta(days=3), revision.end_date + timedelta(days=1)):
        monkeypatch.setattr(pdca.timezone, "localdate", lambda day=day: day)
        assert pdca.schedule_authorization_alerts() == 0
    assert not Notification.objects.filter(
        dedup_key__startswith=f"planning-urgency-expired:{authorization.pk}:"
    ).exists()


def test_project_linked_after_an_urgent_authorization_can_start(planning_case):
    from core.models import AccessRole, Capability
    from work.models import ProjectStatus
    from work.planning import create_linked_project
    from work.services import transition_project

    manager, approver, _, _, _, _, action = planning_case
    AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST").capabilities.add(
        Capability.objects.get(code="portfolio.products.read")
    )
    today = timezone.localdate()
    action.products.add(
        m.Product.objects.create(
            name="Urgent delivery product",
            unit=action.execution_unit,
            owner=manager,
            description="Delivery",
            purpose="Purpose",
            expected_results="Results",
        )
    )
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Immediate need",
        scope="Defined delivery",
        regularize_by=today + timedelta(days=10),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-2",
        evidence_url="https://minutes.example.invalid/urgency-2",
    )
    # The work that executes the authorized action is linked afterwards: it must not void it (G03).
    project = create_linked_project(
        actor=manager,
        action=action,
        code="URG-AFTER",
        title="Urgent initiative",
        description="Urgent delivery",
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=20),
        products=list(action.products.all()),
    )
    action.refresh_from_db()
    assert pdca.action_authorized(action)
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    project.refresh_from_db()
    assert project.status == ProjectStatus.ACTIVE


def test_urgent_authorization_requires_structural_prerequisites_and_future_start_deadline(planning_case):
    manager, *_, action = planning_case
    today = timezone.localdate()

    m.PlanningAction.objects.filter(pk=action.pk).update(execution_scope="")
    action.refresh_from_db()
    with pytest.raises(ValidationError, match="selected solution, goal, and execution scope"):
        pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Missing scope check",
            scope="Execution window",
            regularize_by=today + timedelta(days=10),
        )

    m.PlanningAction.objects.filter(pk=action.pk).update(
        execution_scope="Execute defined deliverable",
        planned_start=today + timedelta(days=5),
        planned_end=today + timedelta(days=20),
    )
    action.refresh_from_db()
    with pytest.raises(ValidationError, match="earlier than the action start date"):
        pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Deadline too early",
            scope="Execution window",
            regularize_by=today + timedelta(days=2),
        )


def test_urgent_authorization_api_decide_accepts_evidence_pdf_and_metadata(planning_case):
    from rest_framework.test import APIClient

    manager, approver, *_, action = planning_case
    today = timezone.localdate()
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Operational continuity",
        scope="Start urgent procurement preparation",
        regularize_by=today + timedelta(days=7),
    )

    api = APIClient()
    api.force_authenticate(approver)
    pdf = _blank_pdf("urgency-minutes.pdf")
    response = api.post(
        f"/api/v1/management/planning/authorizations/{authorization.pk}/decide/",
        {
            "approve": True,
            "reference": "ATA-API-2026",
            "decided_on": today.isoformat(),
            "opinion": "Approved pending plan regularization.",
            "evidence": pdf,
        },
        format="multipart",
    )
    assert response.status_code == 200, response.content
    authorization.refresh_from_db()
    assert authorization.decision == "APPROVED"
    assert authorization.decided_on == today
    assert authorization.opinion == "Approved pending plan regularization."
    assert authorization.evidence_name == "urgency-minutes.pdf"
    assert authorization.evidence_sha256
