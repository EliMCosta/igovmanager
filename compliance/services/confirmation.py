"""One independent decision on the evidence already attached to corrective actions."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext

from compliance.lifecycle import program_write
from compliance.models import (
    ComplianceFinding,
    EvidenceArtifact,
    FindingAction,
    FindingActionStatus,
    FindingConfirmation,
    SCFControl,
    TestResult,
)
from compliance.permissions import can_review_program
from core.holders import held_by_q, holds, unassigned
from core.review import notify_holders, record_transition


def current_confirmations():
    # New corrective work invalidates the old decision, while retaining its history.
    later_work = (
        FindingAction.objects.filter(finding_id=OuterRef("finding_id"))
        .exclude(status=FindingActionStatus.CANCELLED)
        .filter(Q(created_at__gte=OuterRef("created_at")) | Q(completed_at__gte=OuterRef("created_at")))
    )
    return FindingConfirmation.objects.filter(~Exists(later_work))


def correction_returned(finding):
    """A return stands until new corrective work is recorded."""
    return current_confirmations().filter(finding=finding, result=TestResult.FAIL).exists()


def can_confirm_correction(user, finding):
    # The finding owner answers for the remediation, so they cannot be its independent reviewer.
    return (
        not holds(user, finding, "owner")
        and can_review_program(user, finding.program, action="approve")
        and not finding.actions.exclude(status=FindingActionStatus.CANCELLED)
        .filter(held_by_q(user, "owner") | Q(completed_by=user) | Q(evidence__uploaded_by=user))
        .exists()
    )


@program_write("finding")
@transaction.atomic
def confirm_correction(finding, actor, *, result, notes):
    from compliance.services.findings import VERIFIED, finding_control_ids, finding_verifications
    from compliance.services.followup import reconcile_verification_tasks
    from work.project_services import lock_graph

    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not can_confirm_correction(actor, finding):
        raise ValidationError(
            gettext("An independent reviewer must confirm the correction; its executor cannot confirm it.")
        )
    actions = list(finding.actions.exclude(status=FindingActionStatus.CANCELLED))
    now = timezone.now()
    if not actions or any(
        action.status != FindingActionStatus.COMPLETED or not action.completed_at or action.completed_at > now
        for action in actions
    ):
        raise ValidationError(
            gettext("Complete the corrective actions and attach their evidence before confirmation.")
        )
    controls = finding_control_ids(finding)
    if not controls:
        raise ValidationError(gettext("Link the controls concerned before confirming the correction."))
    if result not in TestResult.values or not notes.strip():
        raise ValidationError(
            gettext("Record the decision and explain what the correction evidence demonstrates.")
        )
    evidence = [
        item for item in EvidenceArtifact.objects.filter(finding_action__in=actions) if not item.expired
    ]
    if {item.finding_action_id for item in evidence} != {action.pk for action in actions}:
        raise ValidationError(
            gettext("Each completed corrective action needs current evidence for confirmation.")
        )
    if finding_verifications([finding])[finding.pk]["state"] == VERIFIED:
        raise ValidationError(gettext("This correction is already confirmed."))
    if correction_returned(finding):
        raise ValidationError(
            gettext("This correction was returned; record new corrective work before another decision.")
        )
    confirmation = FindingConfirmation.objects.create(
        finding=finding, reviewer=actor, result=result, notes=notes.strip()
    )
    confirmation.controls.set(SCFControl.objects.filter(pk__in=controls))
    confirmation.evidence.set(evidence)
    record_transition(
        finding,
        actor,
        "CONFIRM_CORRECTION" if result == TestResult.PASS else "RETURN_CORRECTION",
        metadata={
            "confirmation": str(confirmation.pk),
            "result": result,
            "notes": confirmation.notes,
            "evidence": [str(item.pk) for item in evidence],
            "controls": sorted(str(pk) for pk in controls),
        },
    )
    if result == TestResult.FAIL and not unassigned(finding, "owner"):
        from django.urls import reverse

        notify_holders(
            finding,
            "owner",
            key=f"correction-returned:{confirmation.pk}",
            title=gettext("Correction returned for adjustment"),
            message=confirmation.notes,
            link=reverse("compliance:finding-detail", args=[finding.pk]),
            about=finding,
        )
    if result == TestResult.PASS:
        from django.urls import reverse

        for risk in finding.risks.all():
            notify_holders(
                risk,
                "owner",
                key=f"risk-review:{risk.pk}:correction:{confirmation.pk}",
                title=gettext("Correction confirmed: reassess the linked risk"),
                message=gettext(
                    "Review the corrective evidence and record your risk reassessment. The residual risk is unchanged."
                ),
                link=reverse("management:risk-detail", args=[risk.pk]),
                about=risk,
            )
    reconcile_verification_tasks()
    return confirmation
