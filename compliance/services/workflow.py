from __future__ import annotations

import calendar
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import archived, program_write
from compliance.models import (
    ASSESSMENT_EXECUTOR_STATES,
    CLOSED_ACTION_STATUSES,
    CLOSED_ASSESSMENT_STATES,
    AssessmentCampaign,
    AssessmentState,
    BaselineState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ControlTest,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligence,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    FindingAction,
    FindingResponseStatus,
    FindingRetest,
    ProgramControl,
    ProgramStatus,
    RequirementClass,
    TestExecution,
    TestResult,
)
from compliance.permissions import (
    active_role_user_ids,
    can_coordinate_findings,
    can_execute_assessment,
    can_execute_program,
    can_manage_program,
    can_review_program,
    excluded_assessment_reviewer_ids,
    role_has_program_executor,
)
from compliance.permissions import (
    same_or_overlapping_party as _same_or_overlapping_party,
)
from compliance.services.assessment_objectives import objective_snapshot, objective_submission_issues
from compliance.services.finding_retests import retest_submission_issues
from compliance.services.procedures import approved_procedure, test_snapshot
from core.audit import digest
from core.holders import (
    assignee_ref,
    holder_label,
    holder_users,
    holds,
    resolved_user_id,
    role_grants,
    set_assignee,
    unassigned,
)
from core.issues import Issue
from core.localization import localized_choice_label, localized_date
from core.models import (
    AuditEvent,
    CapabilityCode,
    Holder,
    NotificationSeverity,
)
from core.permissions import action_capability_candidates, has_action_capability
from core.review import (
    notify,
    notify_holders,
    overdue_milestone,
    record_transition,
    request_subject,
    reviewer_queryset,
    settle_notifications,
    settle_requests,
)
from core.visibility import Visibility

# ponytail: fixed recurrence window; upgrade to a per-program cadence setting if programs ever need
# their own recurrence lead time.
RECURRENCE_DUE_DAYS = 30

# ponytail: fixed renewal window; upgrade to a per-program setting if programs need their own lead time.
# An approved exception may be renewed from this many days before it ends.
EXCEPTION_RENEWAL_WINDOW_DAYS = 30


# Global exception deciders hold this capability at unit_id="" (no unit scoping).
_EXCEPTION_DECIDER_ROLES = (CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,)


def _program_reviewers(program):
    return reviewer_queryset(roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,), unit_id=program.unit_id)


def _assessment_people(assessment) -> set:
    """Who answers for the assessment's execution and review: its people and the holders of their roles."""
    people = {assessment.executor_id, assessment.reviewer_id}
    for field in ("executor", "reviewer"):
        people |= {person.pk for person in holder_users(assessment, field)}
    return people - {None}


def _reconcile_review_pool(assessment) -> None:
    """Open or close the shared review task now: saving reconciles only the people on the record."""
    if assessment.reviewer_id:
        return
    if not unassigned(assessment, "reviewer"):  # a role reviews: its holders' tasks
        from work.reconciliation import reconcile_responsibilities

        reconcile_responsibilities(_assessment_people(assessment))
        return
    # ponytail: rebuilds every program reviewer's whole responsibility set on each submit, return,
    # withdraw and approval, so the cost grows with reviewers x their open items (bench_reconcile:
    # ~0.4 s for one 2,000-item user on PostgreSQL). Upsert only this assessment's pool task if
    # that shows up in latency.
    from work.reconciliation import reconcile_responsibilities

    reviewers = reviewer_queryset(
        roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
        unit_id=assessment.campaign.program.unit_id,
        people_only=False,
    )
    reconcile_responsibilities(set(reviewers.values_list("pk", flat=True)))


def _without_effective_exceptions(queryset, on_date: date):
    effective_exception = ControlException.objects.filter(
        program_control_id=OuterRef("pk"),
        status=ExceptionStatus.APPROVED,
        valid_until__gte=on_date,
        program_control__classification=RequirementClass.DSR,
    )
    return queryset.annotate(has_effective_exception=Exists(effective_exception)).filter(
        has_effective_exception=False
    )


def assessment_snapshot(
    item: ProgramControl,
    *,
    executor=None,
    reviewer=None,
    starts_on: date | None = None,
    due_date: date | None = None,
) -> dict:
    return {
        "catalog_version": item.baseline.release.version,
        "baseline_id": str(item.baseline_id),
        "baseline_revision": item.baseline.revision,
        "baseline_hash": item.baseline.snapshot_hash,
        "control_id": str(item.control_id),
        "control_code": item.control.code,
        "control_title": item.control.title,
        "control_description": item.control.description,
        "control_question": item.control.question,
        "control_weight": item.control.weight,
        "assessment_objectives": objective_snapshot(item.control),
        "maturity_criteria": item.control.maturity_criteria,
        "classification": item.classification,
        "origins": item.origins,
        "execution_mode": item.execution_mode,
        "target_maturity": item.target_maturity,
        "cadence": item.cadence,
        "implementation_guidance": item.implementation_guidance,
        "executor_id": str(getattr(executor, "pk", "") or item.owner_id or ""),
        "reviewer_id": str(getattr(reviewer, "pk", "") or ""),
        "starts_on": starts_on.isoformat() if starts_on else "",
        "due_date": due_date.isoformat() if due_date else "",
    }


@program_write("program")
@transaction.atomic
def start_campaign(
    *,
    program,
    name: str,
    starts_on: date,
    due_date: date,
    actor,
    controls=None,
    reviewer=None,
    control_executors=None,
    control_reviewers=None,
    finding=None,
    visibility=None,
) -> AssessmentCampaign:
    from work.project_services import lock_graph

    # Graph before the program row, as the recurrence takes them: both create assessment tasks.
    lock_graph()
    program = (
        ComplianceProgram.objects.select_for_update(of=("self",))
        .select_related("current_baseline")
        .get(pk=program.pk)
    )
    if not can_manage_program(actor, program, action="create"):
        raise ValidationError(gettext("The user cannot start campaigns in this scope."))
    if program.status == ProgramStatus.ARCHIVED:
        raise ValidationError(gettext("Filed programs don't get new campaigns."))
    baseline = program.current_baseline
    if not baseline or baseline.state != BaselineState.ACTIVE:
        raise ValidationError(gettext("The program needs to have an active baseline."))
    if due_date < starts_on:
        raise ValidationError(gettext("The period shall be later than the beginning."))
    from governance.services.pdca import require_baseline

    require_baseline(baseline, on_date=starts_on)
    queryset = baseline.controls.select_related(
        "control", "owner", "default_reviewer", "baseline__program"
    ).filter(Q(owner__isnull=False) | Q(owner_holder__isnull=False))
    queryset = _without_effective_exceptions(queryset, starts_on)
    if program.unit_id:
        queryset = queryset.filter(execution_mode=ExecutionMode.LOCAL)
    if controls is not None:
        selected_ids = {item.pk for item in controls}
        eligible_ids = set(queryset.filter(pk__in=selected_ids).values_list("pk", flat=True))
        if eligible_ids != selected_ids:
            raise ValidationError(
                gettext("All selected controls must be available for execution in this campaign.")
            )
        queryset = queryset.filter(pk__in=selected_ids)
    if finding is not None:
        from compliance.services.journey import reassessment_controls

        if finding.program_id != program.pk:
            raise ValidationError(gettext("The finding must belong to the same program."))
        # Use the locked program and validate the selected controls again server-side.
        finding.program = program
        allowed = reassessment_controls(finding).values("pk")
        if controls is not None and queryset.exclude(pk__in=allowed).exists():
            raise ValidationError(gettext("Select only controls linked to this finding for its retest."))
        queryset = queryset.filter(pk__in=allowed)
    # A control already open in another active campaign isn't assessed twice at once.
    open_assessments = (
        ControlAssessment.objects.filter(campaign__program=program, campaign__status=CampaignStatus.ACTIVE)
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
        .values("program_control__control__code")
    )
    busy = queryset.filter(control__code__in=open_assessments)
    busy_codes = sorted(set(busy.values_list("control__code", flat=True)))
    items = list(
        queryset.exclude(pk__in=busy.values("pk")).prefetch_related("control__assessment_objectives")
    )
    if not items and busy_codes:
        raise ValidationError(
            gettext("These controls are already open in another active campaign: {value0}.").format(
                value0=", ".join(busy_codes)
            )
        )
    if not items:
        raise ValidationError(gettext("No local control was selected for the campaign."))
    if reviewer and (not reviewer.is_active or not can_review_program(reviewer, program)):
        raise ValidationError(
            gettext("The reviewer shall have the role of Conformity Manager within the scope of the program.")
        )
    executors_map = {str(k): v for k, v in (control_executors or {}).items() if v is not None}
    reviewers_map = {str(k): v for k, v in (control_reviewers or {}).items() if v is not None}
    plan = {}
    from compliance.services.journey import control_readiness

    role_members_cache: dict = {}
    for item in items:
        readiness = control_readiness(item, on_date=starts_on, role_members_cache=role_members_cache)
        if readiness["procedure_review_required"]:
            raise ValidationError(
                gettext(
                    "Re-review affected test procedures for {control} before starting a campaign."
                ).format(control=item.control.code)
            )
        executor_override = executors_map.get(str(item.pk))
        executor_holder = reviewer_holder = None
        if executor_override is not None:
            if not (executor_override.is_active and can_execute_program(executor_override, program)):
                raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
            executor = executor_override
        else:
            if readiness["reason"] in {"owner", "executor"}:
                raise ValidationError(
                    gettext("Assign an active, eligible executor for {control}.").format(
                        control=item.control.code
                    )
                )
            executor, executor_holder = readiness["executor"], readiness.get("executor_holder")
        item_reviewer = reviewers_map.get(str(item.pk))
        if item_reviewer is None:
            default_rev = readiness.get("reviewer")
            default_rev_holder = readiness.get("reviewer_holder")
            if (default_rev or default_rev_holder) and not _same_or_overlapping_party(
                executor,
                executor_holder,
                default_rev,
                default_rev_holder,
                role_members_cache=role_members_cache,
            ):
                item_reviewer = default_rev
                reviewer_holder = default_rev_holder
        if item_reviewer is None and reviewer_holder is None:
            item_reviewer = reviewer
        if item_reviewer and (not item_reviewer.is_active or not can_review_program(item_reviewer, program)):
            raise ValidationError(
                gettext(
                    "The reviewer shall have the role of Conformity Manager within the scope of the program."
                )
            )
        if _same_or_overlapping_party(
            executor,
            executor_holder,
            item_reviewer,
            reviewer_holder,
            role_members_cache=role_members_cache,
        ):
            raise ValidationError(gettext("The reviewer cannot run a campaign control."))
        plan[item.pk] = (readiness["tests"], executor, item_reviewer, executor_holder, reviewer_holder)
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name=name,
        starts_on=starts_on,
        due_date=due_date,
        status=CampaignStatus.ACTIVE,
        created_by=actor,
        visibility=(visibility or {}).get("visibility") or Visibility.UNIT,
    )
    for name in ("visible_units", "team_users", "team_holders"):
        getattr(campaign, name).set((visibility or {}).get(name) or [])
    # Callers tell the user which selected controls were left out because they're already open.
    campaign.skipped_control_codes = busy_codes
    for item in items:
        active_tests, executor, item_reviewer, executor_holder, reviewer_holder = plan[item.pk]
        assessment = ControlAssessment.objects.create(
            campaign=campaign,
            program_control=item,
            executor=executor,
            reviewer=item_reviewer,
            executor_holder=executor_holder,
            reviewer_holder=reviewer_holder,
            due_date=due_date,
            snapshot=assessment_snapshot(
                item,
                executor=executor,
                reviewer=item_reviewer,
                starts_on=starts_on,
                due_date=due_date,
            ),
        )
        if finding is not None:
            FindingRetest.objects.create(assessment=assessment, finding=finding)
        for test in active_tests:
            TestExecution.objects.create(
                assessment=assessment,
                test=test,
                revision=test.approved_revision,
                test_snapshot=test_snapshot(test),
            )
        notify_holders(
            assessment,
            "executor",
            key=f"compliance-assigned:{assessment.pk}",
            title=format_lazy(gettext_lazy("Assigned assessment: {value0}"), value0=f"{item.control.code}"),
            message=format_lazy(
                gettext_lazy("The {value0} campaign is due on {value1}."),
                value0=f"{campaign.name}",
                value1=localized_date(due_date),
            ),
            link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
            about=assessment,
        )
    return campaign


@program_write("campaign")
@transaction.atomic
def cancel_campaign(
    campaign: AssessmentCampaign,
    actor,
    *,
    reason: str,
) -> AssessmentCampaign:
    campaign = (
        AssessmentCampaign.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=campaign.pk)
    )
    if not can_manage_program(actor, campaign.program, action="delete"):
        raise ValidationError(gettext("The user cannot cancel this campaign."))
    if campaign.status not in {CampaignStatus.DRAFT, CampaignStatus.ACTIVE}:
        raise ValidationError(gettext("Only open campaigns can be cancelled."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the cancellation."))
    open_items = list(campaign.assessments.exclude(state__in=CLOSED_ASSESSMENT_STATES))
    has_pool_submitted = any(
        item.state == AssessmentState.SUBMITTED and unassigned(item, "reviewer") for item in open_items
    )
    campaign.status = CampaignStatus.CANCELLED
    campaign.cancelled_by = actor
    campaign.cancelled_at = timezone.now()
    campaign.cancellation_reason = reason
    campaign.save(
        update_fields=[
            "status",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
            "updated_at",
        ]
    )
    for item in open_items:
        settle_notifications(f"compliance-submitted:{item.pk}:")
        settle_requests(request_subject(item))
    AuditEvent.append(
        action="COMPLIANCE_CAMPAIGN_CANCELLED",
        object_type="compliance.assessmentcampaign",
        object_id=str(campaign.pk),
        actor=actor,
        after={"status": CampaignStatus.CANCELLED, "reason": reason},
    )
    from work.reconciliation import reconcile_responsibilities

    # Executor and reviewer tasks derive from assessments of running campaigns; close them now.
    people = set()
    for item in campaign.assessments.select_related("executor_holder", "reviewer_holder"):
        people |= _assessment_people(item)
    if has_pool_submitted:
        people.update(_program_reviewers(campaign.program).values_list("pk", flat=True))
        people.update(
            reviewer_queryset(
                roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
                unit_id=campaign.program.unit_id,
                people_only=False,
            ).values_list("pk", flat=True)
        )
    reconcile_responsibilities(people - {None})
    return campaign


@program_write("assessment")
@transaction.atomic
def _reassign_assessment(assessment: ControlAssessment, actor, user, *, field: str, reason: str):
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "program_control__control")
        .get(pk=assessment.pk)
    )
    program = assessment.campaign.program
    if not can_manage_program(actor, program, action="reassign"):
        raise ValidationError(gettext("You cannot reassign this responsibility."))
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if assessment.state == AssessmentState.APPROVED:
        raise ValidationError(gettext("Approved evaluations are immutable."))
    if assessment.state == AssessmentState.REMOVED:
        raise ValidationError(gettext("Removed assessments are kept for history only."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    picked = user
    holder = picked if isinstance(picked, Holder) else None
    person = picked if holder is None else None
    if holder is not None and holder.position_id:
        person = get_user_model().objects.filter(pk=resolved_user_id(holder)).first()
        if person is None:
            raise ValidationError(gettext("No one occupies this position or the seats above it."))
    if holder is not None and holder.role_id:
        capability, action = (
            (CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute")
            if field == "executor"
            else (CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review")
        )
        if not role_grants(holder, capability, action, str(program.unit_id or "")):
            raise ValidationError(
                gettext("The role doesn't grant this responsibility in the program's unit.")
            )
        if not active_role_user_ids(holder):
            raise ValidationError(gettext("No active user holds this role in the unit."))
        if field == "executor" and not role_has_program_executor(holder, program):
            raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    if field == "executor":
        if person is not None and not (person.is_active and can_execute_program(person, program)):
            raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
        conflict = _same_or_overlapping_party(
            person,
            holder,
            assessment.reviewer,
            assessment.reviewer_holder,
            submitted_by_id=assessment.submitted_by_id
            if assessment.state == AssessmentState.SUBMITTED
            else None,
        )
    else:
        if person is not None and not (person.is_active and can_review_program(person, program)):
            raise ValidationError(
                gettext(
                    "The reviewer shall have the role of Conformity Manager within the scope of the program."
                )
            )
        conflict = _same_or_overlapping_party(
            assessment.executor,
            assessment.executor_holder,
            person,
            holder,
            submitted_by_id=assessment.submitted_by_id,
        )
    # Separation of duties applies per control assessment: the reviewer cannot run the same control.
    if conflict:
        raise ValidationError(gettext("The reviewer cannot run a campaign control."))
    previous_id = assignee_ref(getattr(assessment, f"{field}_holder") or getattr(assessment, field))
    previous_people = _assessment_people(assessment)
    set_assignee(assessment, field, picked)
    assessment.updated_at = timezone.now()
    # save() rejects SUBMITTED -> SUBMITTED, and a submitted assessment is exactly the one whose
    # reviewer needs replacing; write the field directly and synchronize the tasks the signal would.
    ControlAssessment.objects.filter(pk=assessment.pk).update(
        **{
            f"{field}_id": getattr(assessment, f"{field}_id"),
            f"{field}_holder": holder,
            "updated_at": assessment.updated_at,
        }
    )
    from work.reconciliation import reconcile_responsibilities

    if reconcile_responsibilities((previous_people | _assessment_people(assessment)) - {None})["failures"]:
        raise ValidationError(
            gettext("The responsibility was saved, but your core task could not be synchronized.")
        )
    excluded = (
        excluded_assessment_reviewer_ids(
            assessment.executor_id, assessment.executor_holder, assessment.submitted_by_id
        )
        if field == "reviewer"
        else ()
    )
    notify_holders(
        assessment,
        field,
        exclude_user_ids=excluded,
        key=f"compliance-reassigned:{assessment.pk}:{assessment.updated_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Assigned assessment: {value0}"), value0=f"{assessment.program_control.control.code}"
        ),
        message=reason,
        link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
        about=assessment,
    )
    record_transition(
        assessment,
        actor,
        "REASSIGN",
        metadata={"field": field, "from": previous_id, "to": assignee_ref(picked), "reason": reason},
    )
    return assessment


def _complete_if_done(campaign) -> bool:
    """Close a running campaign once nothing is open: completed with approvals, else cancelled."""
    campaign = AssessmentCampaign.objects.select_for_update(of=("self",)).get(pk=campaign.pk)
    if (
        campaign.status != CampaignStatus.ACTIVE
        or campaign.assessments.exclude(state__in=CLOSED_ASSESSMENT_STATES).exists()
    ):
        return False
    if campaign.assessments.filter(state=AssessmentState.APPROVED).exists():
        campaign.status = CampaignStatus.COMPLETED
        campaign.completed_at = timezone.now()
        campaign.save(update_fields=["status", "completed_at", "updated_at"])
    else:
        # Every assessment was removed: nothing was assessed, so the campaign didn't happen.
        campaign.status = CampaignStatus.CANCELLED
        campaign.cancelled_at = timezone.now()
        campaign.cancellation_reason = gettext("All assessments were removed.")
        campaign.save(update_fields=["status", "cancelled_at", "cancellation_reason", "updated_at"])
    return True


def _advance_next_due(assessment: ControlAssessment, start: date, *, only_due: bool = False) -> None:
    """Move the control's next cycle on the assessed row and on the program's active and draft
    rows, so a campaign from an earlier revision or a pending draft doesn't reschedule it.
    Unit programs that adopted the active revision inherit a CENTRAL control's cycle too."""
    item = assessment.program_control
    live = [BaselineState.ACTIVE, BaselineState.DRAFT]
    rows = ProgramControl.objects.filter(
        Q(pk=item.pk)
        | Q(
            baseline__program_id=assessment.campaign.program_id,
            baseline__state__in=live,
            control__code=item.control.code,
        )
        | Q(
            baseline__parent_revision__program_id=assessment.campaign.program_id,
            baseline__parent_revision__state=BaselineState.ACTIVE,
            baseline__state__in=live,
            execution_mode=ExecutionMode.CENTRAL,
            control__code=item.control.code,
        )
    )
    if only_due:
        rows = rows.filter(next_due__lte=start)
    for row_pk, cadence in rows.values_list("pk", "cadence"):
        ProgramControl.objects.filter(pk=row_pk).update(
            next_due=next_due_date(cadence, start), updated_at=timezone.now()
        )


def _remove(assessment: ControlAssessment, actor, reason: str) -> None:
    was_pool_submitted = assessment.state == AssessmentState.SUBMITTED and unassigned(assessment, "reviewer")
    people = _assessment_people(assessment)
    assessment.state = AssessmentState.REMOVED
    assessment.removed_by = actor
    assessment.removed_at = timezone.now()
    assessment.removal_reason = reason
    assessment.save(update_fields=["state", "removed_by", "removed_at", "removal_reason", "updated_at"])
    record_transition(assessment, actor, "REMOVE", metadata={"reason": reason})
    settle_notifications(f"compliance-submitted:{assessment.pk}:")
    settle_requests(request_subject(assessment))
    # Removal skips this cycle: the daily recurrence must not bring the control straight back.
    _advance_next_due(assessment, timezone.localdate(), only_due=True)
    from work.reconciliation import reconcile_responsibilities

    if was_pool_submitted:
        program = assessment.campaign.program
        people.update(_program_reviewers(program).values_list("pk", flat=True))
        people.update(
            reviewer_queryset(
                roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,),
                unit_id=program.unit_id,
                people_only=False,
            ).values_list("pk", flat=True)
        )
    # The executor and reviewer tasks derive from open assessments; this closes them.
    reconcile_responsibilities(people)


@program_write("assessment")
@transaction.atomic
def remove_assessment(assessment: ControlAssessment, actor, *, reason: str) -> ControlAssessment:
    """Take a control out of a running campaign, keeping the record and its reason for history."""
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program")
        .get(pk=assessment.pk)
    )
    if not can_manage_program(actor, assessment.campaign.program, action="delete"):
        raise ValidationError(gettext("You cannot remove assessments from this campaign."))
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if assessment.state in CLOSED_ASSESSMENT_STATES:
        raise ValidationError(gettext("Only open assessments can be removed."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the removal."))
    _remove(assessment, actor, reason)
    _complete_if_done(assessment.campaign)
    return assessment


@program_write("campaign")
@transaction.atomic
def close_campaign_with_open_items(campaign: AssessmentCampaign, actor, *, reason: str) -> AssessmentCampaign:
    """Complete a campaign whose remaining assessments won't be finished; they are removed with the reason."""
    campaign = (
        AssessmentCampaign.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=campaign.pk)
    )
    if not can_manage_program(actor, campaign.program, action="update"):
        raise ValidationError(gettext("You cannot close this campaign."))
    if campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Explain why the campaign closes with open assessments."))
    open_items = list(
        campaign.assessments.exclude(state__in=CLOSED_ASSESSMENT_STATES).select_for_update(of=("self",))
    )
    if not campaign.assessments.filter(state=AssessmentState.APPROVED).exists():
        raise ValidationError(
            gettext("No assessment was approved; cancel the campaign instead of closing it.")
        )
    for assessment in open_items:
        _remove(assessment, actor, reason)
    campaign.closure_note = reason
    campaign.save(update_fields=["closure_note", "updated_at"])
    _complete_if_done(campaign)
    AuditEvent.append(
        action="COMPLIANCE_CAMPAIGN_CLOSED_WITH_OPEN_ITEMS",
        object_type="compliance.assessmentcampaign",
        object_id=str(campaign.pk),
        actor=actor,
        after={"status": campaign.status, "removed": len(open_items), "reason": reason},
    )
    return campaign


def reassign_assessment_executor(assessment: ControlAssessment, actor, executor, *, reason: str):
    return _reassign_assessment(assessment, actor, executor, field="executor", reason=reason)


def reassign_assessment_reviewer(assessment: ControlAssessment, actor, reviewer, *, reason: str):
    return _reassign_assessment(assessment, actor, reviewer, field="reviewer", reason=reason)


@program_write("assessment")
@transaction.atomic
def add_assessment_test(assessment: ControlAssessment, actor, test_id) -> TestExecution:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program")
        .get(pk=assessment.pk)
    )
    # Tests are fixed when the campaign starts; adding one later changes scope, so it stays with the manager.
    if not can_manage_program(actor, assessment.campaign.program, action="create"):
        raise ValidationError(gettext("Only the program manager can add tests after the campaign starts."))
    if assessment.campaign.status != CampaignStatus.ACTIVE or assessment.state not in {
        AssessmentState.DRAFT,
        AssessmentState.IN_PROGRESS,
        AssessmentState.RETURNED,
    }:
        raise ValidationError(gettext("Tests can no longer be added to this assessment."))
    test = ControlTest.objects.filter(
        pk=test_id,
        program_control_id=assessment.program_control_id,
        active=True,
    ).first()
    if test is None:
        raise ValidationError(gettext("Select an active test of this assessment's control."))
    if not approved_procedure(test):
        raise ValidationError(
            gettext("Only tests with an approved procedure can be added to the assessment.")
        )
    if assessment.test_runs.filter(test=test).exists():
        raise ValidationError(gettext("This test has already been added to the assessment."))
    return TestExecution.objects.create(
        assessment=assessment,
        test=test,
        revision=test.approved_revision,
        test_snapshot=test_snapshot(test),
    )


def assessment_submission_issues(
    assessment: ControlAssessment, *, require_risk_for_deficiency: bool = True
) -> list[str]:
    issues = []
    runs = list(assessment.test_runs.all())
    not_applicable = assessment.result == ConformityResult.NOT_APPLICABLE
    pending_tests = any(not (run.result or run.skip_reason.strip()) for run in runs)
    if (
        not not_applicable
        and not pending_tests
        and not any(run.result in TestResult.values for run in runs)
        and not (assessment.examination_notes.strip() or assessment.interview_notes.strip())
    ):
        issues.append(
            Issue(
                gettext("Document an examination, an interview or a completed test before submitting."),
                anchor="assessment-methods",
            )
        )
    if assessment.result not in ConformityResult.values or (
        not not_applicable and assessment.actual_maturity is None
    ):
        issues.append(
            Issue(gettext("Report the overall result and current maturity."), anchor="assessment-conclusion")
        )
    if (
        assessment.result in {ConformityResult.CONFORMS, ConformityResult.PARTIAL}
        and not assessment.evidence.filter(
            Q(valid_until__isnull=True) | Q(valid_until__gte=timezone.localdate())
        ).exists()
    ):
        issues.append(
            Issue(
                gettext(
                    "A compliant or partial result requires at least one piece of evidence that has not expired."
                ),
                anchor="assessment-evidence",
            )
        )
    if (
        assessment.result
        in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING, ConformityResult.NOT_APPLICABLE}
        and not assessment.justification.strip()
    ):
        issues.append(
            Issue(
                gettext("Report the deficiency observed, or the justification for a not applicable result."),
                anchor="assessment-conclusion",
            )
        )
    if pending_tests:
        issues.append(
            Issue(
                gettext("Record a result or a reason to skip for each planned test."),
                anchor="assessment-tests",
            )
        )
    failed = any(run.result == TestResult.FAIL for run in runs)
    if assessment.result == ConformityResult.CONFORMS and failed:
        issues.append(
            Issue(
                gettext("All completed tests must have passed for a compliant result."),
                anchor="assessment-tests",
            )
        )

    if any(run.result and run.result not in TestResult.values for run in runs):
        issues.append(
            Issue(gettext("Select Pass or Fail for all tests before submitting."), anchor="assessment-tests")
        )
    deficient = assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
    if (failed or (require_risk_for_deficiency and deficient)) and not assessment.risks.exists():
        if not (assessment.risk_triage_reason.strip() and assessment.risk_triage_due_date):
            issues.append(
                Issue(
                    gettext("Link at least one risk or request risk triage with a reason and deadline."),
                    anchor="assessment-conclusion",
                )
            )
        elif require_risk_for_deficiency and assessment.risk_triage_due_date < timezone.localdate():
            issues.append(
                Issue(
                    gettext("The risk triage deadline must be today or later."),
                    anchor="assessment-risk-triage",
                )
            )
    return issues + objective_submission_issues(assessment, runs) + retest_submission_issues(assessment)


def validate_assessment_result(
    assessment: ControlAssessment, *, require_risk_for_deficiency: bool = True
) -> None:
    issues = assessment_submission_issues(assessment, require_risk_for_deficiency=require_risk_for_deficiency)
    if issues:
        raise ValidationError(issues)


ASSESSMENT_STEPS = (gettext_lazy("Execute"), gettext_lazy("Review"), gettext_lazy("Approved"))


def assessment_next_action(assessment: ControlAssessment, *, can_execute: bool = False) -> dict:
    """Who acts next on the evaluation; while it is open, what still blocks its submission."""
    if archived(assessment):
        return {"action": gettext("Read only — program archived."), "responsible": "", "step": 0}
    from core.issues import Issue

    if assessment.state == AssessmentState.APPROVED:
        return {"action": gettext("Evaluation approved"), "responsible": "", "step": 4}
    if assessment.state == AssessmentState.REMOVED or assessment.campaign.status != CampaignStatus.ACTIVE:
        return {
            "action": gettext("No action: the evaluation is kept for history"),
            "responsible": "",
            "step": 0,
        }
    if assessment.state == AssessmentState.SUBMITTED:
        reviewer = holder_label(assessment, "reviewer") or gettext("Second-line compliance reviewers")
        return {"action": gettext("Review the evaluation"), "responsible": reviewer, "step": 2}
    action = (
        gettext("Address the return and submit the evaluation again")
        if assessment.state == AssessmentState.RETURNED
        else gettext("Execute and submit the evaluation by {value0}").format(
            value0=localized_date(assessment.due_date)
        )
    )
    # Only the executor can fix the gaps: the checklist, with links to the execution page, is theirs;
    # everyone else is told whom the assessment waits for.
    url = reverse("compliance:assessment-execute", kwargs={"pk": assessment.pk})
    return {
        "action": action,
        "responsible": holder_label(assessment, "executor"),
        "step": 1,
        "pending": [
            Issue(issue, url=f"{url}#{issue.anchor}") for issue in assessment_submission_issues(assessment)
        ]
        if can_execute
        else [],
    }


def campaign_next_action(campaign: AssessmentCampaign, assessments) -> dict:
    """Who acts now on the campaign: the executors while assessments are with them, then the reviewers."""
    if archived(campaign):
        return {"action": gettext("Read only — program archived."), "responsible": "", "step": 0}
    from core.issues import Issue

    if campaign.status != CampaignStatus.ACTIVE:
        step = len(ASSESSMENT_STEPS) + 1 if campaign.status == CampaignStatus.COMPLETED else 0
        return {"action": campaign.get_status_display(), "responsible": "", "step": step}
    open_items = [item for item in assessments if item.state not in CLOSED_ASSESSMENT_STATES]
    executing = [item for item in open_items if item.state in ASSESSMENT_EXECUTOR_STATES]
    # ponytail: names everyone who acts now; a campaign spread over many people gets a long line.
    responsible = ", ".join(
        dict.fromkeys(
            holder_label(item, "executor" if item.state in ASSESSMENT_EXECUTOR_STATES else "reviewer")
            or gettext("Second-line compliance reviewers")
            for item in executing or open_items
        )
    )
    deadline = localized_date(campaign.due_date)
    action = (
        gettext("Deadline passed on {value0}: finish the open assessments").format(value0=deadline)
        if open_items and campaign.due_date < timezone.localdate()
        else gettext("Execute and review the assessments by {value0}").format(value0=deadline)
    )
    # Each open state links to the assessment list filtered to it.
    url = reverse("compliance:assessment-list")
    counts = {state: sum(item.state == state for item in open_items) for state in AssessmentState.values}
    return {
        "action": action,
        "responsible": responsible,
        "step": 1 if executing else 2,
        "pending": [
            Issue(
                f"{AssessmentState(state).label}: {count}", url=f"{url}?campaign={campaign.pk}&state={state}"
            )
            for state, count in counts.items()
            if count
        ],
    }


@program_write("assessment")
@transaction.atomic
def submit_assessment(assessment: ControlAssessment, actor) -> ControlAssessment:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "executor", "reviewer", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if not holds(actor, assessment, "executor"):
        raise ValidationError(gettext("Only the assigned assessor may submit the assessment."))
    if not can_execute_assessment(actor, assessment):
        raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    if assessment.state not in {AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED}:
        raise ValidationError(gettext("The assessment cannot be submitted."))
    validate_assessment_result(assessment)
    keep_triage = assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING} or (
        assessment.test_runs.filter(result=TestResult.FAIL).exists()
    )
    if not keep_triage or assessment.risks.exists():
        assessment.risk_triage_reason = ""
        assessment.risk_triage_due_date = None
    assessment.state = AssessmentState.SUBMITTED
    assessment.submitted_by = actor
    assessment.submitted_at = timezone.now()
    assessment.review_notes = ""
    assessment.save(
        update_fields=[
            "state",
            "submitted_by",
            "submitted_at",
            "review_notes",
            "risk_triage_reason",
            "risk_triage_due_date",
            "updated_at",
        ]
    )
    record_transition(assessment, actor, "SUBMIT")
    # The assessment and any return of it are answered; the reviewers' turn starts.
    settle_requests(request_subject(assessment))
    reviewers = (
        holder_users(assessment, "reviewer")
        if not unassigned(assessment, "reviewer")
        else _program_reviewers(assessment.campaign.program)
    )
    excluded = excluded_assessment_reviewer_ids(
        assessment.executor_id, assessment.executor_holder, assessment.submitted_by_id
    )
    for reviewer in reviewers:
        if reviewer.pk in excluded:
            continue
        notify(
            reviewer,
            key=(f"compliance-submitted:{assessment.pk}:{assessment.submitted_at.isoformat()}:{reviewer.pk}"),
            title=format_lazy(
                gettext_lazy("Assessment submitted: {value0}"),
                value0=f"{assessment.program_control.control.code}",
            ),
            message=format_lazy(
                gettext_lazy("{value0} submitted the assessment for review."),
                value0=actor.get_full_name() or actor.get_username(),
            ),
            link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
            about=assessment,
        )
    _reconcile_review_pool(assessment)
    return assessment


ASSESSMENT_RETURN_SECTIONS = {
    "conclusion": gettext_lazy("Conclusion and risks"),
    "methods": gettext_lazy("Examination and interview"),
    "tests": gettext_lazy("Test results"),
    "objectives": gettext_lazy("SCF assessment objectives"),
    "retest": gettext_lazy("Finding retest"),
    "evidence": gettext_lazy("Evidence"),
}


def _assessment_section_digests(assessment):
    retest = getattr(assessment, "finding_retest", None)
    return {
        "conclusion": digest(
            [
                assessment.result,
                assessment.actual_maturity,
                assessment.justification,
                list(assessment.risks.order_by("pk").values_list("pk", flat=True)),
            ]
            + (
                [assessment.risk_triage_reason, assessment.risk_triage_due_date]
                if assessment.risk_triage_reason or assessment.risk_triage_due_date
                else []
            )
        ),
        "methods": digest([assessment.examination_notes, assessment.interview_notes]),
        "tests": digest(
            [
                [pk, result, notes, skip_reason] if skip_reason else [pk, result, notes]
                for pk, result, notes, skip_reason in assessment.test_runs.order_by("pk").values_list(
                    "pk", "result", "notes", "skip_reason"
                )
            ]
        ),
        "objectives": digest(assessment.objective_results),
        "retest": digest(
            [retest.corrected_at, retest.tested_at, retest.result, retest.notes, retest.evidence_id]
            if retest
            else []
        ),
        "evidence": digest(
            list(assessment.evidence.order_by("pk").values_list("pk", "sha256", "valid_until"))
        ),
    }


def assessment_return_context(assessment):
    if not assessment.review_notes:
        return None
    returned = (
        AuditEvent.objects.filter(
            object_type=assessment._meta.label_lower,
            object_id=str(assessment.pk),
            action="WORKFLOW_RETURN",
        )
        .order_by("-id")
        .values_list("metadata", flat=True)
        .first()
        or {}
    )
    before = returned.get("sections")
    current = _assessment_section_digests(assessment) if before else {}
    if before:
        # Returns recorded before methods and objectives used the same digest for the original sections.
        before = {"methods": digest(["", ""]), "objectives": digest([]), "retest": digest([]), **before}
    return {
        "section": returned.get("section"),
        "has_comparison": bool(before),
        "sections": [
            {"key": key, "label": label, "changed": before and before.get(key) != current[key]}
            for key, label in ASSESSMENT_RETURN_SECTIONS.items()
            if key != "retest" or hasattr(assessment, "finding_retest")
        ],
    }


@program_write("assessment")
@transaction.atomic
def return_assessment(assessment: ControlAssessment, actor, notes: str, *, section="") -> ControlAssessment:
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related(
            "campaign__program",
            "executor",
            "executor_holder",
            "reviewer",
            "reviewer_holder",
            "program_control__control",
        )
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if assessment.state != AssessmentState.SUBMITTED:
        raise ValidationError(gettext("Only submitted assessments can be returned."))
    if actor.pk == assessment.submitted_by_id or holds(actor, assessment, "executor"):
        raise ValidationError(gettext("The assessor may not review their own assessment."))
    if not can_review_program(
        actor,
        assessment.campaign.program,
        action="review",
    ):
        raise ValidationError(gettext("You cannot review assessments in this scope."))
    if not unassigned(assessment, "reviewer") and not holds(actor, assessment, "reviewer"):
        raise ValidationError(gettext("The assessment is assigned to another reviewer."))
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "review",
        unit_id=str(assessment.campaign.program.unit_id or ""),
    ):
        raise ValidationError(gettext("You may not review assessments in this scope."))
    if not notes.strip():
        raise ValidationError(gettext("Provide a reason for returning this item."))
    if section and section not in ASSESSMENT_RETURN_SECTIONS:
        raise ValidationError(gettext("Select a valid assessment section."))
    assessment.state = AssessmentState.RETURNED
    assessment.review_notes = notes
    assessment.save(update_fields=["state", "review_notes", "updated_at"])
    # submit_assessment clears review_notes; the trail keeps every return for the review history.
    record_transition(
        assessment,
        actor,
        "RETURN",
        metadata={"notes": notes, "section": section, "sections": _assessment_section_digests(assessment)},
    )
    settle_notifications(f"compliance-submitted:{assessment.pk}:")
    settle_requests(request_subject(assessment))
    _reconcile_review_pool(assessment)
    notify_holders(
        assessment,
        "executor",
        key=f"compliance-returned:{assessment.pk}:{assessment.updated_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Returned assessment: {value0}"), value0=f"{assessment.program_control.control.code}"
        ),
        message=notes,
        link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
        severity=NotificationSeverity.WARNING,
        about=assessment,
    )
    return assessment


@program_write("assessment")
@transaction.atomic
def withdraw_assessment(assessment: ControlAssessment, actor, *, reason: str) -> ControlAssessment:
    """Let the executor pull a SUBMITTED evaluation back for adjustments,
    without waiting on a reviewer. Mirrors withdraw_plan_revision: only the
    submitter, only from the pending-review state, reason required."""
    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related("campaign__program", "executor", "reviewer", "program_control__control")
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if not holds(actor, assessment, "executor"):
        raise ValidationError(gettext("Only the assigned assessor may withdraw the assessment."))
    if not can_execute_program(actor, assessment.campaign.program):
        raise ValidationError(gettext("The assessor may not perform the assessment in this scope."))
    if assessment.state != AssessmentState.SUBMITTED:
        raise ValidationError(gettext("Only submitted assessments can be withdrawn."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the withdrawal."))
    # The reason lives in the audit trail and the reviewer's notification; review_notes stays the reviewer's.
    assessment.state = AssessmentState.RETURNED
    assessment.save(update_fields=["state", "updated_at"])
    _reconcile_review_pool(assessment)
    if not unassigned(assessment, "reviewer"):
        notify_holders(
            assessment,
            "reviewer",
            key=f"compliance-withdrawn:{assessment.pk}:{assessment.updated_at.isoformat()}",
            title=format_lazy(
                gettext_lazy("Assessment withdrawn: {value0}"),
                value0=f"{assessment.program_control.control.code}",
            ),
            message=reason,
            link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
        )
    record_transition(assessment, actor, "ASSESSMENT_WITHDRAW", metadata={"reason": reason})
    settle_notifications(f"compliance-submitted:{assessment.pk}:")
    settle_requests(request_subject(assessment))
    return assessment


@program_write("assessment")
@transaction.atomic
def approve_assessment(
    assessment: ControlAssessment,
    actor,
    notes: str = "",
    *,
    finding_details=None,
    action_details=None,
) -> ControlAssessment:
    from compliance.services.findings import create_finding_action

    assessment = (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .select_related(
            "campaign__program",
            "executor",
            "executor_holder",
            "reviewer",
            "reviewer_holder",
            "program_control__control",
        )
        .get(pk=assessment.pk)
    )
    if assessment.campaign.status != CampaignStatus.ACTIVE:
        raise ValidationError(gettext("The campaign is not running."))
    if assessment.state != AssessmentState.SUBMITTED:
        raise ValidationError(gettext("Only submitted assessments can be approved."))
    if actor.pk == assessment.submitted_by_id or holds(actor, assessment, "executor"):
        raise ValidationError(gettext("The assessor may not approve their own assessment."))
    if not can_review_program(
        actor,
        assessment.campaign.program,
        action="approve",
    ):
        raise ValidationError(gettext("You cannot review assessments in this scope."))
    if not unassigned(assessment, "reviewer") and not holds(actor, assessment, "reviewer"):
        raise ValidationError(gettext("The assessment is assigned to another reviewer."))
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "approve",
        unit_id=str(assessment.campaign.program.unit_id or ""),
    ):
        raise ValidationError(gettext("You may not approve assessments in this scope."))
    has_finding = (
        assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
        or assessment.test_runs.filter(result=TestResult.FAIL).exists()
    )
    if finding_details or action_details:
        if not has_finding or not can_coordinate_findings(
            actor,
            assessment.campaign.program,
            action="create",
        ):
            raise ValidationError(
                gettext(
                    "The referral requires permission to coordinate findings and an assessment with deficiencies."
                )
            )
        if finding_details and set(finding_details) - {"severity", "remediation_due_date"}:
            raise ValidationError(gettext("Invalid fields to forward the finding."))
    # Pending reviews from before the risk requirement retain their original validation.
    validate_assessment_result(assessment, require_risk_for_deficiency=False)
    now = timezone.now()
    assessment.state = AssessmentState.APPROVED
    assessment.approved_by = actor
    assessment.approved_at = now
    assessment.review_notes = notes
    assessment.save(update_fields=["state", "approved_by", "approved_at", "review_notes", "updated_at"])
    record_transition(assessment, actor, "APPROVE", metadata={"notes": notes})
    settle_notifications(f"compliance-submitted:{assessment.pk}:")
    settle_requests(request_subject(assessment))
    _reconcile_review_pool(assessment)
    if has_finding:
        owner = assessment.program_control.owner
        owner_holder = assessment.program_control.owner_holder  # a position or role keeps answering
        program_unit = str(assessment.campaign.program.unit_id or "")
        if owner_holder is not None and owner_holder.role_id:
            if not role_grants(
                owner_holder, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "create", program_unit
            ) or not active_role_user_ids(owner_holder):
                owner_holder = None
        elif not (
            owner is not None
            and owner.is_active
            and not owner.is_superuser
            and has_action_capability(
                owner,
                CapabilityCode.COMPLIANCE_FINDINGS_MANAGE,
                "create",
                unit_id=program_unit,
            )
        ):
            owner, owner_holder = None, None
        finding, created = ComplianceFinding.objects.get_or_create(
            assessment=assessment,
            defaults={
                "program": assessment.campaign.program,
                "title": f"{assessment.program_control.control.code} — {assessment.get_result_display()}",
                "description": assessment.justification or assessment.program_control.control.title,
                "owner": owner,
                "owner_holder": owner_holder,
            },
        )
        assessment_risks = list(assessment.risks.all())
        if assessment_risks:
            from compliance.services.findings import link_finding_risks

            link_finding_risks(finding, actor, assessment_risks)
        if finding_details:
            for field, value in finding_details.items():
                setattr(finding, field, value)
            finding.full_clean()
            finding.save()
        from compliance.services.dispositions import create_pending

        create_pending(finding, actor)
        if action_details:
            create_finding_action(finding=finding, actor=actor, **action_details)
        if created:
            from compliance.services.findings import sync_owner_task, sync_risk_triage_task

            sync_owner_task(finding, actor)
            sync_risk_triage_task(finding, actor)
            if not unassigned(finding, "owner"):
                notify_holders(
                    finding,
                    "owner",
                    key=f"compliance-finding-assigned:{finding.pk}:{finding.owner_id}",
                    title=format_lazy(
                        gettext_lazy("Finding control {value0}"),
                        value0=f"{assessment.program_control.control.code}",
                    ),
                    message=gettext_lazy(
                        "As the Control Owner, be aware of the finding and provide your solution."
                    ),
                    link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
                    about=finding,
                )
    _advance_next_due(assessment, timezone.localdate(assessment.approved_at))
    _complete_if_done(assessment.campaign)
    notify_holders(
        assessment,
        "executor",
        key=f"compliance-approved:{assessment.pk}",
        title=format_lazy(
            gettext_lazy("Approved assessment: {value0}"), value0=f"{assessment.program_control.control.code}"
        ),
        message=gettext_lazy("The result was approved and became immutable."),
        link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
    )
    return assessment


def next_due_date(cadence: str, current: date) -> date | None:
    months = {
        ControlCadence.MONTHLY: 1,
        ControlCadence.QUARTERLY: 3,
        ControlCadence.SEMIANNUAL: 6,
        ControlCadence.ANNUAL: 12,
    }.get(cadence)
    if months is None:
        return None
    month_index = current.month - 1 + months
    year = current.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(current.day, calendar.monthrange(year, month)[1]))


def inherited_result(item: ProgramControl):
    if (
        not item.inherited
        or item.execution_mode != ExecutionMode.CENTRAL
        or not item.baseline.parent_revision_id
    ):
        return None
    if any(exception.effective for exception in item.exceptions.all()):
        return None
    return (
        ControlAssessment.objects.filter(
            program_control__baseline=item.baseline.parent_revision,
            program_control__control=item.control,
            state=AssessmentState.APPROVED,
        )
        .order_by("-approved_at")
        .first()
    )


def exception_request_state(program_control: ProgramControl, exceptions=None):
    """(the approved exception a new request renews, why a request is refused now or "").

    ``exceptions`` are the control's REQUESTED and still valid APPROVED ones, when prefetched.
    """
    today = timezone.localdate()
    if exceptions is None:
        exceptions = program_control.exceptions.filter(
            Q(status=ExceptionStatus.REQUESTED) | Q(status=ExceptionStatus.APPROVED, valid_until__gte=today)
        )
    exceptions = list(exceptions)
    # At most one request awaits decision, renewal or not.
    if any(item.status == ExceptionStatus.REQUESTED for item in exceptions):
        return None, gettext("The control already has a pending or approved exception.")
    current = max(exceptions, key=lambda item: item.valid_until, default=None)
    if current is None:
        return None, ""
    opens = current.valid_until - timedelta(days=EXCEPTION_RENEWAL_WINDOW_DAYS)
    if opens > today:
        return current, gettext(
            "The exception is valid until {value0}; its renewal can be requested from {value1}."
        ).format(value0=localized_date(current.valid_until), value1=localized_date(opens))
    return current, ""


def link_renewals(exceptions) -> list:
    """The exceptions, each with ``renews`` and ``renewed_by``: the approved one a later request extends.

    A renewal is the control's later requested or approved exception (exception_request_state),
    the one revoke_exception takes down with it.
    """
    exceptions = list(exceptions)
    live = {}
    for other in ControlException.objects.filter(
        Q(status=ExceptionStatus.REQUESTED)
        | Q(status=ExceptionStatus.APPROVED, valid_until__gte=timezone.localdate()),
        program_control_id__in={item.program_control_id for item in exceptions},
    ):
        live.setdefault(other.program_control_id, []).append(other)
    for item in exceptions:
        siblings = live.get(item.program_control_id, [])
        later = [other for other in siblings if other.valid_until > item.valid_until]
        earlier = [
            other
            for other in siblings
            if other.status == ExceptionStatus.APPROVED and other.valid_until < item.valid_until
        ]
        # The latest one, as the revocation notice names it.
        item.renewed_by = (
            max(later, key=lambda other: other.valid_until)
            if item.status == ExceptionStatus.APPROVED and later
            else None
        )
        item.renews = (
            max(earlier, key=lambda other: other.valid_until)
            if item.status in {ExceptionStatus.APPROVED, ExceptionStatus.REQUESTED} and earlier
            else None
        )
    return exceptions


@program_write("program_control")
@transaction.atomic
def request_exception(
    program_control: ProgramControl,
    actor,
    *,
    justification: str,
    compensating_controls: str,
    valid_until: date,
) -> ControlException:
    from work.project_services import lock_graph

    # Graph, then audit before the control row, as ProgramControl.save and the recurrence do.
    lock_graph()
    AuditEvent.lock_trail()
    program_control = (
        ProgramControl.objects.select_for_update(of=("self",))
        .select_related("baseline__program", "control")
        .get(pk=program_control.pk)
    )
    if not can_manage_program(actor, program_control.baseline.program, action="create"):
        raise ValidationError(gettext("The user cannot request exceptions in this scope."))
    _ensure_exception_target(program_control)
    renewed, refusal = exception_request_state(program_control)
    if refusal:
        raise ValidationError(refusal)
    # A renewal takes over the day after the current exception ends.
    if renewed and valid_until <= renewed.valid_until:
        raise ValidationError(
            {
                "valid_until": gettext(
                    "The renewal must end after the current exception, valid until {value0}."
                ).format(value0=localized_date(renewed.valid_until))
            }
        )
    exception = ControlException(
        program_control=program_control,
        justification=justification.strip(),
        compensating_controls=compensating_controls.strip(),
        valid_until=valid_until,
        requested_by=actor,
    )
    exception.full_clean()
    exception.save()
    from governance.services.grc_work import pending_task

    for decider in reviewer_queryset(
        roles=_EXCEPTION_DECIDER_ROLES, unit_id=None, exclude_user_ids={actor.pk}
    ):
        notify(
            decider,
            key=f"compliance-exception-requested:{exception.pk}:{decider.pk}",
            title=format_lazy(
                gettext_lazy("Exception requested: {value0}"), value0=f"{program_control.control.code}"
            ),
            message=exception.justification,
            link=reverse("compliance:program-detail", kwargs={"pk": program_control.baseline.program_id})
            + f"#exception-{exception.pk}",
            about=exception,
        )
    pending_task(
        exception,
        required_capability=action_capability_candidates(
            CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve"
        )[0],
        title=format_lazy("{}: {}", gettext_lazy("Decide exception request"), program_control.control.code),
        url=reverse("compliance:program-detail", kwargs={"pk": program_control.baseline.program_id}),
        unit_id=None,
    )
    return exception


@program_write("exception")
@transaction.atomic
def revoke_exception(exception: ControlException, actor, *, reason: str) -> ControlException:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    exception = (
        ControlException.objects.select_for_update(of=("self",))
        .select_related("requested_by", "program_control__baseline__program", "program_control__control")
        .get(pk=exception.pk)
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the revocation."))
    if exception.status == ExceptionStatus.REQUESTED:
        if actor.pk != exception.requested_by_id:
            raise ValidationError(gettext("Only the requester can withdraw this request."))
        withdrawal = True
    elif exception.status == ExceptionStatus.APPROVED:
        if not has_action_capability(actor, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve", unit_id=""):
            raise ValidationError(
                gettext(
                    "Only a global second-line reviewer other than the requester can revoke the exception."
                )
            )
        if actor.pk == exception.requested_by_id:
            raise ValidationError(gettext("The applicant may not decide his own exception."))
        withdrawal = False
    else:
        raise ValidationError(gettext("Only requested or approved exceptions can be revoked."))
    # A renewal only extends the revoked exception: it falls with it. Lock it before the first
    # save takes the audit trail, as decide_exception locks it before its own save.
    renewals = (
        []
        if withdrawal
        else list(
            ControlException.objects.select_for_update(of=("self",))
            .select_related("requested_by")
            .filter(
                program_control_id=exception.program_control_id,
                status__in=[ExceptionStatus.APPROVED, ExceptionStatus.REQUESTED],
                valid_until__gt=exception.valid_until,
            )
        )
    )
    exception.status = ExceptionStatus.REVOKED
    exception.decided_by = actor
    exception.decided_at = timezone.now()
    exception.decision_notes = reason
    exception.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated_at"])
    from governance.services.grc_work import finish_task

    finish_task(exception)
    settle_notifications(f"compliance-exception-requested:{exception.pk}:")
    record_transition(exception, actor, "WITHDRAW" if withdrawal else "REVOKE", metadata={"reason": reason})
    link = reverse("compliance:program-detail", kwargs={"pk": exception.program_control.baseline.program_id})
    title = format_lazy(
        gettext_lazy("Exception {value0}: {value1}"),
        value0=localized_choice_label(exception, "status", lower=True),
        value1=exception.program_control.control.code,
    )
    message = reason
    if renewals:
        message = format_lazy(
            gettext_lazy("{value0} Its renewal until {value1} was revoked with it."),
            value0=reason,
            value1=localized_date(max(renewal.valid_until for renewal in renewals)),
        )
    for renewal in renewals:
        renewal.status = ExceptionStatus.REVOKED
        renewal.decided_by = actor
        renewal.decided_at = exception.decided_at
        renewal.decision_notes = reason
        renewal.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated_at"])
        finish_task(renewal)
        settle_notifications(f"compliance-exception-requested:{renewal.pk}:")
        record_transition(renewal, actor, "REVOKE", metadata={"reason": reason, "renews": str(exception.pk)})
    # One notice per person: the original's requester usually asked for the renewal too.
    for renewal in {
        renewal.requested_by_id: renewal
        for renewal in renewals
        if renewal.requested_by_id != exception.requested_by_id
    }.values():
        notify(
            renewal.requested_by,
            key=f"compliance-exception:{renewal.pk}:{renewal.status}",
            title=title,
            message=message,
            link=link,
            severity=NotificationSeverity.WARNING,
        )
    if withdrawal:
        for decider in reviewer_queryset(
            roles=_EXCEPTION_DECIDER_ROLES, unit_id=None, exclude_user_ids={actor.pk}
        ):
            notify(
                decider,
                key=f"compliance-exception:{exception.pk}:{exception.status}:{decider.pk}",
                title=title,
                message=reason,
                link=link,
            )
    else:
        notify(
            exception.requested_by,
            key=f"compliance-exception:{exception.pk}:{exception.status}",
            title=title,
            message=message,
            link=link,
            severity=NotificationSeverity.WARNING,
        )
    return exception


def _ensure_exception_target(program_control: ProgramControl) -> None:
    baseline = program_control.baseline
    if (
        baseline.state not in {BaselineState.DRAFT, BaselineState.ACTIVE}
        or baseline.program.status == ProgramStatus.ARCHIVED
    ):
        raise ValidationError(
            gettext("Exceptions apply only to controls of a draft or active baseline of an open program.")
        )


@program_write("exception")
def suspend_excepted_assessments(exception: ControlException, actor) -> None:
    """The exception suspends the control: its open assessments leave their running campaigns."""
    reason = gettext("Exception approved until {value0}.").format(
        value0=localized_date(exception.valid_until)
    )
    for assessment in (
        ControlAssessment.objects.select_for_update(of=("self", "campaign"))
        .filter(
            campaign__program_id=exception.program_control.baseline.program_id,
            program_control__control__code=exception.program_control.control.code,
            campaign__status=CampaignStatus.ACTIVE,
        )
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
        .select_related("campaign")
    ):
        _remove(assessment, actor, reason)
        _complete_if_done(assessment.campaign)


@program_write("exception")
@transaction.atomic
def decide_exception(
    exception: ControlException, actor, *, approve: bool, notes: str = ""
) -> ControlException:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    exception = (
        ControlException.objects.select_for_update(of=("self",))
        .select_related("requested_by", "program_control__baseline__program", "program_control__control")
        .get(pk=exception.pk)
    )
    if not has_action_capability(
        actor,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "approve",
        unit_id="",
    ):
        raise ValidationError(gettext("Only another Global Governance Manager can decide the exception."))
    if exception.status != ExceptionStatus.REQUESTED:
        raise ValidationError(gettext("The exception has already been decided."))
    notes = notes.strip()
    if not approve and not notes:
        raise ValidationError(gettext("Provide a reason for rejecting the exception."))
    if approve:
        _ensure_exception_target(exception.program_control)
    if actor.pk == exception.requested_by_id:
        raise ValidationError(gettext("The applicant may not decide his own exception."))
    if approve and exception.program_control.classification == RequirementClass.MCR:
        raise ValidationError(gettext("An exception cannot suspend the MCR assessment."))
    if approve and exception.valid_until < timezone.localdate():
        raise ValidationError(
            gettext("The validity of the exception has already ended; register a new request.")
        )
    exception.status = ExceptionStatus.APPROVED if approve else ExceptionStatus.REJECTED
    exception.decided_by = actor
    exception.decided_at = timezone.now()
    exception.decision_notes = notes
    exception.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated_at"])
    # An exception on a draft row takes effect when that baseline is activated.
    if approve and exception.program_control.baseline.state == BaselineState.ACTIVE:
        suspend_excepted_assessments(exception, actor)
    from governance.services.grc_work import finish_task

    finish_task(exception)
    settle_notifications(f"compliance-exception-requested:{exception.pk}:")
    notify(
        exception.requested_by,
        key=f"compliance-exception:{exception.pk}:{exception.status}",
        title=format_lazy(
            gettext_lazy("Exception {value0}: {value1}"),
            value0=localized_choice_label(exception, "status", lower=True),
            value1=exception.program_control.control.code,
        ),
        message=notes
        or format_lazy(
            gettext_lazy("The request was {value0}."),
            value0=localized_choice_label(exception, "status", lower=True),
        ),
        link=reverse(
            "compliance:program-detail", kwargs={"pk": exception.program_control.baseline.program_id}
        ),
    )
    return exception


@transaction.atomic
def schedule_compliance_work() -> dict:
    from work.project_services import lock_graph

    # Graph before the audit trail (taken by the expirations below) and the program rows: the
    # recurrence creates assessment tasks while decisions on exceptions take the graph first.
    lock_graph()
    from compliance.lifecycle import reconcile_archived_programs

    reconcile_archived_programs()
    today = timezone.localdate()
    assessment_list_url = reverse("compliance:assessment-list")
    planning_list_url = reverse("management:planning-list")
    created = 0
    expiring = list(
        ControlException.objects.select_related("requested_by", "program_control__control")
        .filter(status=ExceptionStatus.APPROVED, valid_until__lt=today)
        .exclude(program_control__baseline__program__status=ProgramStatus.ARCHIVED)
    )
    expired = 0
    for exception in expiring:
        # Conditional update: a revocation committed since the read above wins.
        if not ControlException.objects.filter(pk=exception.pk, status=ExceptionStatus.APPROVED).update(
            status=ExceptionStatus.EXPIRED, updated_at=timezone.now()
        ):
            continue
        expired += 1
        # A renewal approved in time keeps the control excepted: nothing to tell.
        if ControlException.objects.filter(
            program_control_id=exception.program_control_id,
            status=ExceptionStatus.APPROVED,
            valid_until__gte=today,
        ).exists():
            continue
        notify(
            exception.requested_by,
            key=f"compliance-exception-expired:{exception.pk}",
            title=format_lazy(
                gettext_lazy("Expired exception: {value0}"),
                value0=f"{exception.program_control.control.code}",
            ),
            message=gettext_lazy("The control needs an assessment again."),
            link=assessment_list_url,
            severity=NotificationSeverity.WARNING,
        )
    for exception in (
        ControlException.objects.select_related(
            "requested_by", "program_control__control", "program_control__owner", "program_control__baseline"
        )
        .filter(status=ExceptionStatus.APPROVED, valid_until__gte=today)
        .exclude(program_control__baseline__program__status=ProgramStatus.ARCHIVED)
        # An approved renewal already takes over: no reminder to renew.
        .exclude(
            Exists(
                ControlException.objects.filter(
                    program_control_id=OuterRef("program_control_id"),
                    status=ExceptionStatus.APPROVED,
                    valid_until__gt=OuterRef("valid_until"),
                )
            )
        )
    ):
        days = (exception.valid_until - today).days
        if days not in {7, 3, 1, 0}:
            continue
        recipients = {exception.requested_by}
        recipients.update(holder_users(exception.program_control, "owner"))
        for recipient in recipients:
            notify(
                recipient,
                key=f"compliance-exception-expiring:{exception.pk}:{exception.valid_until}:{recipient.pk}",
                title=format_lazy(
                    gettext_lazy("Exception expiring soon: {value0}"),
                    value0=f"{exception.program_control.control.code}",
                ),
                message=format_lazy(
                    gettext_lazy("The exception is valid until {value0}."),
                    value0=localized_date(exception.valid_until),
                ),
                # Its renewal is requested from the exception, on the program page.
                link=reverse(
                    "compliance:program-detail", kwargs={"pk": exception.program_control.baseline.program_id}
                )
                + "#program-exceptions",
                severity=NotificationSeverity.WARNING,
            )
    open_diligence_statuses = {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }
    for diligence in (
        ExternalAuditDiligence.objects.select_related("owner", "engagement__program")
        .filter(status__in=open_diligence_statuses)
        .exclude(engagement__program__status=ProgramStatus.ARCHIVED)
    ):
        days = (diligence.response_due_date - today).days
        overdue = days < 0
        if overdue:
            milestone = overdue_milestone(-days)
            if milestone is None:
                continue
            occurrence = f"overdue:{diligence.response_due_date}:{milestone}"
        else:
            if days not in {7, 3, 1, 0}:
                continue
            occurrence = today.isoformat()
        notify_holders(
            diligence,
            "owner",
            key=f"external-audit-diligence-due:{diligence.pk}:{occurrence}:{diligence.owner_id}",
            title=format_lazy(
                "{}: {}",
                gettext_lazy("Overdue audit request") if overdue else gettext_lazy("Audit request due soon"),
                diligence.reference,
            ),
            message=format_lazy(
                gettext_lazy("The deadline has expired at {value0}.")
                if overdue
                else gettext_lazy("The answer is due on {value0}."),
                value0=localized_date(diligence.response_due_date),
            ),
            link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
            severity=NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING,
        )
        if overdue:
            for reviewer in _program_reviewers(diligence.engagement.program):
                notify(
                    reviewer,
                    key=(f"external-audit-diligence-escalation:{diligence.pk}:{occurrence}:{reviewer.pk}"),
                    title=format_lazy(
                        gettext_lazy("Overdue audit request escalation: {value0}"),
                        value0=f"{diligence.reference}",
                    ),
                    message=format_lazy(
                        gettext_lazy("The deadline has expired at {value0}."),
                        value0=localized_date(diligence.response_due_date),
                    ),
                    link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
                    severity=NotificationSeverity.CRITICAL,
                )
    for engagement in (
        ExternalAuditEngagement.objects.select_related("program", "registered_by")
        .filter(
            status=ExternalAuditEngagementStatus.IN_PROGRESS,
            expected_report_on__isnull=False,
            expected_report_on__lt=today,
        )
        .exclude(program__status=ProgramStatus.ARCHIVED)
    ):
        milestone = overdue_milestone((today - engagement.expected_report_on).days)
        if milestone is None:
            continue
        notify(
            engagement.registered_by,
            key=(
                f"external-audit-report-overdue:{engagement.pk}:overdue:"
                f"{engagement.expected_report_on}:{milestone}:{engagement.registered_by_id}"
            ),
            title=format_lazy(
                gettext_lazy("Expected report overdue: {value0}"), value0=f"{engagement.reference}"
            ),
            message=format_lazy(
                gettext_lazy("The deadline has expired at {value0}."),
                value0=localized_date(engagement.expected_report_on),
            ),
            link=reverse("compliance:external-audit-engagement-detail", kwargs={"pk": engagement.pk}),
            severity=NotificationSeverity.WARNING,
        )
    response_findings = (
        ComplianceFinding.objects.select_related("owner", "external_report")
        .filter(
            external_report__isnull=False,
            response_due_date__isnull=False,
        )
        .exclude(responses__status=FindingResponseStatus.SENT)
        .exclude(program__status=ProgramStatus.ARCHIVED)
        .distinct()
    )
    for finding in response_findings:
        days = (finding.response_due_date - today).days
        overdue = days < 0
        if overdue:
            milestone = overdue_milestone(-days)
            if milestone is None:
                continue
            occurrence = f"overdue:{finding.response_due_date}:{milestone}"
        else:
            if days not in {7, 3, 1, 0}:
                continue
            occurrence = today.isoformat()
        # Without an owner the reviewers get the reminders; once overdue the escalation below reaches them.
        recipients = (
            holder_users(finding, "owner")
            if not unassigned(finding, "owner")
            else []
            if overdue
            else _program_reviewers(finding.program)
        )
        for recipient in recipients:
            notify(
                recipient,
                key=f"compliance-finding-response:{finding.pk}:{occurrence}:{recipient.pk}",
                title=format_lazy(
                    "{}: {}",
                    gettext_lazy("Overdue response") if overdue else gettext_lazy("Next response deadline"),
                    finding.source_label,
                ),
                message=format_lazy(
                    gettext_lazy("The response deadline expired at {value0}.")
                    if overdue
                    else gettext_lazy("The answer is due on {value0}."),
                    value0=localized_date(finding.response_due_date),
                ),
                link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
                severity=NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING,
            )
        if overdue:
            for reviewer in _program_reviewers(finding.program):
                notify(
                    reviewer,
                    key=f"compliance-finding-response-escalation:{finding.pk}:{occurrence}:{reviewer.pk}",
                    title=format_lazy(
                        gettext_lazy("Overdue response escalation: {value0}"),
                        value0=f"{finding.source_label}",
                    ),
                    message=format_lazy(
                        gettext_lazy("The response deadline expired at {value0}."),
                        value0=localized_date(finding.response_due_date),
                    ),
                    link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
                    severity=NotificationSeverity.CRITICAL,
                )
    for action in (
        FindingAction.objects.select_related(
            "owner", "finding__external_report", "finding__assessment__program_control__control"
        )
        .exclude(status__in=CLOSED_ACTION_STATUSES)
        .exclude(finding__program__status=ProgramStatus.ARCHIVED)
    ):
        days = (action.due_date - today).days
        overdue = days < 0
        if overdue:
            milestone = overdue_milestone(-days)
            if milestone is None:
                continue
            occurrence = f"overdue:{action.due_date}:{milestone}"
        else:
            if days not in {7, 3, 1, 0}:
                continue
            occurrence = today.isoformat()
        notify_holders(
            action,
            "owner",
            key=f"compliance-finding-action:{action.pk}:{occurrence}:{action.owner_id}",
            title=format_lazy(
                "{}: {}",
                gettext_lazy("Overdue action") if overdue else gettext_lazy("Next action deadline"),
                action.finding.source_label,
            ),
            message=format_lazy(
                gettext_lazy("Action {value0} became overdue on {value1}.")
                if overdue
                else gettext_lazy("Action {value0} is due on {value1}."),
                value0=action.title,
                value1=localized_date(action.due_date),
            ),
            link=reverse("compliance:finding-detail", kwargs={"pk": action.finding_id}),
            severity=NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING,
        )
    # Late alerts to the executor only while the assessment is still with them (not
    # SUBMITTED/awaiting review), whether the campaign was scheduled or started by hand.
    for assessment in (
        ControlAssessment.objects.select_related("executor", "program_control__control")
        .filter(
            campaign__status=CampaignStatus.ACTIVE,
            due_date__lt=today,
            state__in=ASSESSMENT_EXECUTOR_STATES,
        )
        .exclude(campaign__program__status=ProgramStatus.ARCHIVED)
    ):
        milestone = overdue_milestone((today - assessment.due_date).days)
        if milestone is None:
            continue
        notify_holders(
            assessment,
            "executor",
            key=f"compliance-overdue:{assessment.pk}:{assessment.due_date}:{milestone}:{assessment.executor_id}",
            title=format_lazy(
                gettext_lazy("Overdue assessment: {value0}"),
                value0=f"{assessment.program_control.control.code}",
            ),
            message=format_lazy(
                gettext_lazy("The deadline has expired at {value0}."),
                value0=localized_date(assessment.due_date),
            ),
            link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
            severity=NotificationSeverity.CRITICAL,
        )
    due_items = _without_effective_exceptions(
        ProgramControl.objects.filter(
            ~Q(owner__isnull=True, owner_holder__isnull=True),
            baseline__state=BaselineState.ACTIVE,
            baseline__program__status=ProgramStatus.ACTIVE,
            next_due__lte=today,
        ).filter(Q(baseline__program__unit__isnull=True) | Q(execution_mode=ExecutionMode.LOCAL)),
        today,
    )
    # start_campaign locks the program before its "already open" check; take the same locks first.
    # The subquery stays a plain queryset so only the program rows are locked here.
    list(
        ComplianceProgram.objects.select_for_update(of=("self",))
        .filter(pk__in=due_items.values("baseline__program_id"))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    # Keep program first, as start_campaign does, then audit before controls,
    # as request_exception does: recurrence and exception requests must not invert these locks.
    AuditEvent.lock_trail()
    due_items = (
        due_items.select_for_update(of=("self",))
        .select_related("baseline__program", "control", "owner", "default_reviewer")
        .prefetch_related("control__assessment_objectives")
    )
    recurrence_name = gettext("Recurrence {value0}").format(value0=localized_date(today))
    recurrence_due_date = today + timedelta(days=RECURRENCE_DUE_DAYS)
    cancelled_recurrences = set(
        AssessmentCampaign.objects.filter(
            name=recurrence_name,
            starts_on=today,
            due_date=recurrence_due_date,
            status=CampaignStatus.CANCELLED,
        ).values_list("program_id", "baseline_id")
    )
    planning_coverage = {}
    role_members_cache: dict = {}
    for item in due_items:
        if (item.baseline.program_id, item.baseline_id) in cancelled_recurrences:
            continue
        open_assessments = ControlAssessment.objects.filter(
            campaign__program=item.baseline.program,
            campaign__status=CampaignStatus.ACTIVE,
            program_control__control__code=item.control.code,
        ).exclude(state__in=CLOSED_ASSESSMENT_STATES)
        if open_assessments.exists():
            continue
        from governance.services.pdca import require_baseline

        if item.baseline_id not in planning_coverage:
            try:
                require_baseline(item.baseline, on_date=today)
                planning_coverage[item.baseline_id] = ""
            except ValidationError as exc:
                planning_coverage[item.baseline_id] = " ".join(exc.messages)
        if planning_coverage[item.baseline_id]:
            notify_holders(
                item,
                "owner",
                key=f"compliance-planning-required:{item.baseline_id}:{today}:{item.owner_id}",
                title=gettext_lazy("Internal evaluation depends on planning"),
                message=planning_coverage[item.baseline_id],
                link=planning_list_url,
                severity=NotificationSeverity.WARNING,
            )
            continue
        from compliance.services.journey import control_readiness

        readiness = control_readiness(item, on_date=today, role_members_cache=role_members_cache)
        active_tests = readiness["tests"]
        if readiness["reason"]:
            continue
        creator = item.owner or next(iter(holder_users(item, "owner")), None)
        if creator is None:
            continue
        campaign, _ = AssessmentCampaign.objects.get_or_create(
            program=item.baseline.program,
            baseline=item.baseline,
            name=recurrence_name,
            starts_on=today,
            due_date=recurrence_due_date,
            status=CampaignStatus.ACTIVE,
            defaults={"created_by": creator},
        )
        executor, executor_holder = readiness["executor"], readiness.get("executor_holder")
        default_reviewer, reviewer_holder = readiness.get("reviewer"), readiness.get("reviewer_holder")
        if _same_or_overlapping_party(
            executor,
            executor_holder,
            default_reviewer,
            reviewer_holder,
            role_members_cache=role_members_cache,
        ):
            default_reviewer = reviewer_holder = None
        assessment, was_created = ControlAssessment.objects.get_or_create(
            campaign=campaign,
            program_control=item,
            defaults={
                "executor": readiness["executor"],
                "executor_holder": readiness.get("executor_holder"),
                "reviewer": default_reviewer,
                "reviewer_holder": reviewer_holder,
                "due_date": recurrence_due_date,
                "snapshot": assessment_snapshot(
                    item,
                    executor=readiness["executor"],
                    reviewer=default_reviewer,
                    starts_on=today,
                    due_date=recurrence_due_date,
                ),
            },
        )
        if was_created:
            for test in active_tests:
                TestExecution.objects.create(
                    assessment=assessment,
                    test=test,
                    revision=test.approved_revision,
                    test_snapshot=test_snapshot(test),
                )
            notify_holders(
                assessment,
                "executor",
                key=f"compliance-due:{assessment.pk}",
                title=format_lazy(
                    gettext_lazy("Assessment due soon: {value0}"), value0=f"{item.control.code}"
                ),
                message=gettext_lazy("The recurrent assessment is available for execution."),
                link=reverse("compliance:assessment-detail", kwargs={"pk": assessment.pk}),
                severity=NotificationSeverity.WARNING,
            )
            created += 1
    return {"created": created, "expired_exceptions": expired, "date": today.isoformat()}
