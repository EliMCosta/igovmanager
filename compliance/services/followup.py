"""One read projection for finding follow-up; business history is never rewritten."""

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery

from compliance.models import (
    CLOSED_ACTION_STATUSES,
    ComplianceFinding,
    ControlAssessment,
    FindingAction,
    FindingDisposition,
    FindingResponse,
    SCFControl,
)


def with_followup(queryset):
    latest = ControlAssessment.objects.filter(
        campaign__program_id=OuterRef(OuterRef("program_id")),
        program_control__control__code=OuterRef("code"),
        approved_at__gt=OuterRef(OuterRef("created_at")),
        state="APPROVED",
        result__in=["CONFORMS", "PARTIAL", "NONCONFORMING"],
    ).order_by("-approved_at", "-pk")
    running = ControlAssessment.objects.filter(
        campaign__program_id=OuterRef(OuterRef("program_id")),
        program_control__control__code=OuterRef("code"),
        created_at__gt=OuterRef(OuterRef("created_at")),
        campaign__status="ACTIVE",
        state__in=["DRAFT", "IN_PROGRESS", "RETURNED", "SUBMITTED"],
    )
    controls = SCFControl.objects.filter(
        Q(pk=OuterRef("assessment__program_control__control_id")) | Q(linked_findings__pk=OuterRef("pk"))
    ).annotate(latest_result=Subquery(latest.values("result")[:1]), running=Exists(running))
    return queryset.annotate(
        followup_has_controls=Exists(controls),
        followup_needs_reassessment=Exists(
            controls.filter(Q(latest_result__isnull=True) | ~Q(latest_result="CONFORMS"), running=False)
        ),
        followup_reassessment_running=Exists(controls.filter(running=True)),
        followup_unverified=Exists(
            controls.filter(Q(latest_result__isnull=True) | ~Q(latest_result="CONFORMS"))
        ),
        followup_failed=Exists(controls.filter(latest_result__in=["PARTIAL", "NONCONFORMING"])),
        followup_has_risks=Exists(
            ComplianceFinding.risks.through.objects.filter(compliancefinding_id=OuterRef("pk"))
        ),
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
        Q(owner__isnull=True)
        | Q(followup_has_risks=False)
        | Q(followup_decided=False)
        | Q(followup_open_actions=True)
        | Q(followup_has_controls=False)
        | Q(followup_unverified=True)
        | (Q(external_report__isnull=False) & Q(followup_reply_sent=False))
    )


def finding_followup(finding):
    if not hasattr(finding, "followup_has_controls"):
        finding = with_followup(ComplianceFinding.objects.filter(pk=finding.pk)).get()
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
        "owner": "assigned" if finding.owner_id else "pending",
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
    """Idempotent manager work, separate from the review of a submitted assessment."""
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
        with_followup(ComplianceFinding.objects.exclude(program__status="ARCHIVED"))
        .filter(
            owner__isnull=False,
            followup_has_controls=True,
            followup_has_risks=True,
            followup_decided=True,
            followup_open_actions=False,
        )
        .filter(followup_needs_reassessment=True)
        .select_related("program")
    )
    live = set()
    for finding in findings:
        spec = SourceTaskSpec(
            source_type="compliance.compliancefinding",
            source_object_id=str(finding.pk),
            responsibility_key="verify-correction",
            title=gettext("Arrange correction verification"),
            unit_id=str(finding.program.unit_id) if finding.program.unit_id else None,
            required_capability_id=action_capability_candidates(
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "create"
            )[0],
            source_url=reverse("compliance:finding-detail", args=[finding.pk]),
            domain="GRC",
            kind="FOLLOW_UP",
        )
        task, outcome = upsert_source_task(spec)
        if outcome in {"created", "reopened"}:
            from core.review import notify
            from work.permissions import eligible_users

            for recipient in eligible_users(
                {finding.program.unit_id},
                capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                action="create",
            ):
                notify(
                    recipient,
                    key=f"compliance-verification-work:{task.pk}:{task.updated_at.isoformat()}:{recipient.pk}",
                    title=gettext("Arrange correction verification"),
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
