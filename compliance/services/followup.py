"""One read projection for finding follow-up; business history is never rewritten."""

from django.db import transaction
from django.db.models import Case, CharField, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce

from compliance.models import (
    CLOSED_ACTION_STATUSES,
    ComplianceFinding,
    FindingAction,
    FindingDisposition,
    FindingResponse,
    FindingRetest,
    FindingSeverity,
    ProgramControl,
    SCFControl,
)
from compliance.services.finding_retests import approved_finding_retests
from core.holders import unassigned, unassigned_q


def with_finding_links(queryset):
    """Only the links needed to route a finding to its next action."""
    return queryset.annotate(
        followup_has_controls=Q(assessment__isnull=False)
        | Exists(
            ComplianceFinding.related_controls.through.objects.filter(compliancefinding_id=OuterRef("pk"))
        ),
        followup_has_risks=Exists(
            ComplianceFinding.risks.through.objects.filter(compliancefinding_id=OuterRef("pk"))
        ),
    )


def with_followup(queryset, *, select=True):
    """Use aliases for consumers that only filter on the verification flags."""
    from compliance.services.confirmation import current_confirmations

    # A current independent confirmation takes precedence over retests approved
    # at or before it, for the same finding and control code across SCF releases.
    newer_retest = approved_finding_retests().filter(
        finding_id=OuterRef("finding_id"),
        assessment__program_control__control__code=OuterRef(OuterRef("code")),
        assessment__approved_at__gt=OuterRef("created_at"),
    )
    direct = (
        current_confirmations()
        .filter(~Exists(newer_retest), finding_id=OuterRef(OuterRef("pk")), controls__code=OuterRef("code"))
        .order_by("-created_at", "-pk")
    )
    target = {
        "finding_id": OuterRef(OuterRef("pk")),
        "assessment__program_control__control__code": OuterRef("code"),
    }
    latest = (
        approved_finding_retests()
        .filter(**target)
        .annotate(
            verification_result=Case(
                When(assessment__result="CONFORMS", result="PASS", then=Value("PASS")),
                default=Value("FAIL"),
                output_field=CharField(),
            )
        )
        .order_by("-assessment__approved_at", "-pk")
    )
    running = FindingRetest.objects.filter(
        **target,
        assessment__campaign__status="ACTIVE",
        assessment__state__in=["DRAFT", "IN_PROGRESS", "RETURNED", "SUBMITTED"],
    )
    assessed_control = (
        ProgramControl.objects.filter(pk=OuterRef(OuterRef("assessment__program_control_id")))
        .order_by()
        .values("control_id")
    )
    linked_controls = (
        ComplianceFinding.related_controls.through.objects.filter(
            compliancefinding_id=OuterRef(OuterRef("pk"))
        )
        .order_by()
        .values("scfcontrol_id")
    )
    controls = SCFControl.objects.filter(pk__in=assessed_control.union(linked_controls, all=True)).annotate(
        effective_result=Coalesce(
            Subquery(direct.values("result")[:1]),
            Subquery(latest.values("verification_result")[:1]),
            Value(""),
            output_field=CharField(),
        ),
        running=Exists(running),
    )
    unverified = controls.filter(~Q(effective_result="PASS"))
    queryset = with_finding_links(queryset)
    project = queryset.annotate if select else queryset.alias
    return project(
        followup_needs_reassessment=Exists(unverified.filter(running=False)),
        followup_reassessment_running=Exists(controls.filter(running=True)),
        followup_unverified=Exists(unverified),
        followup_failed=Exists(controls.filter(effective_result="FAIL")),
        followup_decided=Exists(
            FindingDisposition.objects.filter(finding_id=OuterRef("pk")).exclude(decision="PENDING")
        ),
        followup_open_actions=Exists(
            FindingAction.objects.filter(finding_id=OuterRef("pk")).exclude(status__in=CLOSED_ACTION_STATUSES)
        ),
        followup_reply_sent=Exists(FindingResponse.objects.filter(finding_id=OuterRef("pk"), status="SENT")),
    )


def pending_followup_q():
    return (
        unassigned_q("owner")
        | Q(severity=FindingSeverity.UNTRIAGED)
        | Q(followup_has_risks=False)
        | Q(followup_decided=False)
        | Q(followup_open_actions=True)
        | Q(followup_has_controls=False)
        | Q(followup_unverified=True)
        | (Q(external_report__isnull=False) & Q(followup_reply_sent=False))
    )


def finding_followup(finding):
    if not hasattr(finding, "followup_unverified"):
        finding = with_followup(
            ComplianceFinding.objects.select_related("owner_holder").filter(pk=finding.pk)
        ).get()
    verification = (
        "verified"
        if finding.followup_has_controls and not finding.followup_unverified
        else "not_verified"
        if finding.followup_failed
        else "awaiting"
        if finding.followup_has_controls
        else "controls_missing"
    )
    result = {
        "owner": "pending" if unassigned(finding, "owner") else "assigned",
        "classification": "pending" if finding.severity == FindingSeverity.UNTRIAGED else "classified",
        "risks": "linked" if finding.followup_has_risks else "pending",
        "disposition": "decided" if finding.followup_decided else "pending",
        "actions": "pending" if finding.followup_open_actions else "clear",
        "verification": verification,
        "verification_work": "in_progress"
        if finding.followup_reassessment_running and not finding.followup_needs_reassessment
        else "idle",
        "response": "not_required"
        if not finding.external_report_id
        else ("sent" if finding.followup_reply_sent else "pending"),
    }
    result["pending"] = "pending" in result.values() or verification != "verified"
    return result


@transaction.atomic
def reconcile_verification_tasks():
    """Route one correction confirmation task to the independent review team."""
    from django.urls import reverse
    from django.utils.translation import gettext

    from core.models import CapabilityCode
    from core.permissions import action_capability_candidates
    from work.adapters import SourceTaskSpec
    from work.models import TERMINAL_TASK_STATUSES, Task
    from work.project_services import lock_graph
    from work.services import close_source_task, upsert_source_task

    lock_graph()
    findings = (
        with_followup(ComplianceFinding.objects.exclude(program__status="ARCHIVED"), select=False)
        .filter(
            ~unassigned_q("owner"),
            followup_has_controls=True,
            followup_has_risks=True,
            followup_decided=True,
            followup_open_actions=False,
        )
        .filter(followup_needs_reassessment=True)
        .select_related(
            "program",
            "owner",
            "owner_holder__role",
            "owner_holder__unit",
            "assessment__program_control__control",
        )
        .prefetch_related("actions", "related_controls")
    )
    from compliance.permissions import active_role_user_ids
    from compliance.services.confirmation import can_confirm_correction
    from compliance.services.findings import finding_verifications

    findings = list(findings)
    verifications = finding_verifications(findings)
    role_members_cache: dict = {}
    live = set()
    for finding in findings:
        verification = verifications[finding.pk]
        returned = bool(verification["confirmations"]) and verification["state"] == "not_verified"
        capability = (
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE
            if returned
            else CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW
        )
        permission_action = "create" if returned else "approve"
        title = gettext("Address review observations") if returned else gettext("Confirm correction evidence")
        assignee_id = None
        assignee_holder_id = None
        required_role_id = None
        required_capability_id = action_capability_candidates(capability, permission_action)[0]
        unit_id = str(finding.program.unit_id) if finding.program.unit_id else None
        if returned:
            required_capability_id = None
            if finding.owner_id and finding.owner.is_active:
                assignee_id = finding.owner_id
                # Leave assignee_holder_id=None: resync_positions() updates finding.owner_id,
                # and reconcile_verification_tasks() re-syncs or closes the task without
                # violating work_task_has_assignment_target on position vacancy.
            elif (
                finding.owner_holder_id
                and finding.owner_holder.role_id
                and finding.owner_holder.role.active
                and finding.owner_holder.unit.active
                and active_role_user_ids(finding.owner_holder, cache=role_members_cache)
            ):
                required_role_id = finding.owner_holder.role_id
                unit_id = str(finding.owner_holder.unit_id) if finding.owner_holder.unit_id else None
            else:
                required_capability_id = action_capability_candidates(
                    CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "reassign"
                )[0]
        spec = SourceTaskSpec(
            source_type="compliance.compliancefinding",
            source_object_id=str(finding.pk),
            responsibility_key="verify-correction",
            title=title,
            assignee_id=assignee_id,
            assignee_holder_id=assignee_holder_id,
            required_role_id=required_role_id,
            unit_id=unit_id,
            required_capability_id=required_capability_id,
            source_url=reverse("compliance:finding-detail", args=[finding.pk]),
            domain="GRC",
            kind="FOLLOW_UP",
        )
        task, outcome = upsert_source_task(spec)
        # A returned correction already notified its owner with the reviewer's notes.
        if outcome in {"created", "reopened"} and not returned:
            from core.review import notify
            from work.permissions import eligible_users

            for recipient in eligible_users(
                {finding.program.unit_id},
                capability=capability,
                action=permission_action,
            ):
                if not can_confirm_correction(recipient, finding):
                    continue
                notify(
                    recipient,
                    key=f"compliance-verification-work:{task.pk}:{task.updated_at.isoformat()}:{recipient.pk}",
                    title=title,
                    message=finding.display_title,
                    link=spec.source_url,
                    about=task,
                )
        live.add(spec.source_key)
    for task in Task.objects.filter(
        source_type="compliance.compliancefinding", source_key__endswith=":verify-correction"
    ).exclude(status__in=TERMINAL_TASK_STATUSES):
        if task.source_key not in live:
            close_source_task(source_key=task.source_key)
