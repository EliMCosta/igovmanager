from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from compliance.forms import AssessmentReviewForm, ProgramControlForm
from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlTest,
    ExecutionMode,
    ExternalAuditEngagement,
    FindingResponse,
    FindingResponseStatus,
    FindingRetest,
    FindingSeverity,
)
from compliance.permissions import can_access_compliance, review_queue_assessments
from compliance.services.confirmation import confirm_correction
from compliance.services.dashboard import decision_sources, external_audit_followups
from compliance.services.diligences import create_external_audit_engagement
from compliance.services.dispositions import create_pending, refresh_pending
from compliance.services.evidence import create_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_finding_action,
    finding_next_action,
    link_finding_controls,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    sync_owner_task,
    transition_finding_action,
)
from compliance.services.followup import (
    finding_followup,
    pending_followup_q,
    reconcile_verification_tasks,
    with_followup,
)
from compliance.services.journey import assessment_guidance, control_readiness, finding_guidance
from compliance.services.procedures import approval_context
from compliance.services.procedures import test_snapshot as _test_snapshot
from compliance.services.programs import (
    _snapshot_hash,
    activate_baseline,
    baseline_readiness,
    create_next_baseline,
)
from compliance.services.reports import create_rta
from compliance.services.workflow import (
    approve_assessment,
    reassign_assessment_executor,
    reassign_assessment_reviewer,
    return_assessment,
    schedule_compliance_work,
    start_campaign,
    submit_assessment,
)
from core.holder_forms import holder_value
from core.holders import assign, holder_for, holder_label
from core.models import (
    AccessRole,
    Capability,
    CapabilityCode,
    Holder,
    JobPosition,
    JobPositionKind,
    Notification,
    Position,
    Role,
    RoleAssignment,
)
from core.permissions import action_capability_candidates
from core.positions import save_position
from governance.models import (
    GovernanceRisk,
    PlanningManagementCommitment,
    ReferenceValue,
    ReferenceValueKind,
    RiskResponse,
)
from governance.services.grc_work import close_stale
from tests.support.compliance import _passive_pdf_bytes, configured_baseline, evidence_file
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance_campaigns import running_campaign
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import approve_test, prepare_procedures
from work.models import Task, TaskStatus

catalog_factory = _fixture_catalog_factory
pytestmark = pytest.mark.django_db


def _setup_role_held_program(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    program = ComplianceProgram.objects.create(code="PARITY", name="Role Holder Parity", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    return release, control, manager, program, baseline, item


@pytest.mark.django_db
def test_followup_guidance_dispositions_responses_and_verification_tasks_for_role_held_findings(
    catalog_factory, user_factory, unit
):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    coord1 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="coord1")
    coord2 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="coord2")
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_u")
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="exec_u")
    role_owner = Holder.objects.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)

    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="Role Finding Campaign",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=manager,
        control_executors={item.pk: exec_u},
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD-2026-01",
        title="External Audit",
        audit_firm="Court",
        scope="Control scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="REL-01",
        title="Audit Report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("r1.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-ROLE-01",
        title="Role-held finding",
        description="Needs role handling",
        severity=FindingSeverity.HIGH,
        response_due_date=today + timedelta(days=5),
        remediation_due_date=today + timedelta(days=20),
    )
    assign(finding, "owner", holder=role_owner)
    finding.save()

    # B4: pending_followup_q & finding_followup recognize role-held owners.
    assert not with_followup(ComplianceFinding.objects.filter(pk=finding.pk)).filter(
        pending_followup_q()
    ).exists() or (finding_followup(finding)["owner"] == "assigned")
    assert finding_followup(finding)["owner"] == "assigned"

    # B6: finding_next_action & finding_guidance do not stall on step 1 ("Assign a person responsible...").
    next_info = finding_next_action(finding)
    assert next_info["step"] > 1
    guidance = finding_guidance(finding, coord1)
    assert guidance["step"] > 1

    # B7: dispositions.create_pending & refresh_pending manage disposition task for role-held finding.
    disposition = create_pending(finding, coord1)
    assert disposition.task_id is not None
    Task.objects.filter(pk=disposition.task_id).update(required_role=None, assignee=coord1)
    refresh_pending(finding)
    disposition.refresh_from_db()
    assert disposition.task_id is not None
    disposition.task.refresh_from_db()
    assert disposition.task.assignee_id is None
    assert disposition.task.required_role_id == Role.GOVERNANCE_MANAGER

    # Link risks, close action, link control, then verify B5 + NEW-1 verification tasks.
    risk_category = ReferenceValue.objects.create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="PARITY-CAT",
        label="Parity category",
    )
    risk = GovernanceRisk.objects.create(
        code="RSK-01",
        title="Exposed risk",
        description="Exposed risk description",
        category=risk_category,
        unit=unit,
        owner=coord1,
        probability=2,
        impact=2,
        residual_probability=1,
        residual_impact=1,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat risk.",
        next_review=today + timedelta(days=30),
    )
    finding.risks.add(risk)
    link_finding_controls(finding, coord1, [control])
    action = create_finding_action(
        finding=finding,
        actor=coord1,
        title="Fix issue",
        description="Remediate",
        owner=role_owner,
        due_date=today + timedelta(days=10),
    )
    disposition.decision = "KEEP"
    disposition.rationale = "Approved remediation"
    disposition.decided_by = coord1
    disposition.save()
    transition_finding_action(
        action,
        coord1,
        "COMPLETED",
        completion_notes="Fixed",
        evidence={"title": "Proof", "upload": evidence_file("proof")},
    )

    # B5: reconcile_verification_tasks creates verification task for role-held finding.
    reconcile_verification_tasks()
    task = Task.objects.get(
        source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction",
    )
    assert task.required_capability_id is not None

    # NEW-1a: returning correction routes task to owner_holder role + unit (clearing required_capability).
    confirm_correction(finding, reviewer, result="FAIL", notes="Still failing")
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.assignee_id is None
    assert task.assignee_holder_id is None
    assert task.required_role_id == Role.GOVERNANCE_MANAGER
    assert task.unit_id == unit.pk
    assert task.required_capability_id is None

    # NEW-1b: returning correction on position-held finding sets assignee_id without assignee_holder_id,
    # and survives position replacement, vacancy, and re-occupation cleanly.
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="POS1", name="Lead")
    seat = save_position(Position(unit=unit, career_position=career, occupant=coord2))
    pos_holder = holder_for(position=seat)
    assign(finding, "owner", holder=pos_holder)
    finding.save()
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.assignee_id == coord2.pk
    assert task.assignee_holder_id is None
    assert task.required_role_id is None
    assert task.required_capability_id is None

    # Position replacement: save_position updates finding.owner_id, reconcile_verification_tasks updates task.assignee_id.
    seat.occupant = coord1
    seat = save_position(seat)
    finding.refresh_from_db()
    assert finding.owner_id == coord1.pk
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.assignee_id == coord1.pk
    assert task.assignee_holder_id is None
    assert task.status == "TODO"

    # Position vacancy: save_position(seat) does NOT crash with IntegrityError, and reconcile closes task.
    seat.occupant = None
    seat = save_position(seat)
    finding.refresh_from_db()
    assert finding.owner_id is None
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.status == "DONE"

    # Position re-occupation: save_position restores finding.owner_id and reconcile reopens task cleanly.
    seat.occupant = coord2
    seat = save_position(seat)
    finding.refresh_from_db()
    assert finding.owner_id == coord2.pk
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.status == "TODO"
    assert task.assignee_id == coord2.pk
    assert task.assignee_holder_id is None

    # Restore role owner and test B8: send_finding_response notifies all role members.
    assign(finding, "owner", holder=role_owner)
    finding.save()
    Notification.objects.all().delete()
    resp = submit_finding_response(finding, coord1, response_text="Official answer.")
    review_finding_response(resp, reviewer, approve=True)
    send_finding_response(resp, reviewer, delivery_reference="PROTO-2026")
    notified_ids = set(
        Notification.objects.filter(
            dedup_key__startswith=f"compliance-finding-response-sent:{resp.pk}:"
        ).values_list("recipient_id", flat=True)
    )
    assert {manager.pk, coord1.pk, coord2.pk}.issubset(notified_ids)

    # B9: external_audit_followups & decision_sources handle role-held findings and assessments.
    # Create a second finding with no response sent to assert responsible label in external_audit_followups.
    finding2 = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-ROLE-02",
        title="Unsent response finding",
        description="Pending reply",
        severity=FindingSeverity.HIGH,
        response_due_date=today + timedelta(days=5),
    )
    assign(finding2, "owner", holder=role_owner)
    finding2.save()
    engagement_loaded = ExternalAuditEngagement.objects.prefetch_related(
        "diligences__deadline_extensions",
        "diligences__responses",
        "reports__findings__responses",
        "reports__findings__risks",
        "reports__findings__actions",
        "reports__findings__deadline_extensions",
        "reports__findings__owner_holder",
    ).get(pk=engagement.pk)
    followups = external_audit_followups(engagement_loaded)
    reply_rows = [
        row
        for row in followups
        if row["title"] == finding2.display_title and row["kind"] == "Response to the finding"
    ]
    assert reply_rows and reply_rows[0]["responsible"] == holder_label(finding2, "owner")

    # decision_sources excludes role-held findings from unassigned coordination rows.
    coord_rows = [
        fn(obj) for qs, _field, fn in decision_sources(coord1) if qs.model is ComplianceFinding for obj in qs
    ]
    assert not any(row["source_object_id"] == str(finding2.pk) for row in coord_rows)
    assert assessment.pk is not None
    assert FindingResponse.objects.filter(pk=resp.pk, status=FindingResponseStatus.SENT).exists()


@pytest.mark.django_db
def test_dashboard_assessment_row_and_create_rta_use_holder_label(catalog_factory, user_factory, unit):
    _release, _control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_rta")
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="exec_rta")
    role_exec = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)

    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program, name="RTA Role", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    )
    assessment = campaign.assessments.get()
    assign(assessment, "executor", holder=role_exec)
    assessment.save(update_fields=["executor", "executor_holder"])
    assessment.test_runs.update(result="PASS")
    assessment.result = "CONFORMS"
    assessment.actual_maturity = 3
    assessment.justification = "Verified by role."
    assessment.save()
    create_evidence(
        actor=exec_u,
        program=program,
        assessment=assessment,
        title="RTA Evidence",
        upload=evidence_file("rta-ok"),
    )
    submit_assessment(assessment, exec_u)

    # NEW-5: decision_sources assessment_row populates owner_label for role-held assessment.
    assessment_rows = [
        fn(obj) for qs, _field, fn in decision_sources(reviewer) if qs.model is type(assessment) for obj in qs
    ]
    assert assessment_rows
    assert assessment_rows[0]["owner"] is None
    assert assessment_rows[0]["owner_label"] == str(role_exec)

    # B10: create_rta populates Assessor with holder_label.
    approve_assessment(assessment, reviewer, notes="Good")
    assessment.refresh_from_db()
    rta = create_rta(assessment, reviewer)
    assert f"Assessor: {role_exec};" in rta.snapshot["recipients"]


@pytest.mark.django_db
def test_control_readiness_campaign_sod_and_review_queue_role_holder_parity(
    client, catalog_factory, user_factory, unit
):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    # Create a role without compliance.programs.execute (e.g., VIEWER) and assign as owner_holder directly.
    no_exec_role = AccessRole.objects.create(code="NO_EXEC", name="No Exec")
    no_exec_role.capabilities.add(*Capability.objects.filter(code__in={CapabilityCode.COMPLIANCE_VIEW}))
    no_exec_holder = Holder.objects.create(role=no_exec_role, unit=unit)
    item.owner = None
    item.owner_holder = no_exec_holder
    item.save_without_validation = False
    type(item).objects.filter(pk=item.pk).update(owner=None, owner_holder=no_exec_holder)
    item.refresh_from_db()

    # NEW-2: control_readiness checks role_grants for executor_holder & reviewer_holder.
    readiness = control_readiness(item)
    assert readiness["reason"] == "executor"

    # Now set valid role-held executor and matching role-held default reviewer.
    role_exec = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    role_mgr = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    # Also make a role with both execute & review capabilities to test identical holder collision.
    both_role = AccessRole.objects.create(code="BOTH_GRC", name="Both GRC")
    both_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve"),
            }
        )
    )
    both_holder = Holder.objects.create(role=both_role, unit=unit)
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="exec_sod")
    dual = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="dual_sod")
    RoleAssignment.objects.create(user=dual, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    pure_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="pure_rev")
    RoleAssignment.objects.create(user=exec_u, role=both_role, unit=unit)

    type(item).objects.filter(pk=item.pk).update(
        owner=None, owner_holder=role_exec, default_reviewer=None, default_reviewer_holder=role_mgr
    )
    item.refresh_from_db()
    from governance.models import PlanningManagementCommitment

    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    test = ControlTest.objects.create(
        program_control=item,
        name="Role Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor_holder=both_holder,
    )
    approve_test(test)
    # Match ControlTest.default_executor_holder == ProgramControl.default_reviewer_holder.
    type(item).objects.filter(pk=item.pk).update(default_reviewer_holder=both_holder)
    item.refresh_from_db()

    # NEW-3a: start_campaign skips colliding default_reviewer_holder instead of crashing.
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="Colliding Holders",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    )
    a1 = campaign.assessments.get()
    assert a1.executor_holder_id == both_holder.pk
    assert a1.reviewer_id is None and a1.reviewer_holder_id is None

    # NEW-3b: start_campaign rejects campaign reviewer who holds executor_holder's role.
    a1.state = AssessmentState.REMOVED
    a1.save()
    campaign.status = "CANCELLED"
    campaign.save()
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        start_campaign(
            program=program,
            name="Overlapping Reviewer",
            starts_on=today,
            due_date=today + timedelta(days=5),
            actor=manager,
            reviewer=exec_u,
        )

    # B11 + NEW-3c: schedule_compliance_work skips colliding/overlapping reviewer_holder.
    type(item).objects.filter(pk=item.pk).update(next_due=today, default_reviewer_holder=both_holder)
    ControlTest.objects.filter(pk=test.pk).update(default_executor_holder=role_exec)
    RoleAssignment.objects.create(user=exec_u, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    # Give role_exec to exec_u and check both_holder overlap: set default_reviewer_holder=both_holder
    # where exec_u holds both_role -> wait: executor is role_exec (role), reviewer_holder is both_holder (different role).
    # For direct B11 test, set default_reviewer_holder == role_exec (same holder via both_holder):
    ControlTest.objects.filter(pk=test.pk).update(default_executor_holder=both_holder)
    summary = schedule_compliance_work()
    assert summary["created"] == 1
    scheduled = program.campaigns.exclude(pk=campaign.pk).get().assessments.get()
    assert scheduled.executor_holder_id == both_holder.pk
    assert scheduled.reviewer_holder_id is None

    # R1-B7 + NEW-4: role-held executor SoD across review queue, detail, guidance, reassign, return, approve.
    ControlTest.objects.filter(pk=test.pk).update(default_executor_holder=role_exec)
    scheduled.executor = None
    scheduled.executor_holder = role_exec
    scheduled.save(update_fields=["executor", "executor_holder"])
    scheduled.test_runs.update(result="PASS")
    scheduled.result = "CONFORMS"
    scheduled.actual_maturity = 3
    scheduled.justification = "Executed by exec_u"
    scheduled.save()
    create_evidence(
        actor=exec_u,
        program=program,
        assessment=scheduled,
        title="Scheduled Evidence",
        upload=evidence_file("sched-ok"),
    )
    submit_assessment(scheduled, exec_u)
    scheduled.refresh_from_db()

    # dual holds both COMPLIANCE_EXECUTOR and COMPLIANCE_MANAGER in unit -> excluded from review queue & blocked.
    assert not review_queue_assessments(dual).filter(pk=scheduled.pk).exists()
    assert not assessment_guidance(scheduled, dual)["can_act"]
    client.force_login(dual)
    detail_resp = client.get(reverse("compliance:assessment-detail", args=[scheduled.pk]))
    assert detail_resp.status_code == 200
    assert detail_resp.context["can_review"] is False
    assert detail_resp.context["can_validate"] is False

    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_reviewer(scheduled, manager, dual, reason="Self-role overlap")
    with pytest.raises(ValidationError, match="The assessor may not review their own assessment."):
        return_assessment(scheduled, dual, notes="Returning own role's work")
    with pytest.raises(ValidationError, match="The assessor may not approve their own assessment."):
        approve_assessment(scheduled, dual, notes="Approving own role's work")

    # Assign a role_holder as reviewer that contains submitted_by (exec_u) -> blocked.
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_reviewer(scheduled, manager, both_holder, reason="Contains submitter")

    # pure_reviewer (not in role_exec) CAN see it in review queue and approve it.
    assert review_queue_assessments(pure_reviewer).filter(pk=scheduled.pk).exists()
    reassign_assessment_reviewer(scheduled, manager, pure_reviewer, reason="Independent reviewer")
    scheduled.refresh_from_db()
    assert scheduled.reviewer_id == pure_reviewer.pk
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_executor(scheduled, manager, pure_reviewer, reason="Would conflict")


@pytest.mark.django_db
def test_baseline_defaults_preview_and_campaign_create_preview_with_holders(
    client, catalog_factory, user_factory, unit
):
    _release, _control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    coord_holder = Holder.objects.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    exec_holder = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    rev_holder = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="exec_preview")
    user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_preview")

    client.force_login(manager)
    # R1-B1 / N1: baseline_apply_defaults preview with role holder must return 200 (not 500).
    preview_resp = client.post(
        reverse("compliance:baseline-defaults", args=[baseline.pk]),
        {"owner": f"role:{Role.GOVERNANCE_MANAGER}:{unit.pk}", "target_maturity": "3"},
    )
    assert preview_resp.status_code == 200
    assert "Confirm default RASCI and configuration" in preview_resp.content.decode()
    assert str(coord_holder) in preview_resp.content.decode()

    # Apply role holder owner & reviewer, then preview reversing back to manager to check old holder label.
    type(item).objects.filter(pk=item.pk).update(
        owner=None,
        owner_holder=exec_holder,
        default_reviewer=None,
        default_reviewer_holder=rev_holder,
    )
    reverse_resp = client.post(
        reverse("compliance:baseline-defaults", args=[baseline.pk]),
        {"owner": str(manager.pk), "target_maturity": "3"},
    )
    assert reverse_resp.status_code == 200
    assert "Confirm default RASCI and configuration" in reverse_resp.content.decode()
    assert str(exec_holder) in reverse_resp.content.decode()

    # B12: campaign_create preview displays role labels instead of "Not allocated" / "Campaign default / review pool".
    from governance.models import PlanningManagementCommitment

    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    create_page = client.get(reverse("compliance:campaign-create", args=[program.pk]))
    assert create_page.status_code == 200
    html = create_page.content.decode()
    assert str(exec_holder) in html
    assert str(rev_holder) in html
    assert "Not allocated" not in html


@pytest.mark.django_db
def test_next_baseline_procedure_reuse_snapshot_hash_and_readiness_with_holders(
    catalog_factory, user_factory, unit
):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    exec_holder = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    rev_holder = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    other_rev_holder = Holder.objects.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="exec_b2")
    user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_b2")

    # R1-B3: _snapshot_hash distinguishes owner_holder & default_reviewer_holder.
    hash_user = _snapshot_hash([item])
    type(item).objects.filter(pk=item.pk).update(owner=None, owner_holder=exec_holder)
    item.refresh_from_db()
    hash_role_owner = _snapshot_hash([item])
    assert hash_role_owner != hash_user

    # R1-B3: baseline_readiness & activate_baseline enforce owner_holder == default_reviewer_holder and ineligible role.
    type(item).objects.filter(pk=item.pk).update(default_reviewer_holder=exec_holder)
    item.refresh_from_db()
    owners_check = next(c for c in baseline_readiness(baseline) if c["key"] == "owners")
    assert owners_check["ready"] is False and owners_check["issue_count"] == 1
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        activate_baseline(baseline, manager)

    # Ineligible role as default_reviewer_holder (GOVERNANCE_MANAGER lacks COMPLIANCE_PROGRAMS_REVIEW)
    type(item).objects.filter(pk=item.pk).update(default_reviewer_holder=other_rev_holder)
    item.refresh_from_db()
    owners_check = next(c for c in baseline_readiness(baseline) if c["key"] == "owners")
    assert owners_check["ready"] is False
    with pytest.raises(ValidationError, match="Conformity Manager"):
        activate_baseline(baseline, manager)

    # Valid reviewer holder passes readiness & activation.
    # Use GOVERNANCE_MANAGER as owner_holder so create_next_baseline retains it across ProgramControl.full_clean().
    type(item).objects.filter(pk=item.pk).update(
        owner_holder=other_rev_holder, default_reviewer_holder=rev_holder
    )
    item.refresh_from_db()
    assert _snapshot_hash([item]) != hash_role_owner
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is True
    from governance.models import PlanningManagementCommitment

    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)

    # R1-B2 / NEW-6: create_next_baseline preserves default_executor_holder and approval_context/test_snapshot include it.
    test = ControlTest.objects.create(
        program_control=item,
        name="Role Executor Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor_holder=exec_holder,
    )
    approve_test(test)
    test.refresh_from_db()
    snap = _test_snapshot(test)
    assert snap["default_executor_holder"] == str(exec_holder.pk)

    other_exec_holder = other_rev_holder
    ctx_a = approval_context(test)
    test.default_executor_holder = other_exec_holder
    ctx_b = approval_context(test)
    assert ctx_a != ctx_b
    test.default_executor_holder = exec_holder

    # Holders are the stable identity: a new occupant resolved by resync keeps the approval valid.
    owner_before, executor_before = test.program_control.owner_id, test.default_executor_id
    test.program_control.owner_id = test.default_executor_id = manager.pk
    assert approval_context(test) == ctx_a
    test.program_control.owner_id, test.default_executor_id = owner_before, executor_before

    next_draft, warnings = create_next_baseline(program, release, manager)
    copied = next_draft.controls.get().tests.get()
    assert copied.default_executor_holder_id == exec_holder.pk
    assert copied.approved_revision_id == test.approved_revision_id
    assert not warnings


@pytest.mark.django_db
def test_finding_retest_delete_guard_and_catalog_detail_invalid_domain_and_permissions(
    client, catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_retest")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=campaign.program,
        actor=reviewer,
        reference="AUD-RET-01",
        title="Retest Audit",
        audit_firm="Audit",
        scope="Scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="RPT-RET-01",
        title="Retest Report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("r2.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=campaign.program,
        external_report=report,
        reference="RET-01",
        title="Retest target",
        description="Needs retest",
    )
    retest = FindingRetest.objects.create(assessment=assessment, finding=finding)
    ControlAssessment.objects.filter(pk=assessment.pk).update(state=AssessmentState.APPROVED)

    # R1-B4: FindingRetest.delete() blocked on approved assessment.
    with pytest.raises(ValidationError, match="A submitted retest is read only."):
        retest.delete()
    assert FindingRetest.objects.filter(pk=retest.pk).exists()

    # R1-B5: catalog_detail with invalid UUID domain returns 200 (not 500 ValidationError).
    client.force_login(manager)
    bad_domain_resp = client.get(
        reverse("compliance:catalog-detail", args=[release.pk]), {"domain": "not-a-uuid"}
    )
    assert bad_domain_resp.status_code == 200

    # R1-B8: can_access_compliance with known_roles for audit-only user returns True.
    audit_only = user_factory(role=Role.AUDITOR, unit=unit, username="audit_only_b8")
    assert can_access_compliance(audit_only, known_roles={Role.AUDITOR}) is True


@pytest.mark.django_db
def test_assessment_review_form_holder_and_views_and_serializers_parity(
    client, catalog_factory, user_factory, unit, other_unit
):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_forms")
    role_exec = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    role_mgr = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    pc = assessment.program_control
    type(pc).objects.filter(pk=pc.pk).update(owner=None, owner_holder=role_mgr)
    pc.refresh_from_db()

    # R1-B6: AssessmentReviewForm.action_owner accepts role holder via holderize.
    today = timezone.localdate()
    review_form = AssessmentReviewForm(
        data={
            "notes": "Confirmed deficiency",
            "create_action": "on",
            "action_title": "Remediate",
            "action_description": "Fix control",
            "action_owner": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}",
            "action_due_date": (today + timedelta(days=10)).isoformat(),
        },
        program=campaign.program,
        can_coordinate=True,
        owner=pc.owner_holder or pc.owner_id,
    )
    assert review_form.is_valid(), review_form.errors
    assert review_form.cleaned_data["action_owner"] == role_mgr

    # Also verify assessment_detail pre-populates role holder as initial action_owner.
    assessment.test_runs.update(result="FAIL")
    assessment.result = "NONCONFORMING"
    assessment.actual_maturity = 1
    assessment.justification = "Deficient"
    assessment.risk_triage_requested = True
    assessment.risk_triage_reason = "Triage needed"
    assessment.risk_triage_due_date = today + timedelta(days=5)
    assessment.save()
    submit_assessment(assessment, manager)
    client.force_login(reviewer)
    detail_resp = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    assert detail_resp.status_code == 200
    assert detail_resp.context["review_form"].initial["action_owner"] == holder_value(role_mgr)

    # N2: CampaignViewSet.visibility works without controls; CampaignSerializer enforces VisibilitySerializerMixin.
    api = APIClient()
    api.force_authenticate(manager)
    vis_resp = api.post(
        f"/api/v1/management/compliance/campaigns/{campaign.pk}/visibility/",
        {"visibility": "UNITS", "visible_units": [str(other_unit.pk)]},
        format="json",
    )
    assert vis_resp.status_code == 200, vis_resp.content
    campaign.refresh_from_db()
    assert campaign.visibility == "UNITS"
    assert list(campaign.visible_units.values_list("pk", flat=True)) == [other_unit.pk]

    bad_create = api.post(
        "/api/v1/management/compliance/campaigns/",
        {
            "program": str(campaign.program_id),
            "name": "Bad visibility",
            "starts_on": today.isoformat(),
            "due_date": (today + timedelta(days=5)).isoformat(),
            "controls": [str(pc.pk)],
            "visibility": "UNITS",
            "visible_units": [],
        },
        format="json",
    )
    assert bad_create.status_code == 400

    # N3: FindingSerializer.validate runs HolderSerializerMixin.validate on PATCH.
    finding_engagement = create_external_audit_engagement(
        program=campaign.program,
        actor=reviewer,
        reference="AUD-API-01",
        title="API Engagement",
        audit_firm="Audit",
        scope="Scope",
        starts_on=today,
    )
    finding_report = create_external_audit_report(
        engagement=finding_engagement,
        actor=reviewer,
        reference="RPT-API-01",
        title="API Report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("r3.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=campaign.program,
        external_report=finding_report,
        reference="API-F-01",
        title="API Finding",
        description="Testing PATCH",
        owner=manager,
        response_due_date=today + timedelta(days=5),
        remediation_due_date=today + timedelta(days=15),
    )
    patch_role = api.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {"owner_holder": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}"},
        format="json",
    )
    assert patch_role.status_code == 200, patch_role.content
    finding.refresh_from_db()
    assert finding.owner_id is None
    assert finding.owner_holder_id == role_mgr.pk

    patch_clear = api.patch(
        f"/api/v1/management/compliance/findings/{finding.pk}/",
        {"owner_holder": None},
        format="json",
    )
    assert patch_clear.status_code == 200, patch_clear.content
    finding.refresh_from_db()
    assert finding.owner_id is None
    assert finding.owner_holder_id is None

    # N4 & N5: external_finding_create flash message & finding_action_create initial owner for role-held finding.
    engagement = create_external_audit_engagement(
        program=campaign.program,
        actor=reviewer,
        reference="AUD-WEB-01",
        title="Web Engagement",
        audit_firm="Audit",
        scope="Scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="RPT-WEB-01",
        title="Web Report",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("r4.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    create_finding_resp = client.post(
        reverse("compliance:external-finding-create", args=[report.pk]),
        {
            "reference": "EXT-ROLE-01",
            "title": "Role External Finding",
            "description": "Assigned to role",
            "recommendation": "Fix it",
            "severity": FindingSeverity.HIGH,
            "owner": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}",
            "response_due_date": (today + timedelta(days=5)).isoformat(),
            "remediation_due_date": (today + timedelta(days=20)).isoformat(),
        },
    )
    assert create_finding_resp.status_code == 302
    flashed = [m.message for m in get_messages(create_finding_resp.wsgi_request)]
    assert "External finding recorded and assigned." in flashed

    ext_finding = ComplianceFinding.objects.get(reference="EXT-ROLE-01")
    assert ext_finding.owner_holder_id == role_mgr.pk
    client.force_login(reviewer)
    action_form_resp = client.get(reverse("compliance:finding-action-create", args=[ext_finding.pk]))
    assert action_form_resp.status_code == 200
    assert action_form_resp.context["form"].initial["owner"] == holder_value(role_mgr)
    assert role_exec.pk is not None


@pytest.mark.django_db
def test_baseline_user_vs_role_and_position_vs_role_sod_parity(client, catalog_factory, user_factory, unit):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    u_dual = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="dual_base_sod")
    RoleAssignment.objects.create(user=u_dual, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    u_global_only = user_factory(role=Role.COMPLIANCE_MANAGER, unit=None, username="global_cm_only")
    RoleAssignment.objects.create(user=u_global_only, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    u_rev = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="indep_cm_rev")

    role_gm = Holder.objects.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    role_cm = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="POS-SOD", name="Dual Seat")
    seat = save_position(Position(unit=unit, career_position=career, occupant=u_dual))
    pos_dual = holder_for(position=seat)

    api = APIClient()
    api.force_authenticate(manager)

    # Case A: owner=u_dual vs default_reviewer_holder=Role(COMPLIANCE_MANAGER, unit). u_rev also holds
    # the reviewer role and can review u_dual's work, so membership alone is no conflict.
    type(item).objects.filter(pk=item.pk).update(
        owner=u_dual, owner_holder=None, default_reviewer=None, default_reviewer_holder=role_cm
    )
    item.refresh_from_db()
    item.clean()

    form_a = ProgramControlForm(
        data={
            "owner": str(u_dual.pk),
            "default_reviewer": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}",
            "target_maturity": "3",
            "cadence": ControlCadence.ANNUAL,
            "execution_mode": ExecutionMode.LOCAL,
        },
        instance=item,
    )
    form_a.is_valid()
    assert "default_reviewer" not in form_a.errors

    patch_a = api.patch(
        f"/api/v1/management/compliance/program-controls/{item.pk}/",
        {"owner": str(u_dual.pk), "default_reviewer_holder": f"role:{Role.COMPLIANCE_MANAGER}:{unit.pk}"},
        format="json",
    )
    assert patch_a.status_code == 200, patch_a.content

    # Case B (direct user & position): owner_holder=Role(GOVERNANCE_MANAGER, unit) vs default_reviewer=u_dual / pos_dual
    for rev_user, rev_holder, form_rev_val, api_rev_payload in [
        (
            u_dual,
            None,
            str(u_dual.pk),
            {"owner_holder": f"role:{Role.GOVERNANCE_MANAGER}:{unit.pk}", "default_reviewer": str(u_dual.pk)},
        ),
        (
            u_dual,
            pos_dual,
            holder_value(pos_dual),
            {
                "owner_holder": f"role:{Role.GOVERNANCE_MANAGER}:{unit.pk}",
                "default_reviewer_holder": holder_value(pos_dual),
            },
        ),
    ]:
        type(item).objects.filter(pk=item.pk).update(
            owner=None, owner_holder=role_gm, default_reviewer=rev_user, default_reviewer_holder=rev_holder
        )
        item.refresh_from_db()
        with pytest.raises(ValidationError) as exc_b:
            item.clean()
        assert exc_b.value.message_dict["default_reviewer"] == ["The reviewer cannot run a campaign control."]
        assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is False
        with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
            activate_baseline(baseline, manager)
        form_b = ProgramControlForm(
            data={
                "owner": f"role:{Role.GOVERNANCE_MANAGER}:{unit.pk}",
                "default_reviewer": form_rev_val,
                "target_maturity": "3",
                "cadence": ControlCadence.ANNUAL,
                "execution_mode": ExecutionMode.LOCAL,
            },
            instance=item,
        )
        assert not form_b.is_valid()
        assert form_b.errors["default_reviewer"] == ["The reviewer cannot run a campaign control."]
        patch_b = api.patch(
            f"/api/v1/management/compliance/program-controls/{item.pk}/",
            api_rev_payload,
            format="json",
        )
        assert patch_b.status_code == 400

    # Case C: owner_holder=Position(u_dual) vs default_reviewer_holder=Role(COMPLIANCE_MANAGER, unit): as in
    # Case A, u_rev can review, so no conflict.
    type(item).objects.filter(pk=item.pk).update(
        owner=u_dual, owner_holder=pos_dual, default_reviewer=None, default_reviewer_holder=role_cm
    )
    item.refresh_from_db()
    item.clean()

    # baseline_apply_defaults catches ValidationError cleanly on web POST (no HTTP 500) and rolls back.
    type(item).objects.filter(pk=item.pk).update(
        owner=manager,
        owner_holder=None,
        default_reviewer=u_dual,
        default_reviewer_holder=None,
        target_maturity=2,
    )
    client.force_login(manager)
    defaults_resp = client.post(
        reverse("compliance:baseline-defaults", args=[baseline.pk]),
        {
            "owner": str(u_dual.pk),
            "target_maturity": "4",
            "execution_mode": ExecutionMode.LOCAL,
            "cadence": ControlCadence.ANNUAL,
            "confirm": "1",
        },
    )
    assert defaults_resp.status_code == 302
    flashed = [m.message for m in get_messages(defaults_resp.wsgi_request)]
    assert any("The reviewer cannot run a campaign control." in msg for msg in flashed)
    item.refresh_from_db()
    assert item.owner_id == manager.pk
    assert item.target_maturity == 2

    # Negative control 1: global COMPLIANCE_MANAGER (unit=None) + unit Role(COMPLIANCE_MANAGER, unit) is allowed.
    type(item).objects.filter(pk=item.pk).update(
        owner=u_global_only,
        owner_holder=None,
        default_reviewer=None,
        default_reviewer_holder=role_cm,
        target_maturity=3,
    )
    item.refresh_from_db()
    item.clean()
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is True

    # Negative control 2: distinct role holders with independent u_rev in unit pass clean, readiness & activation.
    type(item).objects.filter(pk=item.pk).update(
        owner=None, owner_holder=role_gm, default_reviewer=None, default_reviewer_holder=role_cm
    )
    item.refresh_from_db()
    assert u_rev.pk is not None
    item.clean()
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is True
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)


@pytest.mark.django_db
def test_executor_pool_needs_a_member_with_program_access(catalog_factory, user_factory, unit):
    from compliance.permissions import can_execute_assessment

    _, _, manager, program, baseline, item = _setup_role_held_program(catalog_factory, user_factory, unit)
    activate_baseline(baseline, manager)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    role = AccessRole.objects.create(code="PROGRAM_EXEC_ONLY", name="Program execution")
    role.capabilities.set(
        Capability.objects.filter(code__in=["compliance.programs.read", "compliance.programs.execute"])
    )
    holder = Holder.objects.create(role=role, unit=unit)
    first = user_factory(role=role, unit=unit)
    procedure = ControlTest.objects.create(
        program_control=item,
        name="Check evidence",
        objective="Verify",
        procedure="Inspect",
        expected_result="Complete",
        default_executor_holder=holder,
    )
    approve_test(procedure)
    ready = control_readiness(item)
    assert ready["executor"] == manager and ready["executor_holder"] is None
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        actor=manager,
        reviewer=reviewer,
        name="Eligibility",
        starts_on=today,
        due_date=today + timedelta(days=5),
    )
    assessment = campaign.assessments.get()
    with pytest.raises(ValidationError, match="may not perform"):
        reassign_assessment_executor(assessment, manager, holder, reason="Assign the execution pool")

    # Only one member needs module access, which may come from a separate role.
    reader = AccessRole.objects.create(code="PROGRAM_MODULE_READ", name="Compliance module access")
    reader.capabilities.set(Capability.objects.filter(code="compliance.read"))
    second = user_factory(role=role, unit=unit)
    RoleAssignment.objects.create(user=second, role=reader, unit=unit)
    assert control_readiness(item)["executor_holder"] == holder
    reassign_assessment_executor(assessment, manager, holder, reason="Assign the execution pool")
    assessment.refresh_from_db()
    assert can_execute_assessment(second, assessment)
    assert not can_execute_assessment(first, assessment)


def test_empty_role_readiness_reassignment_and_finding_owner_fallback(
    client, catalog_factory, user_factory, unit
):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    exec_u = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="empty_role_exec")
    rev_u = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="empty_role_rev")

    empty_exec_role = AccessRole.objects.create(code="EMPTY_EXEC", name="Empty Exec")
    empty_exec_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create"),
            }
        )
    )
    empty_exec_holder = Holder.objects.create(role=empty_exec_role, unit=unit)

    empty_rev_role = AccessRole.objects.create(code="EMPTY_REV", name="Empty Rev")
    empty_rev_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve"),
            }
        )
    )
    empty_rev_holder = Holder.objects.create(role=empty_rev_role, unit=unit)

    today = timezone.localdate()
    type(item).objects.filter(pk=item.pk).update(
        owner=None,
        owner_holder=empty_exec_holder,
        default_reviewer=None,
        default_reviewer_holder=empty_rev_holder,
        next_due=today,
    )
    item.refresh_from_db()
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)

    # Empty owner_holder & empty default_reviewer_holder: control_readiness flags executor and clears both holders.
    readiness = control_readiness(item, on_date=today)
    assert readiness["reason"] == "executor"
    assert readiness["executor"] is None
    assert readiness["executor_holder"] is None
    assert readiness["reviewer_holder"] is None

    # campaign-create preview reflects empty executor ("Not allocated") and pool reviewer.
    client.force_login(manager)
    preview_resp = client.get(reverse("compliance:campaign-create", args=[program.pk]))
    assert preview_resp.status_code == 200
    preview_row = preview_resp.context["campaign_preview"][0]
    assert preview_row["reason"] == "executor"
    assert preview_row["default_executor_label"] == "Not allocated"
    assert preview_row["default_reviewer_label"] == "Campaign default / review pool"

    # An inactive role owner_holder reports reason="owner" even when the test defines an eligible executor.
    test_for_inactive = item.tests.get()
    ControlTest.objects.filter(pk=test_for_inactive.pk).update(
        default_executor=exec_u, default_executor_holder=None
    )
    AccessRole.objects.filter(pk=empty_exec_role.pk).update(active=False)
    item.refresh_from_db()
    inactive_owner_readiness = control_readiness(item, on_date=today)
    assert inactive_owner_readiness["reason"] == "owner"
    AccessRole.objects.filter(pk=empty_exec_role.pk).update(active=True)
    ControlTest.objects.filter(pk=test_for_inactive.pk).update(
        default_executor=None, default_executor_holder=None
    )
    item.refresh_from_db()

    # start_campaign rejects empty role without override; succeeds with override and drops empty default_reviewer_holder.
    with pytest.raises(ValidationError, match="Assign an active, eligible executor"):
        start_campaign(
            program=program,
            name="Empty Role Blocked",
            starts_on=today,
            due_date=today + timedelta(days=10),
            actor=manager,
        )

    # schedule_compliance_work skips empty role control.
    assert schedule_compliance_work()["created"] == 0

    # ControlTest with empty default_executor_holder falls back to valid ProgramControl owner,
    # and schedule_compliance_work drops empty default_reviewer_holder.
    type(item).objects.filter(pk=item.pk).update(owner=manager, owner_holder=None)
    item.refresh_from_db()
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    test = item.tests.get()
    ControlTest.objects.filter(pk=test.pk).update(
        default_executor=None, default_executor_holder=empty_exec_holder
    )
    fallback_readiness = control_readiness(item, on_date=today)
    assert fallback_readiness["reason"] == ""
    assert fallback_readiness["executor"] == manager
    assert fallback_readiness["reviewer_holder"] is None
    assert schedule_compliance_work()["created"] == 1
    sched_campaign = program.campaigns.get()
    sched_assessment = sched_campaign.assessments.get()
    assert sched_assessment.executor_id == manager.pk
    assert sched_assessment.reviewer_id is None
    assert sched_assessment.reviewer_holder_id is None
    sched_assessment.state = AssessmentState.REMOVED
    sched_assessment.save(update_fields=["state"])
    sched_campaign.status = "CANCELLED"
    sched_campaign.save(update_fields=["status"])

    # Restore empty owner_holder and verify start_campaign succeeds with override while dropping empty reviewer.
    type(item).objects.filter(pk=item.pk).update(owner=None, owner_holder=empty_exec_holder)
    item.refresh_from_db()
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    ControlTest.objects.filter(pk=test.pk).update(default_executor=None, default_executor_holder=None)
    campaign = start_campaign(
        program=program,
        name="Empty Role Overridden",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=manager,
        control_executors={item.pk: exec_u},
        reviewer=rev_u,
    )
    assessment = campaign.assessments.get()
    assert assessment.executor_id == exec_u.pk
    assert assessment.reviewer_id == rev_u.pk
    assert assessment.reviewer_holder_id is None

    # Reassignment rejects empty role for both executor and reviewer.
    with pytest.raises(ValidationError, match="No active user holds this role in the unit."):
        reassign_assessment_executor(assessment, manager, empty_exec_holder, reason="Empty executor role")
    with pytest.raises(ValidationError, match="No active user holds this role in the unit."):
        reassign_assessment_reviewer(assessment, manager, empty_rev_holder, reason="Empty reviewer role")

    # approve_assessment finding-owner fallback clears owner_holder when ProgramControl.owner_holder is an empty role.
    type(item).objects.filter(pk=item.pk).update(owner=None, owner_holder=empty_exec_holder)
    assessment.refresh_from_db()
    assessment.test_runs.update(result="FAIL")
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 1
    assessment.justification = "Deficiency with empty owner role"
    assessment.risk_triage_requested = True
    assessment.risk_triage_reason = "Triage"
    assessment.risk_triage_due_date = today + timedelta(days=5)
    assessment.save()
    create_evidence(
        actor=exec_u,
        program=program,
        assessment=assessment,
        title="Deficiency Proof",
        upload=evidence_file("empty-owner-finding"),
    )
    submit_assessment(assessment, exec_u)
    approve_assessment(assessment, rev_u, notes="Approved with finding")
    finding = assessment.findings.get()
    assert finding.owner_id is None
    assert finding.owner_holder_id is None


@pytest.mark.django_db
def test_distinct_role_vs_role_deadlocked_vs_non_deadlocked_sod(catalog_factory, user_factory, unit):
    release, control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    u_exec = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="rr_exec")
    u_dual = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="rr_dual")
    RoleAssignment.objects.create(user=u_dual, role_id=Role.COMPLIANCE_MANAGER, unit=unit)

    role_exec = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    role_mgr = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    today = timezone.localdate()

    # Deadlocked: R={u_dual} <= E={u_exec, u_dual}. Baseline clean/readiness/activation reject it.
    type(item).objects.filter(pk=item.pk).update(
        owner=None,
        owner_holder=role_exec,
        default_reviewer=None,
        default_reviewer_holder=role_mgr,
        next_due=today,
    )
    item.refresh_from_db()
    with pytest.raises(ValidationError) as exc_deadlock:
        item.clean()
    assert exc_deadlock.value.message_dict["default_reviewer"] == [
        "The reviewer cannot run a campaign control."
    ]
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is False
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        activate_baseline(baseline, manager)

    # Activate with non-overlapping owner=manager, then test runtime campaign/schedule/reassign guards.
    type(item).objects.filter(pk=item.pk).update(
        owner=manager, owner_holder=None, default_reviewer=None, default_reviewer_holder=role_mgr
    )
    item.refresh_from_db()
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    test = item.tests.get()
    ControlTest.objects.filter(pk=test.pk).update(default_executor=None, default_executor_holder=role_exec)

    # Bypass baseline check via DB update on test executor + deadlocked default_reviewer_holder:
    # start_campaign & schedule_compliance_work drop deadlocked default_reviewer_holder.
    c_dead = start_campaign(
        program=program,
        name="Deadlocked Role Drops Reviewer",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=manager,
    )
    a_dead = c_dead.assessments.get()
    assert a_dead.executor_holder_id == role_exec.pk
    assert a_dead.reviewer_id is None and a_dead.reviewer_holder_id is None

    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_reviewer(a_dead, manager, role_mgr, reason="Deadlocked role")

    a_dead.state = AssessmentState.REMOVED
    a_dead.save(update_fields=["state"])
    c_dead.status = "CANCELLED"
    c_dead.save(update_fields=["status"])

    summary_dead = schedule_compliance_work()
    assert summary_dead["created"] == 1
    a_sched_dead = program.campaigns.exclude(pk=c_dead.pk).get().assessments.get()
    assert a_sched_dead.executor_holder_id == role_exec.pk
    assert a_sched_dead.reviewer_holder_id is None

    # Reassigning executor to role_exec when reviewer_holder is deadlocked role_mgr also raises ValidationError.
    RoleAssignment.objects.filter(user=u_dual, role_id=Role.COMPLIANCE_EXECUTOR, unit=unit).delete()
    reassign_assessment_reviewer(a_sched_dead, manager, role_mgr, reason="Only u_dual in role_mgr now")
    RoleAssignment.objects.create(user=u_dual, role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control."):
        reassign_assessment_executor(a_sched_dead, manager, role_exec, reason="Creates deadlock")

    a_sched_dead.state = AssessmentState.REMOVED
    a_sched_dead.save(update_fields=["state"])
    a_sched_dead.campaign.status = "CANCELLED"
    a_sched_dead.campaign.save(update_fields=["status"])

    # Non-deadlocked: add independent reviewer u_rev so R={u_dual, u_rev} is NOT <= E={u_exec, u_dual}.
    u_rev = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rr_indep_rev")
    c_ok = start_campaign(
        program=program,
        name="Non-Deadlocked Distinct Roles",
        starts_on=today,
        due_date=today + timedelta(days=10),
        actor=manager,
    )
    a_ok = c_ok.assessments.get()
    assert a_ok.executor_holder_id == role_exec.pk
    assert a_ok.reviewer_holder_id == role_mgr.pk

    a_ok.test_runs.update(result="PASS")
    a_ok.result = ConformityResult.CONFORMS
    a_ok.actual_maturity = 3
    a_ok.justification = "Executed cleanly"
    a_ok.save()
    create_evidence(
        actor=u_exec,
        program=program,
        assessment=a_ok,
        title="OK Evidence",
        upload=evidence_file("non-deadlock"),
    )
    submit_assessment(a_ok, u_exec)
    recipients = Notification.objects.filter(dedup_key__startswith=f"compliance-submitted:{a_ok.pk}:")
    assert set(recipients.values_list("recipient_id", flat=True)) == {u_rev.pk}
    assert not review_queue_assessments(u_dual).filter(pk=a_ok.pk).exists()
    assert review_queue_assessments(u_rev).filter(pk=a_ok.pk).exists()
    approve_assessment(a_ok, u_rev, notes="Approved by independent member")
    a_ok.refresh_from_db()
    assert a_ok.state == AssessmentState.APPROVED


@pytest.mark.django_db
def test_close_stale_finding_owner_task_respects_unowned_vacant_position_and_role_holder(
    catalog_factory, user_factory, unit
):
    _release, _control, manager, program, _baseline, _item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="rev_grc_stale")
    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD-STALE-01",
        title="External Audit Stale",
        audit_firm="Court",
        scope="Control scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="REL-STALE-01",
        title="Audit Report Stale",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("stale.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-STALE-01",
        title="Unowned finding",
        description="Needs owner",
        severity=FindingSeverity.HIGH,
        response_due_date=today + timedelta(days=5),
    )

    sync_owner_task(finding, manager)
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:grc-pending")
    assert task.status == TaskStatus.TODO

    # 1. Unowned finding (owner=None, owner_holder=None) stays open across close_stale().
    assert close_stale() == 0
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO

    # 2. Vacant-position-held finding (owner=None, owner_holder=vacant_pos_holder) stays open across close_stale().
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="POS-VAC", name="Vacant Lead")
    vacant_seat = save_position(Position(unit=unit, career_position=career, occupant=None))
    vacant_pos_holder = holder_for(position=vacant_seat)
    assign(finding, "owner", holder=vacant_pos_holder)
    finding.save()
    assert finding.owner_id is None
    assert finding.owner_holder_id == vacant_pos_holder.pk
    assert close_stale() == 0
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO

    # 3. Role-held finding (owner=None, owner_holder=role_holder) closes :grc-pending on close_stale().
    role_holder = Holder.objects.create(role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    assign(finding, "owner", holder=role_holder)
    finding.save()
    assert finding.owner_id is None
    assert finding.owner_holder_id == role_holder.pk
    assert close_stale() == 1
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE


@pytest.mark.django_db
def test_reconcile_verification_tasks_falls_back_on_inactive_owner_or_role(
    catalog_factory, user_factory, unit
):
    from compliance.models import FindingDisposition
    from compliance.services.confirmation import confirm_correction
    from compliance.services.findings import (
        create_finding_action,
        link_finding_controls,
        link_finding_risks,
        transition_finding_action,
    )
    from compliance.services.followup import reconcile_verification_tasks
    from core.models import AccessRole, Capability
    from core.permissions import action_capability_candidates
    from governance.models import GovernanceRisk

    _release, control, manager, program, baseline, _item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    activate_baseline(baseline, manager)
    owner_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="reconcile_inactive_owner")
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="reconcile_inactive_rev")
    custom_role = AccessRole.objects.create(code="TEMP_FINDING_ROLE", name="Temp Finding Role")
    custom_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create"),
            }
        )
    )
    role_holder = Holder.objects.create(role=custom_role, unit=unit)
    RoleAssignment.objects.create(user=owner_user, role=custom_role, unit=unit)
    today = timezone.localdate()
    risk_category = ReferenceValue.objects.create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="INACT-CAT",
        label="Inactive fallback category",
    )
    risk = GovernanceRisk.objects.create(
        code="RSK-INACT-01",
        title="Risk Inactive",
        description="Desc",
        category=risk_category,
        unit=unit,
        owner=manager,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response=RiskResponse.MITIGATE,
        treatment_plan="Treat risk.",
        next_review=today + timedelta(days=30),
    )
    engagement = create_external_audit_engagement(
        program=program,
        actor=reviewer,
        reference="AUD-INACT-01",
        title="External Audit Inactive",
        audit_firm="Court",
        scope="Control scope",
        starts_on=today,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=reviewer,
        reference="REL-INACT-01",
        title="Audit Report Inactive",
        issued_on=today,
        received_on=today,
        response_due_date=today + timedelta(days=5),
        upload=SimpleUploadedFile("inact.pdf", _passive_pdf_bytes(), content_type="application/pdf"),
    )
    finding = ComplianceFinding.objects.create(
        program=program,
        external_report=report,
        reference="F-INACT-01",
        title="Returned finding with deactivated owner/role",
        description="Details",
        severity=FindingSeverity.HIGH,
        response_due_date=today + timedelta(days=5),
        remediation_due_date=today + timedelta(days=10),
    )
    assign(finding, "owner", holder=role_holder)
    finding.save()
    link_finding_controls(finding, manager, [control])
    link_finding_risks(finding, manager, [risk])
    action = create_finding_action(
        finding=finding,
        actor=owner_user,
        title="Fix",
        description="Fix it",
        owner=owner_user,
        due_date=today + timedelta(days=5),
    )
    disposition = FindingDisposition.objects.get_or_create(finding=finding)[0]
    disposition.decision = "CORRECTIVE_ACTION"
    disposition.rationale = "Tracked"
    disposition.decided_by = manager
    disposition.decided_at = timezone.now()
    disposition.save()
    transition_finding_action(
        action,
        owner_user,
        "COMPLETED",
        completion_notes="Done",
        evidence={"title": "Proof", "upload": evidence_file("inactive-fallback")},
    )
    confirm_correction(finding, reviewer, result="FAIL", notes="Needs more work")

    # 1. An active owner role with zero active members in the holder's unit falls back to reassign coordinators.
    from work.permissions import pool_eligible_user_ids

    empty_role = AccessRole.objects.create(code="EMPTY_FINDING_ROLE", name="Empty Finding Role")
    empty_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create"),
            }
        )
    )
    empty_holder = Holder.objects.create(role=empty_role, unit=unit)
    assign(finding, "owner", holder=empty_holder)
    finding.save()
    reconcile_verification_tasks()
    task = Task.objects.get(source_key=f"compliance.compliancefinding:{finding.pk}:verify-correction")
    assert task.assignee_id is None
    assert task.required_role_id is None
    assert (
        task.required_capability_id
        == action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "reassign")[0]
    )
    assert pool_eligible_user_ids(task)

    # 2. Deactivating the finding's owner_holder role falls back to reassign coordinators instead of failing Task.clean().
    assign(finding, "owner", holder=role_holder)
    finding.save()
    AccessRole.objects.filter(pk=custom_role.pk).update(active=False)
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.assignee_id is None
    assert task.required_role_id is None
    assert (
        task.required_capability_id
        == action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "reassign")[0]
    )

    # 3. Deactivating a direct owner user also falls back to reassign coordinators instead of failing Task.clean().
    assign(finding, "owner", user=owner_user)
    finding.save()
    type(owner_user).objects.filter(pk=owner_user.pk).update(is_active=False)
    reconcile_verification_tasks()
    task.refresh_from_db()
    assert task.assignee_id is None
    assert task.required_role_id is None
    assert (
        task.required_capability_id
        == action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "reassign")[0]
    )


@pytest.mark.django_db
def test_baseline_readiness_and_activation_reject_inactive_or_ineligible_owner_role(
    catalog_factory, user_factory, unit
):
    from core.models import AccessRole, Capability
    from core.permissions import action_capability_candidates
    from governance.models import PlanningManagementCommitment

    _release, _control, manager, _program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    custom_role = AccessRole.objects.create(code="TEMP_OWNER_ROLE", name="Temp Owner Role")
    custom_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                CapabilityCode.COMPLIANCE_VIEW,
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "read"),
                *action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update"),
            }
        )
    )
    owner_holder = Holder.objects.create(role=custom_role, unit=unit)
    type(item).objects.filter(pk=item.pk).update(owner=None, owner_holder=owner_holder)
    item.refresh_from_db()
    PlanningManagementCommitment.objects.filter(baseline=baseline).delete()
    plan_execution(baseline=baseline)
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is True

    # Deactivating the owner role marks readiness unready and blocks activation.
    AccessRole.objects.filter(pk=custom_role.pk).update(active=False)
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is False
    with pytest.raises(ValidationError, match="does not act within the scope of the program"):
        activate_baseline(baseline, manager)

    # Reactivating without COMPLIANCE_PROGRAMS_MANAGE capability still blocks readiness and activation.
    AccessRole.objects.filter(pk=custom_role.pk).update(active=True)
    custom_role.capabilities.clear()
    assert next(c for c in baseline_readiness(baseline) if c["key"] == "owners")["ready"] is False
    with pytest.raises(ValidationError, match="does not act within the scope of the program"):
        activate_baseline(baseline, manager)


@pytest.mark.django_db
@pytest.mark.parametrize("legacy_before_copy", [False, True], ids=["existing-reuse", "new-copy"])
def test_v1_holder_reuses_block_campaign_until_rereviewed(
    catalog_factory, user_factory, unit, legacy_before_copy
):
    from compliance.models import ControlTest, ControlTestRevision, ProcedureReuse
    from compliance.services.procedures import (
        APPROVAL_CONTEXT_VERSION,
        approved_procedure,
        draft_revision,
        procedure_requires_rereview,
        review_revision,
        submit_revision,
    )
    from compliance.services.programs import create_next_baseline
    from compliance.services.workflow import schedule_compliance_work
    from governance.models import PlanningManagementCommitment

    release, _control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="ctx_v2_rev")
    executor = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="ctx_v2_exec")
    exec_holder = Holder.objects.create(role_id=Role.COMPLIANCE_EXECUTOR, unit=unit)
    activate_baseline(baseline, manager)

    # New approvals include holder identities.
    test = ControlTest.objects.create(
        program_control=item,
        name="Holder Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor_holder=exec_holder,
    )
    rev = draft_revision(test, manager)
    submit_revision(rev, manager, reviewer)
    rev = review_revision(rev, reviewer, approve=True)
    assert rev.approval_context["version"] == APPROVAL_CONTEXT_VERSION
    assert rev.approval_context["executor_holder"] == str(exec_holder.pk)

    v1_ctx = approval_context(test, content=rev, version=1)
    assert "executor_holder" not in v1_ctx
    assert "owner_holder_id" not in v1_ctx["configuration"]
    if legacy_before_copy:
        ControlTestRevision.objects.filter(pk=rev.pk).update(approval_context=v1_ctx)
    next_baseline, warnings = create_next_baseline(program, release, manager)
    copied = next_baseline.controls.get().tests.get()
    if legacy_before_copy:
        assert warnings and copied.copy_requires_review
        assert copied.approved_revision_id is None
    else:
        assert not warnings and approved_procedure(copied).pk == rev.pk
        assert not procedure_requires_rereview(copied)
        # Downgrade the stored approval and reuse to simulate an existing pre-upgrade baseline.
        ControlTestRevision.objects.filter(pk=rev.pk).update(approval_context=v1_ctx)
        ProcedureReuse._base_manager.filter(test=copied, source_revision=rev).update(context=v1_ctx)
        copied.refresh_from_db()
    assert approved_procedure(copied) is None
    assert procedure_requires_rereview(copied) is True

    PlanningManagementCommitment.objects.filter(baseline=next_baseline).delete()
    plan_execution(baseline=next_baseline)
    activate_baseline(next_baseline, manager)
    next_item = next_baseline.controls.get()
    today = timezone.localdate()
    assert control_readiness(next_item, on_date=today)["reason"] == "procedure_review"
    with pytest.raises(ValidationError, match="Re-review affected test procedures"):
        start_campaign(
            program=program,
            name="Blocked v1 reuse campaign",
            actor=manager,
            reviewer=reviewer,
            starts_on=today,
            due_date=today + timedelta(days=5),
        )
    # Recurring scheduler also skips the control instead of omitting its test execution.
    type(next_item).objects.filter(pk=next_item.pk).update(next_due=today)
    assert schedule_compliance_work()["created"] == 0

    override_actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner = next_item.owner
    type(owner).objects.filter(pk=owner.pk).update(is_active=False)
    next_item.refresh_from_db()
    assert control_readiness(next_item, on_date=today)["reason"] == "owner"
    with pytest.raises(ValidationError, match="Re-review affected test procedures"):
        start_campaign(
            program=program,
            name="Blocked override",
            actor=override_actor,
            reviewer=reviewer,
            starts_on=today,
            due_date=today + timedelta(days=5),
            control_executors={next_item.pk: executor},
        )
    assert not AssessmentCampaign.objects.filter(program=program).exists()
    type(owner).objects.filter(pk=owner.pk).update(is_active=True)
    next_item.refresh_from_db()
    if legacy_before_copy:
        later, warnings = create_next_baseline(program, release, manager)
        assert warnings and procedure_requires_rereview(later.controls.get().tests.get())

    # Explicit re-review unblocks campaign creation with the test execution.
    new_draft = draft_revision(copied, manager)
    submit_revision(new_draft, manager, reviewer)
    copied.refresh_from_db()
    assert procedure_requires_rereview(copied)
    new_approval = review_revision(new_draft, reviewer, approve=True)
    copied.refresh_from_db()
    assert new_approval.approval_context["version"] == APPROVAL_CONTEXT_VERSION
    assert approved_procedure(copied).pk == new_approval.pk
    assert not procedure_requires_rereview(copied)
    assert control_readiness(next_item, on_date=today)["reason"] == ""
    campaign = start_campaign(
        program=program,
        name="Campaign after re-review",
        actor=manager,
        reviewer=reviewer,
        starts_on=today,
        due_date=today + timedelta(days=5),
    )
    assert campaign.assessments.get().test_runs.filter(test=copied, revision=new_approval).exists()


@pytest.mark.django_db
def test_approval_context_v1_without_holders_remains_compatible(catalog_factory, user_factory, unit):
    from compliance.models import ControlTest, ControlTestRevision, ProcedureReuse
    from compliance.services.procedures import (
        approved_procedure,
        draft_revision,
        procedure_requires_rereview,
        review_revision,
        submit_revision,
    )
    from compliance.services.programs import create_next_baseline
    from governance.models import PlanningManagementCommitment

    release, _control, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit, username="ctx_v1_rev")
    executor = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit, username="ctx_v1_exec")
    activate_baseline(baseline, manager)

    test = ControlTest.objects.create(
        program_control=item,
        name="User-only Test",
        objective="Obj",
        procedure="Proc",
        expected_result="Exp",
        default_executor=executor,
    )
    rev = draft_revision(test, manager)
    submit_revision(rev, manager, reviewer)
    rev = review_revision(rev, reviewer, approve=True)

    # Simulate a legacy v1 approval with no holders anywhere.
    v1_ctx = approval_context(test, content=rev, version=1)
    ControlTestRevision.objects.filter(pk=rev.pk).update(approval_context=v1_ctx)
    rev.refresh_from_db()

    next_baseline, warnings = create_next_baseline(program, release, manager)
    assert not warnings
    copied = next_baseline.controls.get().tests.get()
    assert ProcedureReuse.objects.get(test=copied, source_revision=rev).context == rev.approval_context
    assert approved_procedure(copied).pk == rev.pk
    assert not procedure_requires_rereview(copied)

    PlanningManagementCommitment.objects.filter(baseline=next_baseline).delete()
    plan_execution(baseline=next_baseline)
    activate_baseline(next_baseline, manager)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="Legacy v1 user-only campaign",
        actor=manager,
        reviewer=reviewer,
        starts_on=today,
        due_date=today + timedelta(days=5),
    )
    assert campaign.assessments.get().test_runs.filter(test=copied, revision=rev).exists()


@pytest.fixture
def submitted_assessment_with_reviewer_role(catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    submitter = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    replacement = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    for member in (submitter, replacement):
        RoleAssignment.objects.create(user=member, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    reviewer_role = holder_for(role=AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER), unit=unit)
    reassign_assessment_executor(assessment, manager, submitter, reason="Assign assessor")
    reassign_assessment_reviewer(assessment, manager, reviewer_role, reason="Assign review team")
    assessment.refresh_from_db()
    assessment.test_runs.update(result="PASS")
    assessment.result, assessment.actual_maturity, assessment.justification = "CONFORMS", 3, "Control passed"
    assessment.save()
    create_evidence(
        actor=submitter,
        program=campaign.program,
        assessment=assessment,
        title="Result",
        upload=evidence_file(),
    )
    submit_assessment(assessment, submitter)
    return manager, assessment, submitter, replacement


def test_role_review_request_goes_only_to_the_independent_reviewer(submitted_assessment_with_reviewer_role):
    _, assessment, _, independent = submitted_assessment_with_reviewer_role
    recipients = Notification.objects.filter(dedup_key__startswith=f"compliance-submitted:{assessment.pk}:")
    assert set(recipients.values_list("recipient_id", flat=True)) == {independent.pk}


def test_reassign_submitted_assessment_to_role_with_an_independent_reviewer(
    submitted_assessment_with_reviewer_role, user_factory, unit
):
    manager, assessment, submitter, _ = submitted_assessment_with_reviewer_role
    independent = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    alternate = AccessRole.objects.create(code="ALTERNATE_GRC_REVIEW", name="Alternate assurance team")
    alternate.capabilities.set(AccessRole.objects.get(pk=Role.COMPLIANCE_MANAGER).capabilities.all())
    RoleAssignment.objects.create(user=submitter, role=alternate, unit=unit)
    alternate_holder = holder_for(role=alternate, unit=unit)

    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control"):
        reassign_assessment_reviewer(assessment, manager, alternate_holder, reason="Change review team")

    RoleAssignment.objects.create(user=independent, role=alternate, unit=unit)
    reassigned = reassign_assessment_reviewer(
        assessment, manager, alternate_holder, reason="Change review team"
    )
    assert reassigned.reviewer_holder_id == alternate_holder.pk
    assert review_queue_assessments(independent).filter(pk=assessment.pk).exists()
    assert not review_queue_assessments(submitter).filter(pk=assessment.pk).exists()
    prefix = f"compliance-reassigned:{assessment.pk}:{reassigned.updated_at.isoformat()}"
    recipients = Notification.objects.filter(dedup_key__startswith=prefix)
    assert set(recipients.values_list("recipient_id", flat=True)) == {independent.pk}

    with pytest.raises(ValidationError, match="The assessor may not approve their own assessment"):
        approve_assessment(assessment, submitter)
    approve_assessment(assessment, independent)
    assessment.refresh_from_db()
    assert assessment.approved_by_id == independent.pk


def test_executor_reassignment_keeps_an_independent_reviewer(
    submitted_assessment_with_reviewer_role, user_factory, unit
):
    manager, assessment, submitter, replacement = submitted_assessment_with_reviewer_role
    with pytest.raises(ValidationError, match="The reviewer cannot run a campaign control"):
        reassign_assessment_executor(assessment, manager, replacement, reason="Change assessor")
    assessment.refresh_from_db()
    assert assessment.executor_id == submitter.pk
    assert review_queue_assessments(replacement).filter(pk=assessment.pk).exists()

    independent = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    reassign_assessment_executor(assessment, manager, replacement, reason="Covered by independent reviewer")
    assert not review_queue_assessments(replacement).filter(pk=assessment.pk).exists()
    approve_assessment(assessment, independent)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED


@pytest.mark.parametrize("stored_occupants", [True, False], ids=["original-v2", "holder-only-v2"])
def test_v2_approval_reuse_with_occupied_positions(catalog_factory, user_factory, unit, stored_occupants):
    import json

    from compliance.models import ControlTestRevision, ProcedureReuse
    from compliance.services.procedures import APPROVAL_CONTEXT_VERSION, approval_context, approved_procedure

    release, _, manager, program, baseline, item = _setup_role_held_program(
        catalog_factory, user_factory, unit
    )
    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="PROC", name="Procedure owner")
    holder = holder_for(position=save_position(Position(unit=unit, career_position=career, occupant=manager)))
    assign(item, "owner", holder=holder)
    item.save()
    activate_baseline(baseline, manager)
    test = ControlTest.objects.create(
        program_control=item,
        name="Position-held test",
        objective="Check control",
        procedure="Inspect evidence",
        expected_result="Control operates",
        default_executor=manager,
        default_executor_holder=holder,
    )
    approve_test(test)
    revision = test.approved_revision
    current_stored = revision.approval_context
    assert current_stored["version"] == APPROVAL_CONTEXT_VERSION
    assert current_stored["configuration"]["owner_id"] is None and current_stored["executor"] == ""
    stored = json.loads(json.dumps(approval_context(test, content=revision, version=2)))
    if not stored_occupants:
        stored["configuration"]["owner_id"] = None
        stored["executor"] = ""
    ControlTestRevision.objects.filter(pk=revision.pk).update(approval_context=stored)

    draft, warnings = create_next_baseline(program, release, manager)
    assert not warnings
    copied = draft.controls.get().tests.get()
    assert ProcedureReuse.objects.get(test=copied, source_revision=revision).context == stored
    assert approved_procedure(copied) == revision
    # A v2 approval that recorded an occupant still binds that person. The holder-only
    # encoding follows staffing changes, but neither encoding authorizes a different holder.
    replacement = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    copied.default_executor_id = replacement.pk
    assert (approved_procedure(copied) is None) == stored_occupants
    copied.default_executor_id = manager.pk
    copied.program_control.owner_id = replacement.pk
    assert (approved_procedure(copied) is None) == stored_occupants
    copied.program_control.owner_id = manager.pk
    copied.default_executor_holder = None
    assert approved_procedure(copied) is None
