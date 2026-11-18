from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    ComplianceProgram,
    ControlException,
    ControlTest,
    EvidenceArtifact,
)
from compliance.models import TestExecution as ControlTestExecution
from compliance.services.dashboard import effective_control_rows
from compliance.services.programs import (
    add_normative_requirement,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, Notification, Role, RoleAssignment
from governance import models as m
from governance.services import pdca
from governance.services.guiding_documents import approve_revision, revoke_revision, submit_revision
from governance.services.oversight import complete_continuity_exercise
from governance.services.risks import (
    assess_risk,
    record_risk_snapshot,
    risk_control_posture,
    set_risk_controls,
)
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.client import without_analysis, without_analysis_html
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.grc_integration import activate as activate
from tests.support.grc_integration import finding_case as _fixture_finding_case
from tests.support.grc_integration import local_baseline as _fixture_local_baseline
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk as create_risk

finding_case = _fixture_finding_case

local_baseline = _fixture_local_baseline

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("classification", ["MCR", "DSR"])
def test_exception_cannot_suspend_mcr_including_legacy_approval(local_baseline, user_factory, classification):
    manager, baseline, item = local_baseline
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=reviewer, role=Role.COMPLIANCE_MANAGER, unit=None)
    if classification == "MCR":
        document = m.GuidingDocument.objects.create(code="LAW", kind="LAW", owner=manager)
        revision = _draft_revision(document, baseline.release, item.control, manager, title="Obligation")
        submit_revision(revision, manager, reviewer)
        approve_revision(revision, reviewer)
        revision.refresh_from_db()
        add_normative_requirement(baseline, revision, classification="MCR")
    activate(baseline, manager)
    item.refresh_from_db()
    exception = ControlException(
        program_control=item,
        justification="Alternative implementation",
        compensating_controls="Manual verification",
        requested_by=manager,
        valid_until=timezone.localdate() + timedelta(days=30),
    )
    if classification == "MCR":
        with pytest.raises(ValidationError, match="MCR"):
            exception.full_clean()
        exception.save()  # Reconstruct a request made before the new validation.
        with pytest.raises(ValidationError, match="MCR"):
            decide_exception(exception, reviewer, approve=True)
        ControlException.objects.filter(pk=exception.pk).update(status="APPROVED")
        exception.refresh_from_db()
        assert not exception.effective
        assert effective_control_rows([baseline.program])[0]["exception"] is None
        prepare_procedures(baseline.program)
        campaign = start_campaign(
            program=baseline.program,
            name="Mandatory MCR",
            starts_on=timezone.localdate(),
            due_date=timezone.localdate() + timedelta(days=5),
            actor=manager,
        )
        assert campaign.assessments.get().program_control_id == item.pk
    else:
        exception.full_clean()
        exception.save()
        decide_exception(exception, reviewer, approve=True)
        exception.refresh_from_db()
        assert exception.effective
        with pytest.raises(ValidationError, match="No local control"):
            prepare_procedures(baseline.program)
            start_campaign(
                program=baseline.program,
                name="DSR",
                starts_on=timezone.localdate(),
                due_date=timezone.localdate() + timedelta(days=5),
                actor=manager,
            )


@pytest.mark.parametrize("kind", ["LAW", "REGULATION", "CONTRACTUAL"])
def test_external_requirement_cannot_be_discretionary(local_baseline, user_factory, kind):
    manager, baseline, item = local_baseline
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    document = m.GuidingDocument.objects.create(code=kind, kind=kind, owner=manager)
    revision = _draft_revision(
        document, baseline.release, item.control, manager, title="Applicable obligation"
    )
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)
    revision.refresh_from_db()
    with pytest.raises(ValidationError, match="MCR"):
        add_normative_requirement(baseline, revision, classification="DSR")
    assert not baseline.requirements.exists()
    add_normative_requirement(baseline, revision, classification="MCR")
    assert baseline.controls.get().classification == "MCR"


def test_guiding_document_approval_and_revocation_notify_baseline_reviewers(local_baseline, user_factory):
    manager, baseline, item = local_baseline
    doc_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    compliance_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=baseline.program.unit)
    document = m.GuidingDocument.objects.create(code="POL-G1", kind="POLICY", owner=manager)
    first = _draft_revision(document, baseline.release, item.control, manager, title="Original policy")
    submit_revision(first, manager, doc_reviewer)
    approve_revision(first, doc_reviewer)
    first.refresh_from_db()
    add_normative_requirement(baseline, first, classification="MCR")

    second = _draft_revision(
        document, baseline.release, item.control, manager, number=2, title="Revised policy"
    )
    submit_revision(second, manager, doc_reviewer)
    approve_revision(second, doc_reviewer)

    approved_key = f"guiding-baseline:{second.pk}:approved:{compliance_reviewer.pk}"
    approved_notification = Notification.objects.get(dedup_key=approved_key)
    assert approved_notification.recipient == compliance_reviewer
    assert approved_notification.link == reverse("compliance:baseline-detail", kwargs={"pk": baseline.pk})
    assert not Notification.objects.filter(
        recipient=doc_reviewer, dedup_key__startswith=f"guiding-baseline:{second.pk}:"
    ).exists()

    revoke_revision(second, manager, reason="Superseded by a new regulatory guideline.")

    revoked_key = f"guiding-baseline:{second.pk}:revoked:{compliance_reviewer.pk}"
    revoked_notification = Notification.objects.get(dedup_key=revoked_key)
    assert revoked_notification.recipient == compliance_reviewer
    assert "revoked" in revoked_notification.message.lower()


def test_guiding_document_approval_notifies_each_reviewer_with_their_own_baseline(
    local_baseline, other_unit, user_factory
):
    manager, baseline_a, item_a = local_baseline
    program_b = ComplianceProgram.objects.create(code="LOCAL-B", name="Local B", unit=other_unit)
    baseline_b, item_b = configured_baseline(program_b, baseline_a.release, item_a.control, manager)

    doc_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer_a = user_factory(role=Role.COMPLIANCE_MANAGER, unit=baseline_a.program.unit)
    reviewer_b = user_factory(role=Role.COMPLIANCE_MANAGER, unit=other_unit)
    global_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)

    document = m.GuidingDocument.objects.create(code="POL-G1-GLOBAL", kind="POLICY", owner=manager)
    first = _draft_revision(document, baseline_a.release, item_a.control, manager, title="Global policy")
    submit_revision(first, manager, doc_reviewer)
    approve_revision(first, doc_reviewer)
    first.refresh_from_db()
    add_normative_requirement(baseline_a, first, classification="MCR")
    add_normative_requirement(baseline_b, first, classification="MCR")

    second = _draft_revision(
        document, baseline_a.release, item_a.control, manager, number=2, title="Revised global policy"
    )
    submit_revision(second, manager, doc_reviewer)
    approve_revision(second, doc_reviewer)

    notification_a = Notification.objects.get(
        dedup_key=f"guiding-baseline:{second.pk}:approved:{reviewer_a.pk}"
    )
    assert notification_a.link == reverse("compliance:baseline-detail", kwargs={"pk": baseline_a.pk})

    notification_b = Notification.objects.get(
        dedup_key=f"guiding-baseline:{second.pk}:approved:{reviewer_b.pk}"
    )
    assert notification_b.link == reverse("compliance:baseline-detail", kwargs={"pk": baseline_b.pk})

    assert (
        Notification.objects.filter(
            recipient=global_reviewer,
            dedup_key__startswith=f"guiding-baseline:{second.pk}:approved:",
        ).count()
        == 1
    )


@pytest.mark.parametrize("result", ["FAIL", "INCONCLUSIVE"])
def test_failed_tests_block_conformity_on_submission_and_approval(local_baseline, user_factory, result):
    manager, baseline, item = local_baseline
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    ControlTest.objects.create(
        program_control=item,
        name="Recovery",
        objective="Recover",
        procedure="Execute",
        expected_result="Success",
    )
    activate(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Tests",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    run = assessment.test_runs.get()
    # Include legacy inconclusive records, which may still exist in historical data.
    type(run).objects.filter(pk=run.pk).update(result=result)
    assessment.result = "CONFORMS"
    assessment.actual_maturity = 3
    assessment.save()
    EvidenceArtifact.objects.create(
        program=baseline.program,
        assessment=assessment,
        kind="LINK",
        title="Report",
        url="https://example.org/report",
        uploaded_by=manager,
    )
    rejection = (
        "All completed tests must have passed for a compliant result."
        if result == "FAIL"
        else "Select Pass or Fail for all tests before submitting."
    )
    previous_state = assessment.state
    with pytest.raises(ValidationError) as refused:
        submit_assessment(assessment, manager)
    assert rejection in refused.value.messages
    assessment.refresh_from_db()
    assert assessment.state == previous_state
    run.result = "PASS"
    run.save()
    assessment = submit_assessment(assessment, manager)
    ControlTestExecution.objects.filter(pk=run.pk).update(result=result)  # Legacy inconsistent submission.
    previous_state = assessment.state
    with pytest.raises(ValidationError) as refused:
        approve_assessment(assessment, reviewer)
    assert rejection in refused.value.messages
    assessment.refresh_from_db()
    assert assessment.state == previous_state
    ControlTestExecution.objects.filter(pk=run.pk).update(result="PASS")
    approve_assessment(assessment, reviewer)
    assert effective_control_rows([baseline.program])[0]["result"] == "CONFORMS"


@pytest.mark.parametrize("score,days", [(25, 40), (12, 40), (6, 0), (6, -1)])
def test_invalid_risk_acceptance_rolls_back(unit, user_factory, score, days):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    probability, impact = {25: (5, 5), 12: (3, 4), 6: (2, 3)}[score]
    with pytest.raises(ValidationError):
        assess_risk(
            risk,
            owner,
            response="ACCEPT",
            residual_probability=probability,
            residual_impact=impact,
            rationale="Owner decision",
            accepted_until=timezone.localdate() + timedelta(days=days),
        )
    risk.refresh_from_db()
    assert risk.response == "MITIGATE"
    assert not risk.assessments.exists()


def test_acceptance_expires_and_cannot_be_reused(unit, user_factory, monkeypatch):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner, response="ACCEPT")
    today = timezone.localdate()
    record_risk_snapshot(
        risk,
        owner,
        rationale="Within tolerance",
        accepted_until=today + timedelta(days=40),
    )
    assert risk.acceptance_valid
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=41))
    assert not risk.acceptance_valid
    assert risk.review_overdue
    with pytest.raises(ValidationError, match="future"):
        record_risk_snapshot(risk, owner, rationale="Still within tolerance")


def test_baseline_reconciles_risk_links_and_flags_removed_controls(local_baseline, unit, catalog_factory):
    manager, baseline, item = local_baseline
    activate(baseline, manager)
    risk = create_risk(unit, manager)
    set_risk_controls(risk, manager, [item])
    new, _ = create_next_baseline(
        baseline.program, baseline.release, manager, parent_revision=baseline.parent_revision
    )
    activate(new, manager)
    risk.refresh_from_db()
    assert risk.program_controls.get().baseline_id == new.pk
    assert AuditEvent.objects.filter(action="RISK_CONTROL_RECONCILED", object_id=str(risk.pk)).exists()
    # A later release removes the old control and introduces a different one.
    release, control, _ = catalog_factory(control_code="GOV-02")
    parent, warnings = create_next_baseline(baseline.parent_revision.program, release, manager)
    assert any("withdrawn" in warning for warning in warnings)
    BaselineDirectControl.objects.create(baseline=parent, control=control, rationale="New scope")
    rebuild_baseline_controls(parent)
    replacement = parent.controls.get()
    replacement.owner = manager
    replacement.target_maturity = 3
    replacement.save()
    activate(parent, manager)
    latest, _ = create_next_baseline(baseline.program, release, manager, parent_revision=parent)
    replacement = latest.controls.get()
    replacement.owner = manager
    replacement.save()
    activate(latest, manager)
    posture = risk_control_posture(risk)
    assert posture["retired_count"] == 1
    assert posture["untested_count"] == 0
    assert [row["result"] for row in posture["controls"]].count("RETIRED") == 1
    reassess = Notification.objects.get(recipient=risk.owner, title=f"Re-assess risk {risk.code}")
    assert reassess.about == f"governance.governancerisk:{risk.pk}" and reassess.read_at is None
    # The owner's new assessment answers the request.
    record_risk_snapshot(risk, risk.owner, rationale="Treatment reviewed against the new baseline.")
    reassess.refresh_from_db()
    assert reassess.read_at is not None


def test_planning_requires_material_risk_in_central_register(planning_case, unit):
    manager, _, _, _, _, revision, _ = planning_case
    planned = m.PlanningRisk.objects.get(plan_revision=revision)
    planned.risk_register_justification = ""
    planned.save()
    assert any("justify" in error for error in pdca.planning_issues(revision))
    planned.risk_register_justification = "Follow-up limited to the schedule"
    planned.save()
    assert not pdca.planning_issues(revision)
    planned.probability = planned.impact = 5
    planned.save()
    assert any("material" in error for error in pdca.planning_issues(revision))
    planned.linked_risk = create_risk(unit, manager)
    planned.save()
    assert not pdca.planning_issues(revision)


def test_continuity_rejects_success_when_recovery_target_failed(unit, user_factory, client):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = m.Service.objects.create(
        name="Service",
        description="Critical service",
        service_type="TECHNICAL",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = m.ContinuityPlan.objects.create(
        code="REC",
        title="Recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=m.ReferenceValue.objects.get(kind=m.ReferenceValueKind.CONTINUITY_STRATEGY, code="RESTORE"),
        activation_criteria="Failure",
        recovery_procedure="Restore",
        communication_plan="Notify the team",
        next_review=timezone.localdate() + timedelta(days=30),
    )
    plan_execution(continuity=plan)
    exercise = m.ContinuityExercise.objects.create(
        plan=plan,
        scheduled_for=timezone.localdate(),
        led_by=owner,
        exercise_type=m.ReferenceValue.objects.get(kind=m.ReferenceValueKind.EXERCISE_TYPE, code="TECHNICAL"),
    )
    # A draft plan is not exercised: neither planned nor carried out.
    with pytest.raises(ValidationError, match="approved continuity plan"):
        complete_continuity_exercise(exercise, owner, outcome="SUCCESS", occurred_on=timezone.localdate())
    client.force_login(owner)
    assert client.get(reverse("management:continuity-exercise-create", args=[plan.pk])).status_code == 403
    m.ContinuityPlan.objects.filter(pk=plan.pk).update(status=m.ContinuityPlanStatus.APPROVED)
    exercise.refresh_from_db()
    assert client.get(reverse("management:continuity-exercise-create", args=[plan.pk])).status_code == 200
    with pytest.raises(ValidationError, match="RTO/RPO"):
        complete_continuity_exercise(
            exercise,
            owner,
            outcome="SUCCESS",
            occurred_on=timezone.localdate(),
            achieved_rto_hours=5,
            achieved_rpo_hours=1,
        )
    exercise.refresh_from_db()
    assert exercise.outcome == "PLANNED"
    complete_continuity_exercise(
        exercise,
        owner,
        outcome="PARTIAL",
        occurred_on=timezone.localdate(),
        achieved_rto_hours=5,
        achieved_rpo_hours=1,
    )
    # Existing inconsistent results also require a PDCA deviation decision.
    m.ContinuityExercise.objects.filter(pk=exercise.pk).update(outcome="SUCCESS")
    commitment = plan.planning_commitments.get()
    period = m.PlanningMonitoringPeriod.objects.create(
        plan_revision=commitment.plan_revision,
        period_start=timezone.localdate(),
        period_end=timezone.localdate() + timedelta(days=30),
        due_date=timezone.localdate() + timedelta(days=35),
    )
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=commitment.action,
        analysis="Exercise evaluated",
        disposition="KEEP",
        rationale="Monitor",
        updated_by=owner,
    )
    with pytest.raises(ValidationError, match="unsatisfactory results"):
        pdca.validate_monitoring(period)
    review.has_deviation = True
    review.save()
    pdca.validate_monitoring(period)


def test_monitoring_can_register_newly_material_risk(planning_case, unit):
    from tests.support.pdca import approve

    manager, approver, _, _, _, revision, _ = planning_case
    approve(revision, manager, approver)
    today = timezone.localdate()
    period = revision.monitoring_periods.get(period_start__lte=today, period_end__gte=today)
    planned = m.PlanningRisk.objects.get(plan_revision=revision)
    update = m.PlanningRiskUpdate.objects.create(
        period=period,
        risk=planned,
        status="OPEN",
        probability=5,
        impact=5,
        narrative="Worsening during execution",
        updated_by=manager,
    )
    with pytest.raises(ValidationError, match="central (risk )?record"):
        pdca.validate_monitoring(period)
    update.linked_risk = create_risk(unit, manager)
    update.save()
    pdca.validate_monitoring(period)
    assert pdca.require_risk(update.linked_risk).pk == planned.action_id
    planned.refresh_from_db()
    assert planned.linked_risk_id is None  # The approved definition remains intact.


def test_risk_owner_must_be_able_to_update_risks_in_the_unit(unit, user_factory):
    from governance.services.risks import eligible_risk_owners, validate_risk_owner

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    eligible = eligible_risk_owners(unit.pk)
    assert manager in eligible and reader not in eligible
    validate_risk_owner(manager, unit.pk)
    with pytest.raises(ValidationError):
        validate_risk_owner(reader, unit.pk)


def test_risk_scheduler_escalates_and_alerts_expired_acceptance_once_per_situation(
    unit, user_factory, monkeypatch
):
    from core.models import BackgroundJob
    from core.scheduler import schedule_periodic_jobs
    from governance.services.risks import schedule_risk_reviews

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    institutional = user_factory(role=Role.GOVERNANCE_MANAGER)
    risk = create_risk(unit, owner, response="ACCEPT")
    history = record_risk_snapshot(
        risk,
        owner,
        rationale="Within tolerance",
        accepted_until=timezone.localdate() + timedelta(days=40),
    )
    m.GovernanceRiskAssessment.objects.filter(pk=history.pk).update(
        accepted_until=timezone.localdate() - timedelta(days=1)
    )
    schedule_periodic_jobs()
    assert BackgroundJob.objects.filter(job_type="risk.schedule_reviews").exists()
    schedule_risk_reviews()
    schedule_risk_reviews()
    today = timezone.localdate()
    monkeypatch.setattr(timezone, "localdate", lambda: today + timedelta(days=1))
    schedule_risk_reviews()  # The situation persists on the next day: no new notice.
    assert Notification.objects.filter(recipient=owner, dedup_key__startswith="risk-review:").count() == 1
    assert not Notification.objects.filter(
        recipient=institutional, dedup_key__startswith="risk-review:"
    ).exists()
    m.GovernanceRisk.objects.filter(pk=risk.pk).update(residual_probability=5, residual_impact=5)
    schedule_risk_reviews()
    assert (
        Notification.objects.filter(recipient=institutional, dedup_key__startswith="risk-review:").count()
        == 1
    )


def test_finding_requires_risk_link_and_notifies_risk_owner(finding_case, unit, user_factory, client):
    from django.urls import reverse

    from compliance.services.findings import set_finding_risks

    finding, manager, reviewer = finding_case
    risk_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, risk_owner)
    client.force_login(reviewer)
    response = client.post(
        reverse("compliance:finding-link-risks", args=[finding.pk]),
        {
            "no_link_justification": "Waive registration",
        },
    )
    assert response.status_code == 302
    assert not finding.risks.exists()
    set_finding_risks(finding, reviewer, [risk])
    set_finding_risks(finding, reviewer, [risk])
    risk.refresh_from_db()
    assert risk.status == "OPEN"
    assert risk.residual_score == 6
    assert not risk.assessments.exists()
    assert risk_control_posture(risk)["finding_count"] == 1
    assert (
        Notification.objects.filter(
            recipient=risk_owner,
            dedup_key=f"compliance-finding-risk:{finding.pk}:{risk.pk}",
            link=reverse("management:risk-detail", args=[risk.pk]),
        ).count()
        == 1
    )
    assert (
        AuditEvent.objects.filter(
            action="COMPLIANCE_FINDING_RISKS_LINKED",
            object_id=str(finding.pk),
        ).count()
        == 1
    )
    with pytest.raises(ValidationError, match="central (risk )?record"):
        set_finding_risks(finding, reviewer, [])
    # A request to the owner, answered by their next assessment of the risk (R4-XCUT-04).
    notice = Notification.objects.get(dedup_key=f"compliance-finding-risk:{finding.pk}:{risk.pk}")
    assert notice.severity == "ACTION" and notice.read_at is None
    from governance.services.risks import assess_risk

    assess_risk(risk, risk_owner, rationale="Exposure of the finding evaluated.")
    notice.refresh_from_db()
    assert notice.read_at is not None


def test_create_risk_from_finding_links_origin_and_preserves_existing_links(finding_case, unit, client):
    from django.urls import reverse

    from compliance.services.findings import set_finding_risks
    from tests.support.risk_governance import risk_payload

    finding, manager, _ = finding_case
    existing = create_risk(unit, manager)
    set_finding_risks(finding, manager, [existing])
    client.force_login(manager)
    url = reverse("management:risk-create") + f"?finding={finding.pk}"
    response = client.get(url)
    assert response.context["form"].initial["title"] == finding.display_title
    assert "the link will be registered" in without_analysis_html(response.content.decode())
    response = client.post(url, risk_payload(unit=str(unit.pk), owner=str(manager.pk)))
    assert response.status_code == 302
    risk = m.GovernanceRisk.objects.get(code="R-WEB")
    assert set(finding.risks.values_list("pk", flat=True)) == {existing.pk, risk.pk}
    assert risk.assessments.count() == 1
    assert without_analysis(response.url) == reverse("management:risk-detail", args=[risk.pk])
    response = client.get(response.url)
    assert list(response.context["source_findings"]) == [finding]
    assert reverse("compliance:finding-detail", args=[finding.pk]) in without_analysis_html(
        response.content.decode()
    )


def test_create_risk_from_finding_rolls_back_when_link_fails(finding_case, unit, client, monkeypatch):
    from django.urls import reverse

    from tests.support.risk_governance import risk_payload

    finding, manager, _ = finding_case
    client.force_login(manager)

    def fail_link(*args, **kwargs):
        raise ValidationError("Finding finalized during registration.")

    monkeypatch.setattr("governance.management_views.risks.set_finding_risks", fail_link)
    response = client.post(
        reverse("management:risk-create") + f"?finding={finding.pk}",
        risk_payload(unit=str(unit.pk), owner=str(manager.pk)),
    )
    assert response.status_code == 200
    assert "Finding finalized" in without_analysis_html(response.content.decode())
    assert not m.GovernanceRisk.objects.filter(code="R-WEB").exists()
    assert not m.GovernanceRiskAssessment.objects.filter(risk__code="R-WEB").exists()
    assert not finding.risks.exists()


def test_finding_risk_handoff_enforces_permissions_and_scope(finding_case, unit, client, user_factory):
    from django.urls import reverse

    from compliance.services.findings import set_finding_risks
    from core.models import OrganizationUnit
    from tests.support.risk_governance import risk_payload

    finding, manager, reviewer = finding_case
    other_unit = OrganizationUnit.objects.create(code="OUTSIDE", name="Other unit")
    other_risk = create_risk(other_unit, manager)
    from core.models import RoleAssignment

    RoleAssignment.objects.filter(user=manager).update(unit=unit)
    with pytest.raises(ValidationError, match="scope"):
        set_finding_risks(finding, manager, [other_risk])
    client.force_login(manager)
    response = client.post(
        reverse("management:risk-create") + f"?finding={finding.pk}",
        risk_payload(unit=str(other_unit.pk), owner=str(manager.pk)),
    )
    assert response.status_code == 200
    assert "unit" in response.context["form"].errors
    assert not m.GovernanceRisk.objects.filter(code="R-WEB").exists()
    response = client.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {
            "risks": [str(other_risk.pk)],
            "severity": "LOW",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    finding.refresh_from_db()
    assert finding.severity == "HIGH"
    assert not finding.risks.exists()
    # Compliance reviewers can link existing risks but cannot operate risk management.
    client.force_login(reviewer)
    assert client.get(reverse("management:risk-create") + f"?finding={finding.pk}").status_code == 403
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert client.get(reverse("management:risk-create") + f"?finding={finding.pk}").status_code == 404


def test_finding_risk_api_rejects_exemption_and_unlinking(finding_case, unit, client):
    finding, manager, _ = finding_case
    risk = create_risk(unit, manager)
    client.force_login(manager)
    url = f"/api/v1/management/compliance/findings/{finding.pk}/"
    response = client.patch(
        url,
        {
            "risk_disposition": "NOT_APPLICABLE",
            "risk_justification": "No additional risk",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    response = client.patch(url, {"risks": [str(risk.pk)]}, content_type="application/json")
    assert response.status_code == 200
    assert response.json()["risk_disposition"] == "LINKED"
    response = client.patch(
        url, {"risks": [], "risk_disposition": "PENDING"}, content_type="application/json"
    )
    assert response.status_code == 400
    finding.refresh_from_db()
    assert finding.risk_disposition == "LINKED"
    assert list(finding.risks.all()) == [risk]


def test_accepting_risk_does_not_resolve_finding_or_change_conformity(finding_case, unit):
    from compliance.services.findings import set_finding_risks

    finding, manager, _ = finding_case
    risk = create_risk(unit, manager)
    set_finding_risks(finding, manager, [risk])
    assess_risk(
        risk,
        manager,
        response="ACCEPT",
        rationale="Exposure within tolerance",
        accepted_until=timezone.localdate() + timedelta(days=40),
    )
    finding.refresh_from_db()
    finding.assessment.refresh_from_db()
    assert not hasattr(finding, "status")
    assert finding.assessment.result == "NONCONFORMING"
    assert finding.assessment.state == AssessmentState.APPROVED


def test_finding_has_no_completion_workflow(finding_case, client):
    from django.urls import reverse

    finding, manager, _ = finding_case
    client.force_login(manager)
    url = f"/api/v1/management/compliance/findings/{finding.pk}/"
    response = client.get(url)
    assert response.status_code == 200
    # Only the follow-up status derived from the tracking rules: read-only, no completion cycle.
    assert response.json()["status"] in {"OPEN", "AWAITING_RESPONSE", "OVERDUE", "CLOSED"}
    assert "completed_at" not in response.json()
    for endpoint in (
        "start",
        "submeter_conclusao",
        "validar_conclusao",
        "encerrar_externamente",
        "reabrir",
    ):
        assert client.post(url + endpoint + "/", {}).status_code == 404
    assert (
        client.patch(url, {"status": "CONCLUIDO_INTERNAMENTE"}, content_type="application/json").status_code
        == 400
    )
    page = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert page.status_code == 200
    assert f"/findings/{finding.pk}/move/" not in without_analysis_html(page.content.decode())
    assert reverse("compliance:assessment-detail", args=[finding.assessment_id]) in without_analysis_html(
        page.content.decode()
    )


def test_new_evaluation_preserves_previous_finding(finding_case, unit):
    from compliance.models import CampaignStatus, ComplianceFinding, ConformityResult
    from compliance.services.evidence import create_evidence
    from compliance.services.findings import set_finding_risks

    finding, manager, reviewer = finding_case
    original = finding.assessment
    risk = create_risk(unit, manager)
    set_finding_risks(finding, manager, [risk])
    prepare_procedures(finding.program)
    campaign = start_campaign(
        program=finding.program,
        name="New cycle",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.justification = "Control reassessed in this cycle."
    assessment.save()
    create_evidence(
        actor=manager,
        program=finding.program,
        assessment=assessment,
        title="New cycle evidence",
        upload=evidence_file("https://example.org/new-assessment"),
    )
    run = assessment.test_runs.get()
    run.result = "PASS"
    run.save()
    submit_assessment(assessment, manager)
    approve_assessment(assessment, reviewer)
    campaign.refresh_from_db()
    original.refresh_from_db()
    finding.refresh_from_db()
    assert campaign.status == CampaignStatus.COMPLETED
    assert original.result == ConformityResult.NONCONFORMING
    assert finding.assessment_id == original.pk
    assert list(finding.risks.all()) == [risk]
    assert ComplianceFinding.objects.filter(program=finding.program).count() == 1
    assert effective_control_rows([finding.program])[0]["assessment"].pk == assessment.pk
    risk.refresh_from_db()
    assert risk.status == "OPEN"


def test_audit_closes_after_responses_without_closing_findings(finding_case, tmp_path, settings):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from compliance.models import ExternalAuditEngagement, ExternalAuditEngagementStatus
    from compliance.services.diligences import close_external_audit_engagement
    from compliance.services.findings import (
        create_external_audit_report,
        create_external_finding,
        review_finding_response,
        send_finding_response,
        submit_finding_response,
    )

    settings.MEDIA_ROOT = tmp_path
    internal_finding, manager, reviewer = finding_case
    today = timezone.localdate()
    engagement = ExternalAuditEngagement.objects.create(
        program=internal_finding.program,
        reference="AUD-RECORD",
        title="Audit",
        audit_firm="Audit firm",
        scope="Controls",
        starts_on=today,
        registered_by=reviewer,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="REL-RECORD",
        title="Report",
        issued_on=today,
        received_on=today,
        response_due_date=today,
        upload=SimpleUploadedFile("report.txt", b"Audit finding", content_type="text/plain"),
    )
    finding = create_external_finding(
        report=report,
        actor=reviewer,
        reference="ACH-RECORD",
        title="Observation",
        description="Deviation",
        owner=manager,
    )
    with pytest.raises(ValidationError, match="formal responses"):
        close_external_audit_engagement(engagement, reviewer)
    response = submit_finding_response(finding, manager, response_text="Risk forwarded for assessment.")
    review_finding_response(response, reviewer, approve=True)
    send_finding_response(response, reviewer, delivery_reference="PROTOCOLO-RECORD")
    close_external_audit_engagement(engagement, reviewer)
    engagement.refresh_from_db()
    finding.refresh_from_db()
    assert engagement.status == ExternalAuditEngagementStatus.CLOSED
    assert finding.title == "Observation"
    assert finding.legacy_workflow == {}
    assert not hasattr(finding, "status")


def test_archived_workflow_cannot_change_or_block_risk_links(finding_case, unit):
    from compliance.models import ComplianceFinding
    from compliance.services.findings import set_finding_risks

    finding, manager, _ = finding_case
    history = {"status": "CONCLUIDO_INTERNAMENTE", "completion_notes": "Historical validation"}
    ComplianceFinding.objects.filter(pk=finding.pk).update(legacy_workflow=history)
    risk = create_risk(unit, manager)
    set_finding_risks(finding, manager, [risk])
    finding.refresh_from_db()
    assert finding.legacy_workflow == history
    assert list(finding.risks.all()) == [risk]
    finding.legacy_workflow = {}
    with pytest.raises(ValidationError, match="history.*unchangeable"):
        finding.save()


def test_finding_api_owner_change_notifies_the_new_owner(finding_case, unit, user_factory, client):
    finding, manager, _ = finding_case
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {"owner": owner.pk},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert Notification.objects.filter(
        recipient=owner, dedup_key__startswith=f"compliance-finding-reassigned:{finding.pk}:"
    ).exists()
    assert AuditEvent.objects.filter(
        action="WORKFLOW_REASSIGN", object_id=str(finding.pk), metadata__to=owner.pk
    ).exists()


@pytest.mark.locale("pt-br")
def test_assessment_finding_title_renders_in_the_readers_language(finding_case, client):
    finding, manager, _ = finding_case
    code = finding.assessment.program_control.control.code
    # Stored as the approver (English) saw it: the stored text is only the search key.
    type(finding).objects.filter(pk=finding.pk).update(title=f"{code} — Not conforming")
    expected = f"{code} — Não conforme · Compliance assessment"
    client.force_login(manager)
    listing = client.get(reverse("compliance:finding-list")).content.decode()
    detail = client.get(reverse("compliance:finding-detail", args=[finding.pk])).content.decode()
    assert expected in listing and expected in detail
    assert "Not conforming" not in listing and "Not conforming" not in detail
    assert (
        expected in client.get(reverse("compliance:finding-disposition", args=[finding.pk])).content.decode()
    )
    from governance.services.global_search import _findings

    assert _findings(manager, code)[0][0] == expected
    reassess = client.get(reverse("compliance:finding-reassess", args=[finding.pk])).content.decode()
    assert expected in reassess
    from compliance.services.dispositions import create_pending
    from core.models import Notification

    create_pending(finding, manager)
    notice = Notification.objects.get(dedup_key=f"finding-disposition:{finding.pk}")
    assert notice.display_message == expected
    from governance.services.responsibilities import collect_open_responsibilities

    type(finding).objects.filter(pk=finding.pk).update(owner=manager)
    tasks = collect_open_responsibilities(manager, raw_domain="conformidade")["tasks"]
    assert any(expected in str(task["title"]) for task in tasks)


def test_findings_on_the_same_control_differ_by_campaign(finding_case):
    from compliance.models import ComplianceFinding, ConformityResult

    first, manager, _ = finding_case
    prepare_procedures(first.program)
    campaign = start_campaign(
        program=first.program,
        name="Second cycle",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.save()
    second = ComplianceFinding.objects.create(
        assessment=assessment, program=first.program, title=first.title, description="Again"
    )
    assert first.display_title != second.display_title
    assert first.display_title.endswith("· Compliance assessment")
    assert second.display_title.endswith("· Second cycle")
