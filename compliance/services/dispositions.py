from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import program_write
from compliance.models import ComplianceFinding, FindingAction, FindingDisposition, FindingSeverity
from compliance.permissions import can_create_finding_action, can_manage_program
from core.holders import unassigned
from core.review import notify_holders, record_transition


def _pending_task(item, finding):
    from governance.services.grc_work import pending_task

    return pending_task(
        item,
        assignee=finding.owner,
        holder=finding.owner_holder,
        title=format_lazy(
            "{}: {}", gettext_lazy("Analyze need for control adjustment"), finding.source_label
        ),
        url=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}) + "#finding-disposition",
        unit_id=finding.program.unit_id,
        due_date=finding.remediation_due_date,
    )


@program_write("finding")
@transaction.atomic
def create_pending(finding, actor):
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    item, created = FindingDisposition.objects.get_or_create(finding=finding)
    if created and not unassigned(finding, "owner"):
        item.task = _pending_task(item, finding)
        item.save(update_fields=["task"])
        notify_holders(
            finding,
            "owner",
            key=f"finding-disposition:{finding.pk}",
            title=gettext_lazy("Analyze need for control adjustment"),
            message=finding.display_title_lazy,
            link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}) + "#finding-disposition",
            about=item,
        )
    return item


@program_write("finding")
def refresh_pending(finding):
    """Hand the open disposition task to the finding's current owner, as only they may decide it."""
    item = FindingDisposition.objects.filter(finding=finding, decision="PENDING").first()
    if item and not unassigned(finding, "owner"):
        item.task = _pending_task(item, finding)
        item.save(update_fields=["task"])


@program_write("finding")
@transaction.atomic
def decide_disposition(
    finding,
    actor,
    *,
    decision,
    rationale,
    owner=None,
    due_date=None,
    title="",
    action=None,
    description="",
    severity=None,
):
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    finding = ComplianceFinding.objects.select_for_update().select_related("program").get(pk=finding.pk)
    if not can_create_finding_action(actor, finding):
        raise PermissionDenied
    if decision == "REPLAN" and not can_manage_program(
        actor,
        finding.program,
        action="update",
    ):
        raise PermissionDenied(gettext("Only program management can review the planning."))
    item = create_pending(finding, actor)
    item = FindingDisposition.objects.select_for_update().get(pk=item.pk)
    if item.decision != "PENDING" or decision not in {"CORRECT", "REPLAN", "KEEP"} or not rationale.strip():
        raise ValidationError(gettext("Select a destination and justify the pending decision."))
    if severity is not None:
        if severity not in FindingSeverity.values or severity == FindingSeverity.UNTRIAGED:
            raise ValidationError(gettext("Classify the severity of the finding."))
        finding.severity = severity
    if decision != "KEEP":
        if action:
            action = FindingAction.objects.select_for_update().get(pk=action.pk)
            if action.finding_id != finding.pk:
                raise ValidationError(gettext("The action must belong to the finding."))
            if action.status == "CANCELLED":
                raise ValidationError(gettext("Select an action that has not been cancelled."))
        if not action:
            if not owner or not due_date or not title.strip():
                raise ValidationError(gettext("Enter the action, the person responsible and the deadline."))
            from compliance.services.findings import create_finding_action

            action = create_finding_action(
                finding=finding,
                actor=actor,
                title=title,
                description=description.strip() or rationale,
                owner=owner,
                due_date=due_date,
            )
        item.action = action
        # Establish one outer deadline from the existing action plan. Later changes
        # still use the extension workflow; never silently extend an agreed date.
        if not finding.remediation_due_date:
            finding.remediation_due_date = max(
                finding.actions.exclude(status="CANCELLED").values_list("due_date", flat=True)
            )
    finding.save(update_fields=["severity", "remediation_due_date", "updated_at"])
    if decision == "REPLAN":
        from compliance.services.programs import create_next_baseline

        baseline = finding.program.baselines.filter(state="DRAFT").first()
        if not baseline:
            current = finding.program.current_baseline
            if not current:
                raise ValidationError(gettext("The program has no baseline to review."))
            # A unit draft adopts the organizational revision in force now, not the one it last adopted.
            parent = finding.program.parent.current_baseline if finding.program.parent_id else None
            if finding.program.parent_id and not parent:
                raise ValidationError(gettext("The adopted organizational review needs to be active."))
            baseline, _ = create_next_baseline(
                finding.program, (parent or current).release, actor, parent_revision=parent
            )
        item.baseline = baseline
    item.decision, item.rationale, item.decided_by = decision, rationale.strip(), actor
    item.save()
    from governance.services.grc_work import finish_task

    finish_task(item)
    record_transition(
        finding,
        actor,
        "FINDING_DISPOSITION",
        metadata={
            "decision": decision,
            "baseline": str(item.baseline_id or ""),
            "severity": finding.severity,
            "remediation_due_date": str(finding.remediation_due_date or ""),
        },
    )
    return item
