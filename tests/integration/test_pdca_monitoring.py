from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import AccessRole, CapabilityCode, RoleAssignment
from governance import models as m
from governance.services import pdca
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.client import institutional_url, without_analysis_html
from tests.support.frontend import has_control
from tests.support.pdca import _dashboard_authorization as _dashboard_authorization
from tests.support.pdca import _executive_metrics as _executive_metrics
from tests.support.pdca import approve as approve
from tests.support.pdca import commitment_case as commitment_case
from tests.support.planning import _decision as _decision
from tests.support.planning import _grant_legacy_capability as _grant_legacy_capability
from tests.support.planning import submit_ended_period
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case

pytestmark = pytest.mark.django_db


def test_pdca_deviation_requires_disposition_and_verification(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    # approver is not the cycle owner; make it a team member (before the plan revision
    # locks the foundation) so it can act as an independent verifier below
    # (ensure_cycle_monitor requires owner or team membership).
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    with pytest.raises(ValidationError, match="PDCA analysis"):
        pdca.validate_monitoring(period)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    with pytest.raises(ValidationError, match="action"):
        pdca.validate_monitoring(period)
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    pdca.validate_monitoring(period)
    with pytest.raises(ValidationError, match="approved deliberation"):
        pdca.verify_improvement(actor=approver, improvement=improvement, verification="Effective test")
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    # The owner cannot verify their own improvement; independence is enforced like BPM/service management.
    with pytest.raises(ValidationError, match="independent reviewer"):
        pdca.verify_improvement(
            actor=manager, improvement=improvement, verification="Re-execution proved effectiveness"
        )
    with pytest.raises(ValidationError, match="(?i)verification"):
        pdca.verify_improvement(actor=approver, improvement=improvement, verification="")
    pdca.verify_improvement(
        actor=approver, improvement=improvement, verification="Re-execution proved effectiveness"
    )
    improvement.refresh_from_db()
    assert improvement.completed_at
    review.analysis = "Rewrite history"
    with pytest.raises(ValidationError, match="open or returned"):
        review.save()


def test_create_improvement_creates_owner_task_with_due_date(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    due_date = timezone.localdate() + timedelta(days=10)
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=due_date,
    )
    assert improvement.task_id is not None
    assert improvement.task.assignee_id == manager.pk
    assert improvement.task.due_date == due_date
    # The title says what to do, not only for which action (R3-PLAN-10).
    from django.utils import translation

    with translation.override("en"):
        assert improvement.task.display_title == (
            f"Correction or improvement: {action.code} — Fix configuration and test"
        )
    # Born as the action's execution: the owner starts it without anyone linking it first.
    from work.models import TaskStatus
    from work.services import transition_task

    assert improvement.task.planning_action_links.get().action_id == action.pk
    transition_task(actor=manager, task=improvement.task, action="start")
    improvement.task.refresh_from_db()
    assert improvement.task.status == TaskStatus.IN_PROGRESS


def test_create_improvement_keeps_the_task_when_the_action_cannot_take_execution(
    planning_case, catalog_factory
):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    m.PlanningAction.objects.filter(pk=action.pk).update(execution_scope="")
    action.refresh_from_db()
    review = m.PlanningManagementReview.objects.create(
        period=revision.monitoring_periods.order_by("period_start").first(),
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    assert improvement.task_id is not None
    assert not improvement.task.planning_action_links.exists()


def test_create_improvement_rolls_back_orphan_task_when_scope_rejects_it(unit, user_factory):
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )
    from tests.support.planning_workspace import _grant_work_management
    from work.models import Task

    # covered_units is immutable once a cycle has plans, so the cycle must be built as
    # SELECTED_UNITS (covering `unit`) from the start rather than mutated afterwards.
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="SCOPE")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    # Strip the action's execution unit so the auto-created task has no unit, which
    # PlanningImprovement.clean() rejects since the cycle scope is not INSTITUTIONAL.
    m.PlanningAction.objects.filter(pk=action.pk).update(execution_unit=None)
    action.refresh_from_db()
    due_date = timezone.localdate() + timedelta(days=10)
    tasks_before = Task.objects.filter(assignee=approver).count()
    notifications_before = approver.notifications.count()

    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=approver,
        due_date=due_date,
    )

    assert improvement.task_id is None
    assert Task.objects.filter(assignee=approver).count() == tasks_before
    assert approver.notifications.count() == notifications_before + 1
    assert not approver.notifications.filter(dedup_key__startswith="work:task:").exists()
    request = approver.notifications.get(dedup_key=f"planning-improvement:{improvement.pk}")
    assert request.about == f"governance.planningimprovement:{improvement.pk}" and request.read_at is None

    # Verified done by an independent monitor, the owner's request is answered.
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    pdca.verify_improvement(actor=manager, improvement=improvement, verification="Re-run proved it")
    request.refresh_from_db()
    assert request.read_at is not None


def test_create_improvement_falls_back_without_task_when_actor_lacks_task_rights(
    planning_case, catalog_factory, user_factory
):
    from work.models import Task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    monitor_role = AccessRole.objects.create(
        code="PDCA_MONITOR_NO_TASKS_TEST", name="Monitor without task management"
    )
    _grant_legacy_capability(monitor_role, CapabilityCode.PLANNING_MONITOR)
    monitor = user_factory(role=None, username="pdca.monitor.no.tasks")
    RoleAssignment.objects.create(user=monitor, role=monitor_role, unit=None)
    # Team membership must be granted before the foundation leaves prep; it locks after.
    planning_cases.add_team_member(revision.plan.cycle, monitor)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    due_date = timezone.localdate() + timedelta(days=10)
    tasks_before = Task.objects.filter(assignee=approver).count()
    notifications_before = approver.notifications.count()

    # ensure_cycle_monitor passes (team member + monitor capability) but create_task
    # itself requires TASKS_MANAGE, which this monitor lacks, so it raises PermissionDenied
    # internally; create_improvement must fall back to no task rather than propagate it.
    improvement = pdca.create_improvement(
        actor=monitor,
        review=review,
        description="Fix configuration and test",
        owner=approver,
        due_date=due_date,
    )

    assert improvement.task_id is None
    assert Task.objects.filter(assignee=approver).count() == tasks_before
    assert approver.notifications.count() == notifications_before + 1
    assert not approver.notifications.filter(dedup_key__startswith="work:task:").exists()
    assert approver.notifications.filter(dedup_key=f"planning-improvement:{improvement.pk}").exists()


def test_create_improvement_rejects_an_explicit_task_outside_cycle_scope(unit, other_unit, user_factory):
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )
    from tests.support.planning_workspace import _grant_work_management
    from work.services import create_task

    # Same non-institutional cycle shape as the auto-create regression above, built from
    # scratch because it must cover `unit` and stay a SELECTED_UNITS scope throughout.
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="PICKED")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    # A picked task whose unit is outside the cycle's covered units (`other_unit`, not `unit`).
    picked_task = create_task(
        actor=manager, title="Task outside the scope", assignee=approver, unit=other_unit
    )
    due_date = timezone.localdate() + timedelta(days=10)

    with pytest.raises(ValidationError, match="beyond the scope"):
        pdca.create_improvement(
            actor=manager,
            review=review,
            description="Fix configuration and test",
            owner=approver,
            due_date=due_date,
            task=picked_task,
        )

    assert not m.PlanningImprovement.objects.filter(review=review).exists()


def test_verify_improvement_rejects_owner_and_requires_task_done(planning_case, catalog_factory):
    from work.models import TaskStatus
    from work.services import transition_task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    # approver is not the cycle owner; make it a team member (before the plan revision
    # locks the foundation) so it can act as an independent verifier below
    # (ensure_cycle_monitor requires owner or team membership).
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    with pytest.raises(ValidationError, match="independent reviewer"):
        pdca.verify_improvement(
            actor=manager, improvement=improvement, verification="Re-execution proved effectiveness"
        )
    with pytest.raises(ValidationError, match="Complete the linked task"):
        pdca.verify_improvement(
            actor=approver, improvement=improvement, verification="Re-execution proved effectiveness"
        )
    transition_task(actor=manager, task=improvement.task, action="start")
    transition_task(actor=manager, task=improvement.task, action="done")
    improvement.task.refresh_from_db()
    assert improvement.task.status == TaskStatus.DONE
    pdca.verify_improvement(
        actor=approver, improvement=improvement, verification="Re-execution proved effectiveness"
    )
    improvement.refresh_from_db()
    assert improvement.completed_at


@pytest.mark.postgres
@pytest.mark.parametrize("with_task", [True, False])
def test_verify_improvement_locks_only_the_improvement_row(planning_case, catalog_factory, with_task):
    """FOR UPDATE must not reach the nullable task join (PostgreSQL NotSupportedError)."""
    from work.models import Task, TaskStatus

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Insufficient effectiveness",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix configuration",
        updated_by=manager,
    )
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Fix configuration and test",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    if with_task:
        Task.objects.filter(pk=improvement.task_id).update(status=TaskStatus.DONE)
    else:
        m.PlanningImprovement.objects.filter(pk=improvement.pk).update(task=None)
    improvement.refresh_from_db()

    pdca.verify_improvement(actor=approver, improvement=improvement, verification="Re-execution proved it")

    improvement.refresh_from_db()
    assert improvement.completed_at and improvement.verified_by == approver


def test_planning_pdca_web_and_api(planning_case, catalog_factory, client):
    manager, _, revision, _, baseline, item, commitment = commitment_case(planning_case, catalog_factory)
    client.force_login(manager)
    response = client.get(reverse("management:planning-pdca", args=[revision.pk]))
    assert response.status_code == 200
    assert "Copy SCF catalog controls" in without_analysis_html(response.content.decode())
    response = client.get(
        reverse("management:planning-copy-controls", args=[revision.pk, baseline.pk]),
        {"q": item.control.code},
    )
    assert response.status_code == 200
    assert item.control.title in without_analysis_html(response.content.decode())
    response = client.post(
        f"/api/v1/management/planning/management-commitments/{commitment.pk}/copy-controls/",
        {"controls": [str(item.control_id)], "rationale": "Cycle selection"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    response = client.get(f"/api/v1/management/planning/pdca/{revision.pk}/")
    assert response.status_code == 200, response.content
    assert response.json()["coverage"][0]["authorized"] is False


def test_next_revision_receives_improvements_for_new_decision(planning_case, catalog_factory, client):
    from governance.services.planning import clone_annual_cycle

    manager, approver, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    commitment.visibility = "RESTRICTED"
    commitment.save()
    approve(revision, manager, approver)
    snapshot = revision.snapshot
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Replan the rollout",
        has_deviation=True,
        disposition="REPLAN",
        rationale="Insufficient capacity",
        updated_by=manager,
    )
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Reassess resources",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=60),
    )
    _, revisions = clone_annual_cycle(revision.plan.cycle, manager)
    next_revision = revisions[0]
    proposal = m.PlanningImprovementProposal.objects.get(plan_revision=next_revision)
    assert proposal.improvement_id == improvement.pk
    assert proposal.disposition == "PENDING"
    assert proposal.visibility == "RESTRICTED"
    assert next_revision.state == "DRAFT"
    (issue,) = [issue for issue in pdca.planning_issues(next_revision) if "Review the improvement" in issue]
    # The pending item opens the proposal to decide, not the submission section it is listed in.
    assert issue.url == reverse(
        "management:planning-content-edit", args=["improvement-proposal", next_revision.pk, proposal.pk]
    )
    assert proposal.get_disposition_display() == "To decide"
    assert not pdca.management_payload(next_revision, restricted=False)["previous_improvements"]
    with pytest.raises(ValidationError, match="destination with justification"):
        proposal.delete()
    client.force_login(manager)
    delete_url = reverse("management:planning-content-delete", args=["improvement-proposal", proposal.pk])
    response = client.get(
        reverse("management:planning-cycle-detail", args=[revision.plan.cycle_id]),
        {"revision": str(next_revision.pk), "tab": "plan", "section": "actions"},
    )
    assert response.status_code == 200
    assert f'id="item-{proposal.pk}"' in without_analysis_html(response.content.decode())
    assert delete_url not in without_analysis_html(response.content.decode())
    response = client.post(delete_url)
    assert response.status_code == 302
    proposal.refresh_from_db()
    assert proposal.disposition == "PENDING"
    assert any("Review the improvement" in issue for issue in pdca.planning_issues(next_revision))
    proposal.disposition = "INCLUDE"
    proposal.rationale = "Capacity planned in the revision"
    with pytest.raises(ValidationError, match="action"):
        proposal.save()
    proposal.action = m.PlanningAction.objects.get(plan_revision=next_revision, code=action.code)
    proposal.save()
    assert not any("Review the improvement" in issue for issue in pdca.planning_issues(next_revision))
    revision.refresh_from_db()
    assert revision.snapshot == snapshot
    action.refresh_from_db()
    assert pdca.action_authorized(action)


def test_commitment_scope_and_pdca_api_isolate_units(
    planning_case, catalog_factory, unit, user_factory, client
):
    from core.models import OrganizationUnit, Role
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    manager, approver, _, _, _, _, commitment = commitment_case(planning_case, catalog_factory)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="SCOPED")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, need, manager)
    commitment.plan_revision = revision
    commitment.action = action
    with pytest.raises(ValidationError, match="scope"):
        commitment.full_clean()
    another = OrganizationUnit.objects.create(code="OUTSIDE", name="Other unit")
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=another)
    client.force_login(outsider)
    response = client.get(f"/api/v1/management/planning/pdca/{revision.pk}/")
    assert response.status_code == 404


def test_monitoring_requires_disposition_for_approved_nonconformity(planning_case, catalog_factory):
    from compliance.models import AssessmentState, ConformityResult, ControlAssessment

    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    activate_baseline(baseline, manager)
    today = timezone.localdate()
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="PDCA verification",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    )
    period = revision.monitoring_periods.get(period_start__lte=today, period_end__gte=today)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Results under analysis",
        disposition="KEEP",
        rationale="Monitor effectiveness",
        updated_by=manager,
    )
    assessment = campaign.assessments.get()
    ControlAssessment.objects.filter(pk=assessment.pk).update(result=ConformityResult.NONCONFORMING)
    pdca.validate_monitoring(period)  # Provisional results do not imply an approved deviation.
    ControlAssessment.objects.filter(pk=assessment.pk).update(state=AssessmentState.APPROVED)
    with pytest.raises(ValidationError, match="unsatisfactory results"):
        pdca.validate_monitoring(period)
    review.has_deviation = True
    review.rationale = "Keep temporarily, under the body's follow-up"
    review.save()
    pdca.validate_monitoring(period)


def test_workspace_hides_commitments_of_restricted_actions(
    planning_case, catalog_factory, user_factory, client
):
    from core.models import Role
    from governance.services.planning_access import can_view_cycle

    manager, _, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    assert not can_view_cycle(viewer, revision.plan.cycle, restricted=True)
    url = reverse("management:planning-cycle-detail", args=[revision.plan.cycle_id])
    params = {"revision": str(revision.pk), "tab": "plan", "section": "actions"}
    marker = f'id="item-{commitment.pk}"'
    client.force_login(viewer)
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker in without_analysis_html(response.content.decode())

    action.visibility = "RESTRICTED"
    action.save()
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker not in without_analysis_html(response.content.decode())
    assert commitment.scope not in without_analysis_html(response.content.decode())

    client.force_login(manager)
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker in without_analysis_html(response.content.decode())
    assert commitment.scope in without_analysis_html(response.content.decode())


@pytest.mark.parametrize("outcome", ["APPROVED", "RETURNED"])
@pytest.mark.parametrize("after_expiry", [False, True])
def test_monitoring_deliberates_frozen_evidence_after_operational_changes(
    planning_case, catalog_factory, outcome, after_expiry, monkeypatch, client
):
    from governance.services.planning import (
        decide_monitoring_period,
        monitoring_payload,
        set_planning_indicator_measurement,
    )

    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    activate_baseline(baseline, manager)
    today = timezone.localdate()
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Assessments during deliberation",
        starts_on=today,
        due_date=today + timedelta(days=1),
        actor=manager,
    )
    period = revision.monitoring_periods.get(period_start__lte=today, period_end__gte=today)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Assessments in progress",
        disposition="KEEP",
        rationale="Keep following the results",
        updated_by=manager,
    )
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Follow the rollout",
        owner=manager,
        due_date=today + timedelta(days=10),
    )
    for objective in m.ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision):
        m.PlanningObjectiveUpdate.objects.create(
            period=period,
            objective_version=objective,
            status="ACTIVE",
            progress_percent=25,
            narrative="Objective in progress",
            deviation_reason="Key results not yet measured in the period",
            updated_by=manager,
        )
    update = m.PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status="ACTIVE",
        progress_percent=25,
        narrative="Action in progress",
        updated_by=manager,
    )
    for commitment in m.PlanningIndicatorCommitment.objects.filter(plan_revision=revision):
        set_planning_indicator_measurement(
            period,
            manager,
            commitment=commitment,
            actual_value=99,
            narrative="Indicator measured in the period",
        )
    if after_expiry:
        monkeypatch.setattr(timezone, "localdate", lambda: revision.end_date + timedelta(days=1))
        with pytest.raises(ValidationError, match="authorized planning action"):
            pdca.require_indicator(commitment.indicator)
    submit_ended_period(period, manager, approver)
    period.refresh_from_db()
    frozen_snapshot = period.snapshot
    from work.services import create_task

    task = create_task(actor=manager, title="Follow the rollout", assignee=manager)
    client.force_login(manager)
    improvement_url = reverse("planningimprovement-detail", args=[improvement.pk])
    response = client.patch(improvement_url, {"task": str(task.pk)}, content_type="application/json")
    assert response.status_code == 400
    improvement.refresh_from_db()
    assert improvement.task_id is None
    assessment = campaign.assessments.get()
    assessment.actual_maturity = 2
    assessment.save()
    assert pdca.monitoring_evidence(period) != frozen_snapshot["restricted"]["management_evidence"]
    for restricted, audience in [(True, "restricted"), (False, "internal")]:
        assert (
            monitoring_payload(period, restricted=restricted)["management_evidence"]
            == (frozen_snapshot[audience]["management_evidence"])
        )

    decision = {**_decision("PDCA-EVIDENCE"), "outcome": outcome}
    # Evidence may evolve, but changes to the report itself must still be rejected.
    m.PlanningActionUpdate.objects.filter(pk=update.pk).update(narrative="Improper change")
    with pytest.raises(ValidationError, match="changed after submission"):
        decide_monitoring_period(period, approver, **decision)
    m.PlanningActionUpdate.objects.filter(pk=update.pk).update(narrative=update.narrative)
    decide_monitoring_period(period, approver, **decision)
    period.refresh_from_db()
    assert period.state == outcome
    assert period.snapshot == frozen_snapshot
    response = client.patch(improvement_url, {"task": str(task.pk)}, content_type="application/json")
    assert response.status_code == 200
    improvement.refresh_from_db()
    assert improvement.task_id == task.pk
    if outcome == "RETURNED":
        submit_ended_period(period, manager, approver)
        period.refresh_from_db()
        assert period.snapshot["restricted"]["management_evidence"] == pdca.monitoring_evidence(period)
        assert period.snapshot != frozen_snapshot
    else:
        assert (
            monitoring_payload(period)["management_evidence"]
            == (frozen_snapshot["restricted"]["management_evidence"])
        )


def test_monitoring_period_closes_only_after_it_ends(planning_case, catalog_factory, client):
    from governance.services.planning import submit_monitoring_period

    manager, approver, revision, *_ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    today = timezone.localdate()
    period = revision.monitoring_periods.filter(period_end__gt=today).order_by("period_start").first()
    with pytest.raises(ValidationError, match="after it ends"):
        submit_monitoring_period(period, manager, approver)
    client.force_login(manager)
    html = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).content.decode()
    assert has_control(html, "Close period and submit", tag="button", disabled=None)
    assert "can only be closed after it ends" in html
    future = revision.monitoring_periods.filter(period_start__gt=today).first()
    assert future.is_future and not revision.monitoring_periods.get(pk=period.pk).is_future
    # The PDCA selector names a period not started yet as the monitoring tab does (PLAN2-03).
    pdca_html = client.get(reverse("management:planning-pdca", args=[revision.pk])).content.decode()
    assert f"· {future.state_label}</option>" in pdca_html
    assert future.state_label != future.get_state_display()
    future_html = client.get(
        reverse("management:planning-monitoring-detail", args=[future.pk])
    ).content.decode()
    assert f'<span class="ui-badge">{future.state_label}</span>' in future_html
    future.state = m.PlanningMonitoringState.APPROVED
    assert not future.is_future


def test_executive_planning_totals_match_cycle_lists(planning_case, client):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    client.force_login(manager)
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="INVENTORY_RETURNED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="REVIEW")
    response = client.get(institutional_url(reverse("management:management-overview")))
    metrics = _executive_metrics(response)
    assert metrics["Accessible planning cycles"]["value"] == 1
    assert metrics["Cycles needing attention"]["value"] == 1
    assert metrics["Approved plans"]["value"] == 0
    for label in ["Accessible planning cycles", "Cycles needing attention", "Approved plans"]:
        listing = client.get(institutional_url(metrics[label]["url"]))
        assert listing.context["page"].paginator.count == metrics[label]["value"]
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="APPROVED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state="APPROVED", next_review=timezone.localdate()
    )
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    metrics = _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))
    assert metrics["Approved plans"]["value"] == metrics["Cycles needing attention"]["value"] == 1
    assert (
        client.get(institutional_url(metrics["Approved plans"]["url"])).context["page"].paginator.count == 1
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        next_review=timezone.localdate() + timedelta(days=31)
    )
    assert (
        _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))[
            "Cycles needing attention"
        ]["value"]
        == 0
    )


def test_executive_pdca_groups_pending_work_and_earliest_deadline(planning_case, client):
    manager, _, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    _dashboard_authorization(action, manager)
    _dashboard_authorization(action, manager, decision="APPROVED", days=-2)
    _dashboard_authorization(action, manager, decision="REJECTED", days=-10)
    # Seed the monitoring history directly; this test exercises aggregation, not approval gates.
    period = m.PlanningMonitoringPeriod(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=30),
        due_date=today + timedelta(days=35),
    )
    m.PlanningMonitoringPeriod.objects.bulk_create([period])
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Follow-up",
        updated_by=manager,
    )
    for completed in [False, True]:
        improvement = m.PlanningImprovement.objects.create(
            review=review,
            description="Improvement",
            owner=manager,
            due_date=today - timedelta(days=3),
        )
        if completed:
            m.PlanningImprovement.objects.filter(pk=improvement.pk).update(completed_at=timezone.now())
    client.force_login(manager)
    response = client.get(institutional_url(reverse("management:management-overview")))
    metrics = _executive_metrics(response)
    for label in ["Pending authorizations", "Overdue planning regularizations", "Open improvements"]:
        assert metrics[label]["value"] == 1
    # Each kind keeps its own earliest deadline, which picks the revision its KPI opens.
    [row] = pdca.governance_attention(manager, cycles=[revision.plan.cycle], today=today)
    assert (row["pending_due"], row["expired_due"], row["improvement_due"]) == (
        today + timedelta(days=5),
        today - timedelta(days=2),
        today - timedelta(days=3),
    )
    # Each KPI opens the PDCA that lists exactly what it counts; improvements on their period.
    pdca_page = client.get(institutional_url(metrics["Open improvements"]["url"])).context
    assert pdca_page["period"] == period
    open_improvements = [
        item for review in pdca_page["reviews"] for item in review.improvements.all() if not item.completed_at
    ]
    assert len(open_improvements) == metrics["Open improvements"]["value"]
    authorizations = client.get(institutional_url(metrics["Pending authorizations"]["url"])).context[
        "authorizations"
    ]
    assert authorizations.filter(decision="PENDING").count() == metrics["Pending authorizations"]["value"]
    assert (
        authorizations.filter(decision="APPROVED", regularize_by__lt=today).count()
        == metrics["Overdue planning regularizations"]["value"]
    )
    priorities = [item for item in response.context["priorities"] if item["domain"] == "PDCA"]
    assert len(priorities) == 1
    assert len(response.context["priorities"]) <= 12
    assert priorities[0]["due_date"] == today - timedelta(days=3)
    assert priorities[0]["urgency"] == 0
    assert (
        priorities[0]["url"]
        == reverse("management:planning-pdca", args=[revision.pk]) + f"?period={period.pk}"
    )
    assert client.get(institutional_url(priorities[0]["url"])).status_code == 200
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    metrics = _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))
    assert metrics["Overdue planning regularizations"]["value"] == 0
    assert metrics["Open improvements"]["value"] == 1
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    response = client.get(institutional_url(reverse("management:management-overview")))
    assert all(
        _executive_metrics(response)[label]["value"] == 0
        for label in [
            "Pending authorizations",
            "Overdue planning regularizations",
            "Open improvements",
        ]
    )
    assert not any(item["domain"] == "PDCA" for item in response.context["priorities"])


@pytest.mark.parametrize("hidden_by", ["action", "annex", "commitment"])
def test_executive_pdca_does_not_disclose_restricted_work(
    planning_case, catalog_factory, user_factory, unit, client, hidden_by
):
    from core.models import Role

    manager, _, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    _dashboard_authorization(action, manager)
    if hidden_by == "action":
        m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    elif hidden_by == "commitment":
        m.PlanningManagementCommitment.objects.filter(pk=commitment.pk).update(visibility="RESTRICTED")
    else:
        annex = m.PlanningAnnex.objects.create(
            plan_revision=revision,
            title="Restricted annex",
            purpose="Restricted detail",
            visibility="RESTRICTED",
        )
        m.PlanningAction.objects.filter(pk=action.pk).update(annex=annex)
    client.force_login(viewer)
    response = client.get(institutional_url(reverse("management:management-overview")))
    assert _executive_metrics(response)["Pending authorizations"]["value"] == 0
    assert not any(item["domain"] == "PDCA" for item in response.context["priorities"])
    client.force_login(manager)
    assert (
        _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))[
            "Pending authorizations"
        ]["value"]
        == 1
    )


def test_executive_planning_and_pdca_respect_selected_subtree_and_authorization(
    planning_case, unit, other_unit, client, user_factory
):
    from core.models import OrganizationUnit, Role
    from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY

    manager, _, cycle, _, _, _, action = planning_case
    parent = OrganizationUnit.objects.create(code="PARENT", name="Parent unit")
    unit.parent = parent
    unit.save()
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    # Re-scope the fixture without replaying the initialization workflow.
    cycle.covered_units.through.objects.create(planningcycle_id=cycle.pk, organizationunit_id=unit.pk)
    _dashboard_authorization(action, manager)
    client.force_login(manager)
    for selected, expected in [(parent, 1), (unit, 1), (other_unit, 0)]:
        session = client.session
        session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(selected.pk)
        session.save()
        metrics = _executive_metrics(client.get(reverse("management:management-overview")))
        assert metrics["Accessible planning cycles"]["value"] == expected
        assert metrics["Pending authorizations"]["value"] == expected
        assert (
            client.get(metrics["Accessible planning cycles"]["url"]).context["page"].paginator.count
            == expected
        )
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    client.force_login(outsider)
    metrics = _executive_metrics(client.get(reverse("management:management-overview")))
    assert metrics["Accessible planning cycles"]["value"] == metrics["Pending authorizations"]["value"] == 0


def test_improvement_api_creates_through_the_service_and_keeps_its_task(
    planning_case, catalog_factory, client
):
    from work.models import TaskStatus
    from work.services import create_task, transition_task

    manager, approver, revision, action, *_ = commitment_case(planning_case, catalog_factory)
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Weak",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix",
        updated_by=manager,
    )
    url = reverse("planningimprovement-list")
    payload = {
        "review": str(review.pk),
        "description": "Fix configuration",
        "owner": manager.pk,
        "due_date": str(timezone.localdate() + timedelta(days=10)),
    }
    client.force_login(manager)
    # Someone else's task would leave the owner unaware, as on the page (G01).
    other = create_task(actor=manager, title="Unrelated work", assignee=approver, unit=action.execution_unit)
    response = client.post(url, {**payload, "task": str(other.pk)}, content_type="application/json")
    assert response.status_code == 400
    response = client.post(url, payload, content_type="application/json")
    assert response.status_code == 201
    item = m.PlanningImprovement.objects.get(pk=response.json()["id"])
    assert item.task.assignee == manager and item.task.status != TaskStatus.DONE
    # Verification waits for its task: a finished unrelated one cannot replace it.
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    done = create_task(actor=manager, title="Unrelated chore", assignee=manager, unit=action.execution_unit)
    transition_task(actor=manager, task=done, action="start")
    transition_task(actor=manager, task=done, action="done")
    response = client.patch(
        reverse("planningimprovement-detail", args=[item.pk]),
        {"task": str(done.pk)},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "The improvement cannot change task." in response.content.decode()
    item.refresh_from_db()
    assert item.task_id != done.pk
    # Nor can a new owner take over the previous owner's task.
    response = client.patch(
        reverse("planningimprovement-detail", args=[item.pk]),
        {"owner": approver.pk},
        content_type="application/json",
    )
    assert response.status_code == 400
    item.refresh_from_db()
    assert item.owner == manager


def test_verify_improvement_succeeds_when_owner_is_later_deactivated(
    planning_case, catalog_factory, user_factory
):
    from core.models import Role
    from work.services import transition_task

    manager, approver, revision, action, *_ = commitment_case(planning_case, catalog_factory)
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Weak",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Fix",
        updated_by=manager,
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=action.execution_unit)
    item = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Verify resilient owner deactivation",
        owner=owner,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    transition_task(actor=owner, task=item.task, action="start")
    transition_task(actor=owner, task=item.task, action="done")
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")

    # Deactivating the improvement owner later must not block verification.
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    verified = pdca.verify_improvement(
        actor=manager,
        improvement=item,
        verification="Confirmed fixed after owner left.",
    )
    assert verified.completed_at is not None

    # Assigning an inactive owner on creation still fails validation.
    with pytest.raises(ValidationError, match="active guardian"):
        m.PlanningImprovement(
            review=review,
            description="Blocked inactive owner",
            owner=owner,
            due_date=timezone.localdate() + timedelta(days=10),
        ).full_clean()
