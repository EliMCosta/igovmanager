from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import archived, program_write
from compliance.models import (
    CLOSED_ACTION_STATUSES,
    ComplianceFinding,
    ConformityResult,
    DeadlineExtensionStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineExtension,
    FindingDeadlineKind,
    FindingResponse,
    FindingResponseStatus,
    FindingSeverity,
    RiskDisposition,
    SCFControl,
)
from compliance.permissions import (
    can_coordinate_findings,
    can_create_finding_action,
    can_edit_finding,
    can_handle_finding_action,
    can_register_external_report,
    can_review_program,
    hidden_campaigns,
)
from compliance.services.dispositions import refresh_pending
from compliance.services.evidence import inspect_evidence_file
from core.holders import assignee_ref, holder_label, same_assignee, set_assignee, unassigned
from core.localization import localized_choice_label, localized_date
from core.models import AuditEvent, CapabilityCode, NotificationSeverity
from core.permissions import action_capability_candidates
from core.review import (
    notify,
    notify_holders,
    record_transition,
    request_subject,
    reviewer_queryset,
    settle_notifications,
    settle_requests,
)


def _reviewers(program):
    return reviewer_queryset(roles=(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,), unit_id=program.unit_id)


def open_review_task(item, *, program, title, url, due_date):
    """Pool task for the second line, who review or decide what was submitted or requested."""
    from governance.services.grc_work import pending_task

    reviewers = action_capability_candidates(CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review")[0]
    return pending_task(
        item,
        required_capability=reviewers,
        unit_id=program.unit_id,
        kind="REVIEW",
        title=title,
        url=url,
        due_date=due_date,
    )


def sync_owner_task(finding: ComplianceFinding, actor) -> None:
    """Without an owner, the program coordination gets a task to assign one; setting it closes the task."""
    from governance.services.grc_work import finish_task, pending_task

    if not unassigned(finding, "owner"):
        finish_task(finding, actor=actor)
        return
    coordinators = action_capability_candidates(CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "reassign")[0]
    pending_task(
        finding,
        required_capability=coordinators,
        unit_id=finding.program.unit_id,
        title=format_lazy("{}: {}", gettext_lazy("Assign an owner"), finding.source_label),
        url=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        due_date=finding.response_due_date,
    )


@program_write("finding")
@transaction.atomic
def set_finding_risks(finding: ComplianceFinding, actor, risks) -> ComplianceFinding:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not can_edit_finding(actor, finding):
        raise ValidationError(gettext("The user cannot link risks to this finding."))
    risks = list(risks)
    if not risks:
        raise ValidationError(gettext("Create or link at least one risk in the central risk record."))
    from governance.services.institutional_risks import central_manager, visible_risks

    visible = visible_risks(actor)
    if finding.program.unit_id and not central_manager(actor):
        visible = visible.filter(
            Q(unit_id=finding.program.unit_id)
            | Q(institutional_origins__finding__program__unit_id=finding.program.unit_id)
        ).distinct()
    risk_ids = {risk.pk for risk in risks}
    if set(visible.filter(pk__in=risk_ids).values_list("pk", flat=True)) != risk_ids:
        raise ValidationError(gettext("Risks must be accessible and be within the scope of the program."))
    return link_finding_risks(finding, actor, risks)


def sync_risk_triage_task(finding, actor):
    """The findings coordinators link the risk after the second-line review."""
    from work.adapters import SourceTaskSpec
    from work.services import close_source_task, upsert_source_task

    assessment = finding.assessment
    if not assessment or not (assessment.risk_triage_reason.strip() and assessment.risk_triage_due_date):
        return
    spec = SourceTaskSpec(
        source_type=finding._meta.label_lower,
        source_object_id=str(finding.pk),
        responsibility_key="triage-risk",
        title=gettext("Resolve risk triage"),
        description=assessment.risk_triage_reason,
        unit_id=str(finding.program.unit_id) if finding.program.unit_id else None,
        required_capability_id=action_capability_candidates(
            CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "update"
        )[0],
        source_url=reverse("compliance:finding-detail", args=[finding.pk]) + "#finding-risks",
        due_date=assessment.risk_triage_due_date,
        domain="GRC",
        kind="FOLLOW_UP",
    )
    if finding.risks.exists():
        close_source_task(source_key=spec.source_key, actor=actor)
    else:
        upsert_source_task(spec)


@transaction.atomic
def link_finding_risks(finding: ComplianceFinding, actor, risks) -> ComplianceFinding:
    """Link already authorized risks: record the change, institutionalize them and tell new owners."""
    from work.project_services import lock_graph

    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    risks = list(risks)
    risk_ids = {risk.pk for risk in risks}
    previous_ids = set(finding.risks.values_list("pk", flat=True))
    from governance.services.institutional_risks import detach_finding_risks, sync_finding_treatments

    if previous_ids - risk_ids:
        detach_finding_risks(finding, actor, previous_ids - risk_ids)
    finding.risks.set(risks)
    finding.risk_disposition = RiskDisposition.LINKED
    finding.save(update_fields=["risk_disposition", "updated_at"])
    sync_risk_triage_task(finding, actor)
    sync_finding_treatments(finding, actor)
    if previous_ids != risk_ids:
        AuditEvent.append(
            action="COMPLIANCE_FINDING_RISKS_LINKED",
            object_type="compliance.compliancefinding",
            object_id=str(finding.pk),
            actor=actor,
            source="WEB/API",
            metadata={"previous_risks": sorted(map(str, previous_ids)), "risks": sorted(map(str, risk_ids))},
        )
    for risk in risks:
        from governance.services.institutional_risks import institutionalize

        institutionalize(risk, actor, finding=finding)
        if risk.pk not in previous_ids:
            notify_holders(
                risk,
                "owner",
                key=f"compliance-finding-risk:{finding.pk}:{risk.pk}",
                title=format_lazy(gettext_lazy("New finding linked to risk {value0}"), value0=f"{risk.code}"),
                message=gettext_lazy(
                    "Evaluate the exposure identified by the finding and review the treatment in risk management."
                ),
                link=reverse("management:risk-detail", args=[risk.pk]),
                # A request to the risk owner: their next assessment or treatment review of the risk
                # (record_risk_snapshot) settles it (R4-XCUT-04).
                about=risk,
            )
    return finding


@program_write("engagement")
@transaction.atomic
def create_external_audit_report(
    *,
    engagement: ExternalAuditEngagement,
    actor,
    reference: str,
    title: str,
    issued_on,
    received_on,
    response_due_date,
    upload,
    notes: str = "",
) -> ExternalAuditReport:
    engagement = (
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_register_external_report(actor, engagement.program, action="create"):
        raise ValidationError(gettext("Only the second line can record external audit reports."))
    if engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError(gettext("The external audit is closed."))
    if upload is None:
        raise ValidationError(gettext("Attach the original report."))
    original_name, size, mime_type, digest = inspect_evidence_file(upload)
    report = ExternalAuditReport(
        engagement=engagement,
        program=engagement.program,
        reference=reference.strip(),
        title=title.strip(),
        issuer=engagement.audit_firm,
        issued_on=issued_on,
        received_on=received_on,
        response_due_date=response_due_date,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        notes=notes.strip(),
        registered_by=actor,
    )
    report.full_clean()
    report.save()
    if engagement.status != ExternalAuditEngagementStatus.REPORT_RECEIVED:
        engagement.status = ExternalAuditEngagementStatus.REPORT_RECEIVED
        engagement.save(update_fields=["status", "updated_at"])
    return report


@program_write("report")
@transaction.atomic
def create_external_finding(
    *,
    report: ExternalAuditReport,
    actor,
    reference: str,
    title: str,
    description: str,
    recommendation: str = "",
    severity: str = FindingSeverity.UNTRIAGED,
    owner=None,
    response_due_date=None,
    remediation_due_date=None,
    related_controls=(),
) -> ComplianceFinding:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    report = (
        ExternalAuditReport.objects.select_for_update(of=("self",))
        .select_related("engagement", "program")
        .get(pk=report.pk)
    )
    # Serialize with close_external_audit_engagement, which locks only the engagement.
    report.engagement = ExternalAuditEngagement.objects.select_for_update(of=("self",)).get(
        pk=report.engagement_id
    )
    if not can_register_external_report(actor, report.program, action="create"):
        raise ValidationError(gettext("Only the second line can record external audit findings."))
    if report.engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError(gettext("The external audit is closed."))
    finding = ComplianceFinding(
        program=report.program,
        external_report=report,
        reference=reference.strip(),
        title=title.strip(),
        description=description.strip(),
        recommendation=recommendation.strip(),
        severity=severity,
        response_due_date=response_due_date or report.response_due_date,
        remediation_due_date=remediation_due_date,
    )
    set_assignee(finding, "owner", owner)
    finding.full_clean()
    finding.save()
    if related_controls:
        allowed = set(finding_control_choices(finding).values_list("pk", flat=True))
        if any(control.pk not in allowed for control in related_controls):
            raise ValidationError(gettext("Select controls of the program's current baseline."))
        finding.related_controls.set(related_controls)
    sync_owner_task(finding, actor)
    notify_holders(
        finding,
        "owner",
        key=f"compliance-external-finding-assigned:{finding.pk}:{finding.owner_id}",
        title=format_lazy(
            gettext_lazy("External finding attributed: {value0}"), value0=f"{finding.reference}"
        ),
        message=(
            format_lazy(
                gettext_lazy("Prepare the answer by {value0} and register the appropriate arrangements."),
                value0=localized_date(finding.response_due_date),
            )
        ),
        link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        about=finding,
    )
    return finding


@program_write("finding")
@transaction.atomic
def create_finding_action(
    *,
    finding: ComplianceFinding,
    actor,
    title: str,
    description: str,
    owner,
    due_date,
) -> FindingAction:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not (
        can_create_finding_action(actor, finding)
        or can_review_program(actor, finding.program, action="approve")
    ):
        raise ValidationError(gettext("The user cannot register arrangements for this finding."))
    action = FindingAction(
        finding=finding,
        title=title.strip(),
        description=description.strip(),
        due_date=due_date,
    )
    set_assignee(action, "owner", owner)
    action.full_clean()
    action.save()
    from governance.services.institutional_risks import sync_finding_treatments

    sync_finding_treatments(finding, actor, actions=[action])
    notify_holders(
        action,
        "owner",
        key=f"compliance-finding-action-assigned:{action.pk}:{action.owner_id}",
        title=format_lazy(gettext_lazy("Assigned action: {value0}"), value0=f"{action.title}"),
        message=format_lazy(
            gettext_lazy("The action must be completed by {value0}."),
            value0=localized_date(action.due_date),
        ),
        link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        about=action,
    )
    return action


@program_write("finding")
@transaction.atomic
def reassign_finding(finding: ComplianceFinding, actor, owner, *, reason: str) -> ComplianceFinding:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    # Findings have no terminal state: the owner stays editable for their whole life (finding_edit).
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not can_coordinate_findings(actor, finding.program, action="reassign"):
        raise ValidationError(gettext("You cannot reassign this responsibility."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    previous_id = assignee_ref(finding.owner_holder or finding.owner)
    set_assignee(finding, "owner", owner)
    finding.full_clean()
    finding.save(update_fields=["owner", "owner_holder", "updated_at"])
    refresh_pending(finding)
    announce_finding_owner(finding, actor, previous_id, reason=reason)
    return finding


def announce_finding_owner(finding: ComplianceFinding, actor, previous_id, *, reason: str) -> None:
    """Tell the new owner and record the reassignment; edits that change the owner call it too."""
    owner = finding.owner_holder or finding.owner
    sync_owner_task(finding, actor)
    if assignee_ref(owner) == previous_id:
        return
    if unassigned(finding, "owner"):
        return
    title = (
        format_lazy(gettext_lazy("External finding attributed: {value0}"), value0=f"{finding.reference}")
        if finding.external_report_id
        else format_lazy(
            gettext_lazy("Finding control {value0}"),
            value0=f"{finding.assessment.program_control.control.code}",
        )
    )
    notify_holders(
        finding,
        "owner",
        key=f"compliance-finding-reassigned:{finding.pk}:{finding.updated_at.isoformat()}",
        title=title,
        message=reason,
        link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        about=finding,
    )
    record_transition(
        finding,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": assignee_ref(owner), "reason": reason},
    )


@program_write("action")
@transaction.atomic
def reassign_finding_action(action: FindingAction, actor, owner, *, reason: str) -> FindingAction:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program")
        .get(pk=action.pk)
    )
    if not can_coordinate_findings(actor, action.finding.program, action="reassign"):
        raise ValidationError(gettext("You cannot reassign this responsibility."))
    if action.status in CLOSED_ACTION_STATUSES:
        raise ValidationError(gettext("Completed actions are immutable."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    previous_id = assignee_ref(action.owner_holder or action.owner)
    set_assignee(action, "owner", owner)
    action.full_clean()
    action.save(update_fields=["owner", "owner_holder", "updated_at"])
    notify_holders(
        action,
        "owner",
        key=f"compliance-finding-action-reassigned:{action.pk}:{action.updated_at.isoformat()}",
        title=format_lazy(gettext_lazy("Assigned action: {value0}"), value0=f"{action.title}"),
        message=reason,
        link=reverse("compliance:finding-detail", kwargs={"pk": action.finding_id}),
        about=action,
    )
    record_transition(
        action, actor, "REASSIGN", metadata={"from": previous_id, "to": assignee_ref(owner), "reason": reason}
    )
    return action


@program_write("action")
@transaction.atomic
def edit_finding_action(
    action: FindingAction,
    actor,
    *,
    title: str,
    description: str,
    owner,
    due_date,
) -> FindingAction:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program", "owner")
        .get(pk=action.pk)
    )
    if not can_handle_finding_action(actor, action, permission_action="update"):
        raise ValidationError(
            gettext("Only the person responsible or the coordination can update the action.")
        )
    if action.status in CLOSED_ACTION_STATUSES:
        raise ValidationError(gettext("Completed actions are immutable."))
    if not same_assignee(action, "owner", owner):
        action = reassign_finding_action(action, actor, owner, reason=gettext("Action edited"))
    action.title = title.strip()
    action.description = description.strip()
    action.due_date = due_date
    action.full_clean()
    action.save(update_fields=["title", "description", "due_date", "updated_at"])
    record_transition(action, actor, "EDIT", metadata={"title": action.title, "due_date": str(due_date)})
    return action


@program_write("action")
@transaction.atomic
def cancel_finding_action(action: FindingAction, actor, *, reason: str) -> FindingAction:
    from governance.services.institutional_risks import announce_shared_action_outcome
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program", "finding__owner", "owner")
        .get(pk=action.pk)
    )
    if not can_handle_finding_action(actor, action, permission_action="delete"):
        raise ValidationError(gettext("The user cannot cancel this action."))
    if action.status in CLOSED_ACTION_STATUSES:
        raise ValidationError(gettext("Completed actions are immutable."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the cancellation."))
    action.status = FindingActionStatus.CANCELLED
    action.save(update_fields=["status", "updated_at"])
    record_transition(action, actor, "CANCEL", metadata={"reason": reason})
    announce_shared_action_outcome(action, actor)
    return action


@program_write("action")
@transaction.atomic
def transition_finding_action(
    action: FindingAction,
    actor,
    target: str,
    *,
    completion_notes: str = "",
    evidence: dict | None = None,
) -> FindingAction:
    from governance.services.institutional_risks import (
        announce_shared_action_outcome,
        require_shared_action_decisions,
    )
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    action = (
        FindingAction.objects.select_for_update(of=("self",))
        .select_related("finding__program", "finding__owner", "owner")
        .get(pk=action.pk)
    )
    if not can_handle_finding_action(actor, action, permission_action="execute"):
        raise ValidationError(
            gettext("Only the person responsible or the coordination can update the action.")
        )
    allowed = {
        FindingActionStatus.OPEN: {FindingActionStatus.IN_PROGRESS, FindingActionStatus.COMPLETED},
        FindingActionStatus.IN_PROGRESS: {FindingActionStatus.COMPLETED},
    }
    if target not in allowed.get(action.status, set()):
        raise ValidationError(gettext("Invalid action transition."))
    require_shared_action_decisions(action, actor)
    if target == FindingActionStatus.COMPLETED:
        if not completion_notes.strip():
            raise ValidationError(gettext("Record the conclusion of action."))
        if evidence:
            from compliance.services.evidence import create_action_evidence

            create_action_evidence(actor=actor, action=action, **evidence)
        if not action.evidence.exists():
            raise ValidationError(
                gettext("Attach at least one piece of evidence before you complete the action.")
            )
        action.completion_notes = completion_notes.strip()
        action.completed_by = actor
        action.completed_at = timezone.now()
    action.status = target
    action.save()
    record_transition(action, actor, f"ACTION_{target}", metadata={"notes": action.completion_notes})
    if target == FindingActionStatus.COMPLETED:
        announce_shared_action_outcome(action, actor)
        from compliance.services.followup import reconcile_verification_tasks

        reconcile_verification_tasks()
    return action


@program_write("finding")
@transaction.atomic
def submit_finding_response(
    finding: ComplianceFinding, actor, *, response_text: str, semver: str | None = None
) -> FindingResponse:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner", "external_report")
        .get(pk=finding.pk)
    )
    if not finding.external_report_id:
        raise ValidationError(gettext("Only external findings require formal response to the audit."))
    if not can_coordinate_findings(actor, finding.program, action="update"):
        raise ValidationError(gettext("The user cannot prepare the response of this finding."))
    if not response_text.strip():
        raise ValidationError(gettext("Tell the administration response."))
    if finding.responses.filter(
        status__in={FindingResponseStatus.SUBMITTED, FindingResponseStatus.APPROVED}
    ).exists():
        raise ValidationError(gettext("There is already an answer in review or approved for this finding."))
    if finding.responses.filter(status=FindingResponseStatus.SENT).exists():
        raise ValidationError(gettext("The formal response has already been sent to this finding."))
    revision = (finding.responses.aggregate(value=Max("revision"))["value"] or 0) + 1
    response = FindingResponse.objects.create(
        semver=semver or "",
        finding=finding,
        revision=revision,
        response_text=response_text.strip(),
        status=FindingResponseStatus.SUBMITTED,
        prepared_by=actor,
    )
    # The answer the owner was asked for (or asked to redo) is now with the second line.
    settle_requests(request_subject(finding))
    for reviewer in _reviewers(finding.program).exclude(pk=actor.pk):
        notify(
            recipient=reviewer,
            key=f"compliance-finding-response-review:{response.pk}:{reviewer.pk}",
            title=format_lazy(
                gettext_lazy("Response for review: {value0}"), value0=f"{finding.source_label}"
            ),
            message=format_lazy(
                gettext_lazy("Version {value0} awaits revision of the second line."),
                value0=f"{response.revision}",
            ),
            link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}) + "#finding-response",
            about=response,
        )
    open_review_task(
        response,
        program=finding.program,
        title=format_lazy("{}: {}", gettext_lazy("Review response"), finding.source_label),
        url=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        due_date=finding.response_due_date,
    )
    record_transition(response, actor, "SUBMIT", metadata={"revision": response.revision})
    return response


@program_write("response")
@transaction.atomic
def review_finding_response(
    response: FindingResponse,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> FindingResponse:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    response = (
        FindingResponse.objects.select_for_update(of=("self", "finding"))
        .select_related("finding__program", "finding__owner", "finding__external_report", "prepared_by")
        .get(pk=response.pk)
    )
    if not can_review_program(
        actor,
        response.finding.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError(gettext("Only the second line can review the answer."))
    if actor.pk == response.prepared_by_id:
        raise ValidationError(gettext("Whoever prepared the answer can't approve it."))
    if response.status != FindingResponseStatus.SUBMITTED:
        raise ValidationError(gettext("Only submitted answers can be reviewed."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Provide a reason for returning this item."))
    response.status = FindingResponseStatus.APPROVED if approve else FindingResponseStatus.REJECTED
    response.review_notes = notes.strip()
    response.reviewed_by = actor
    response.reviewed_at = timezone.now()
    response.save()
    record_transition(
        response,
        actor,
        "APPROVE" if approve else "RETURN",
        metadata={"decision": response.status, "notes": response.review_notes},
    )
    from governance.services.grc_work import finish_task

    finish_task(response, actor=actor)
    settle_notifications(f"compliance-finding-response-review:{response.pk}:")
    notify(
        recipient=response.prepared_by,
        key=f"compliance-finding-response-reviewed:{response.pk}:{response.status}",
        title=format_lazy(
            gettext_lazy("Response {value0}: {value1}"),
            value0=localized_choice_label(response, "status", lower=True),
            value1=f"{response.finding.source_label}",
        ),
        message=notes.strip() or gettext_lazy("The answer was approved by the second line."),
        link=reverse("compliance:finding-detail", kwargs={"pk": response.finding_id}),
        # A rejection asks for a new answer, which settles it (submit_finding_response).
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
        about=None if approve else response.finding,
    )
    return response


@program_write("response")
@transaction.atomic
def send_finding_response(response: FindingResponse, actor, *, delivery_reference: str) -> FindingResponse:
    response = (
        FindingResponse.objects.select_for_update(of=("self", "finding"))
        .select_related(
            "finding__program", "finding__owner", "finding__owner_holder", "finding__external_report"
        )
        .get(pk=response.pk)
    )
    if not can_review_program(actor, response.finding.program, action="publish"):
        raise ValidationError(gettext("Only the 2nd line can register sending the reply."))
    if response.status != FindingResponseStatus.APPROVED:
        raise ValidationError(gettext("Only approved answers can be sent."))
    if response.finding.deadline_extensions.filter(
        kind=FindingDeadlineKind.RESPONSE,
        status=DeadlineExtensionStatus.REQUESTED,
    ).exists():
        raise ValidationError(gettext("Decide the pending extension before sending the reply."))
    if not delivery_reference.strip():
        raise ValidationError(gettext("Enter the protocol, message or dispatch reference."))
    response.status = FindingResponseStatus.SENT
    response.sent_by = actor
    response.sent_at = timezone.now()
    response.delivery_reference = delivery_reference.strip()
    response.save()
    record_transition(response, actor, "SEND", metadata={"delivery_reference": response.delivery_reference})
    notify_holders(
        response.finding,
        "owner",
        key=f"compliance-finding-response-sent:{response.pk}",
        title=format_lazy(gettext_lazy("Reply sent: {value0}"), value0=f"{response.finding.source_label}"),
        message=format_lazy(
            gettext_lazy("Dispatch registered under reference {value0}."),
            value0=f"{response.delivery_reference}",
        ),
        link=reverse("compliance:finding-detail", kwargs={"pk": response.finding_id}),
    )
    return response


def finding_search_q(query: str) -> Q:
    """The finding list's search: reference, text, program, control, report or person responsible."""
    return (
        Q(reference__icontains=query)
        | Q(title__icontains=query)
        | Q(description__icontains=query)
        | Q(recommendation__icontains=query)
        | Q(program__code__icontains=query)
        | Q(program__name__icontains=query)
        | Q(assessment__program_control__control__code__icontains=query)
        | Q(external_report__reference__icontains=query)
        | Q(owner__first_name__icontains=query)
        | Q(owner__last_name__icontains=query)
        | Q(owner__username__icontains=query)
    )


def finding_reply_open(finding: ComplianceFinding) -> bool:
    """An external finding whose formal reply is not sent yet: its owner and reply deadline still matter."""
    return (
        bool(finding.external_report_id)
        and not finding.responses.filter(status=FindingResponseStatus.SENT).exists()
    )


def finding_settled(finding: ComplianceFinding, verification: dict | None = None) -> str:
    """Why the remediation deadline no longer changes, or "".

    Verification freezes the remediation deadline, while administrative obligations remain
    actionable; an unsent audit reply keeps its deadline and extensions. ``verification`` is the finding's entry of
    finding_verifications when already computed.
    """
    if (verification or finding_verifications([finding])[finding.pk])["state"] != VERIFIED:
        return ""
    if finding_reply_open(finding):
        return gettext(
            "The correction of this finding is verified: its action deadline no longer "
            "changes; the audit reply stays open."
        )
    return gettext(
        "The correction of this finding is verified: its remediation deadline no longer changes; outstanding administrative work remains actionable."
    )


def _validate_deadline_extension_allowed(finding: ComplianceFinding, kind: str) -> None:
    if kind == FindingDeadlineKind.REMEDIATION and (settled := finding_settled(finding)):
        raise ValidationError(settled)
    if (
        kind == FindingDeadlineKind.RESPONSE
        and finding.responses.filter(status=FindingResponseStatus.SENT).exists()
    ):
        raise ValidationError(gettext("The deadline for replying may not be extended after dispatch."))


@program_write("finding")
@transaction.atomic
def request_deadline_extension(
    finding: ComplianceFinding,
    actor,
    *,
    kind: str,
    requested_due_date,
    justification: str,
) -> FindingDeadlineExtension:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",))
        .select_related("program", "owner", "external_report", "assessment__program_control__control")
        .get(pk=finding.pk)
    )
    if not can_coordinate_findings(actor, finding.program, action="create"):
        raise ValidationError(
            gettext("Only the person responsible or the coordination may request an extension.")
        )
    if kind == FindingDeadlineKind.RESPONSE:
        if not finding.external_report_id:
            raise ValidationError(gettext("Response time only applies to the finding of an external report."))
        current_due_date = finding.response_due_date
    elif kind == FindingDeadlineKind.REMEDIATION:
        current_due_date = finding.remediation_due_date
    else:
        raise ValidationError(gettext("Invalid deadline type."))
    _validate_deadline_extension_allowed(finding, kind)
    if not current_due_date:
        raise ValidationError(gettext("Set the initial deadline before requesting an extension."))
    extension = FindingDeadlineExtension(
        finding=finding,
        kind=kind,
        previous_due_date=current_due_date,
        requested_due_date=requested_due_date,
        justification=justification.strip(),
        requested_by=actor,
    )
    extension.full_clean()
    extension.save()
    record_transition(
        finding,
        actor,
        "EXTENSION_REQUEST",
        metadata={
            "extension": str(extension.pk),
            "kind": kind,
            "requested_due_date": str(extension.requested_due_date),
            "justification": extension.justification,
        },
    )
    for reviewer in _reviewers(finding.program).exclude(pk=actor.pk):
        notify(
            recipient=reviewer,
            key=f"compliance-finding-extension:{extension.pk}:{reviewer.pk}",
            title=format_lazy(
                gettext_lazy("Extension requested: {value0}"), value0=f"{finding.source_label}"
            ),
            message=format_lazy(
                gettext_lazy("New deadline requested: {value0}."),
                value0=localized_date(extension.requested_due_date),
            ),
            link=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}) + "#finding-extensions",
            about=extension,
        )
    open_review_task(
        extension,
        program=finding.program,
        title=format_lazy("{}: {}", gettext_lazy("Decide deadline extension"), finding.source_label),
        url=reverse("compliance:finding-detail", kwargs={"pk": finding.pk}),
        due_date=extension.previous_due_date,
    )
    return extension


@program_write("extension")
@transaction.atomic
def decide_deadline_extension(
    extension: FindingDeadlineExtension,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> FindingDeadlineExtension:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    extension = (
        FindingDeadlineExtension.objects.select_for_update(of=("self", "finding"))
        .select_related(
            "finding__program",
            "finding__external_report",
            "finding__assessment__program_control__control",
            "requested_by",
        )
        .get(pk=extension.pk)
    )
    if extension.status != DeadlineExtensionStatus.REQUESTED:
        raise ValidationError(gettext("The request for extension has already been decided."))
    if not can_review_program(
        actor,
        extension.finding.program,
        action="approve" if approve else "review",
    ) or (
        extension.finding.assessment_id
        and hidden_campaigns(actor).filter(pk=extension.finding.assessment.campaign_id).exists()
    ):
        raise ValidationError(gettext("Only the second line may decide to extend."))
    if actor.pk == extension.requested_by_id:
        raise ValidationError(gettext("The applicant shall not decide on the extension itself."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Give the reason for the rejection."))
    field = "response_due_date" if extension.kind == FindingDeadlineKind.RESPONSE else "remediation_due_date"
    # A request overtaken by a dispatch or a new deadline can no longer be granted, only rejected:
    # rejecting it clears the queue, its review task and the slot for a new request.
    if approve:
        _validate_deadline_extension_allowed(extension.finding, extension.kind)
        if getattr(extension.finding, field) != extension.previous_due_date:
            raise ValidationError(
                gettext("The current deadline changed after the request; register a new extension.")
            )
        setattr(extension.finding, field, extension.requested_due_date)
        extension.finding.save(update_fields=[field, "updated_at"])
        if extension.kind == FindingDeadlineKind.REMEDIATION:
            qualifying_actions = extension.finding.actions.exclude(status__in=CLOSED_ACTION_STATUSES).filter(
                due_date__gte=extension.previous_due_date
            )
            for qualifying_action in qualifying_actions:
                qualifying_action.due_date = extension.requested_due_date
                qualifying_action.save(update_fields=["due_date", "updated_at"])
    extension.status = DeadlineExtensionStatus.APPROVED if approve else DeadlineExtensionStatus.REJECTED
    extension.decided_by = actor
    extension.decided_at = timezone.now()
    extension.decision_notes = notes.strip()
    extension.save()
    record_transition(
        extension.finding,
        actor,
        "EXTENSION_APPROVE" if approve else "EXTENSION_REJECT",
        metadata={
            "extension": str(extension.pk),
            "kind": extension.kind,
            "decision": extension.status,
            "notes": extension.decision_notes,
            "due_date": str(getattr(extension.finding, field)),
        },
    )
    from governance.services.grc_work import finish_task

    finish_task(extension, actor=actor)
    settle_notifications(f"compliance-finding-extension:{extension.pk}:")
    notify(
        recipient=extension.requested_by,
        key=f"compliance-finding-extension-decided:{extension.pk}:{extension.status}",
        title=format_lazy(
            gettext_lazy("Extension {value0}: {value1}"),
            value0=localized_choice_label(extension, "status", lower=True),
            value1=f"{extension.finding.source_label}",
        ),
        message=notes.strip()
        or format_lazy(
            gettext_lazy("Existing deadline: {value0}."),
            value0=localized_date(getattr(extension.finding, field)),
        ),
        link=reverse("compliance:finding-detail", kwargs={"pk": extension.finding_id}),
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
    )
    return extension


VERIFIED = "verified"
NOT_VERIFIED = "not_verified"
AWAITING_VERIFICATION = "awaiting"


def finding_control_ids(finding) -> set:
    ids = {control.pk for control in finding.related_controls.all()}
    if finding.assessment_id:
        ids.add(finding.assessment.program_control.control_id)
    return ids


def finding_control_codes(finding) -> set[str]:
    codes = {control.code for control in finding.related_controls.all()}
    if finding.assessment_id:
        codes.add(finding.assessment.program_control.control.code)
    return codes


def finding_verifications(findings) -> dict:
    """Show independent confirmations and historical approved retests for related controls."""
    from compliance.services.finding_retests import approved_finding_retests

    findings = list(findings)
    if not findings:
        return {}
    controls = {finding.pk: finding_control_codes(finding) for finding in findings}
    latest_by_target = {}
    for retest in (
        approved_finding_retests()
        .filter(finding_id__in=controls)
        .select_related("assessment__program_control__control", "assessment__campaign", "evidence")
        .order_by("-assessment__approved_at", "-pk")
    ):
        latest_by_target.setdefault(
            (retest.finding_id, retest.assessment.program_control.control.code), retest
        )
    from compliance.services.confirmation import current_confirmations

    confirmations = {}
    for decision in (
        current_confirmations()
        .filter(finding_id__in=controls)
        .select_related("reviewer")
        .prefetch_related("controls", "evidence")
    ):
        for control in decision.controls.all():
            confirmations.setdefault((decision.finding_id, control.code), decision)
    result = {}
    for finding in findings:
        actions = [
            action for action in finding.actions.all() if action.status != FindingActionStatus.CANCELLED
        ]
        done = sum(action.status == FindingActionStatus.COMPLETED for action in actions)
        remediated = bool(actions) and done == len(actions)
        latest = [
            latest_by_target[finding.pk, code]
            for code in sorted(controls[finding.pk])
            if (finding.pk, code) in latest_by_target
        ]
        if not controls[finding.pk]:
            state = None
        elif (
            latest
            and len(latest) == len(controls[finding.pk])
            and all(
                item.result == "PASS" and item.assessment.result == ConformityResult.CONFORMS
                for item in latest
            )
        ):
            state = VERIFIED
        elif any(
            item.result == "FAIL"
            or item.assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
            for item in latest
        ):
            state = NOT_VERIFIED
        elif remediated:
            state = AWAITING_VERIFICATION
        else:
            state = None
        decisions, outcomes = {}, []
        for code in sorted(controls[finding.pk]):
            retest = latest_by_target.get((finding.pk, code))
            decision = confirmations.get((finding.pk, code))
            if decision and (not retest or decision.created_at >= retest.assessment.approved_at):
                decisions[decision.pk] = decision
                outcomes.append(decision.result)
            elif retest:
                # Same classification as with_followup's effective_result.
                if retest.result == "PASS" and retest.assessment.result == ConformityResult.CONFORMS:
                    outcomes.append("PASS")
                elif retest.result == "FAIL" or retest.assessment.result in {
                    ConformityResult.PARTIAL,
                    ConformityResult.NONCONFORMING,
                }:
                    outcomes.append("FAIL")
                else:
                    outcomes.append(None)
            else:
                outcomes.append(None)
        if decisions:
            state = (
                VERIFIED
                if outcomes and all(value == "PASS" for value in outcomes)
                else NOT_VERIFIED
                if "FAIL" in outcomes
                else AWAITING_VERIFICATION
            )
        # The counts displayed in the finding list, excluding cancelled actions.
        result[finding.pk] = {
            "state": state,
            "assessments": [item.assessment for item in latest],
            "retests": latest,
            "confirmations": list(decisions.values()),
            "actions_done": done,
            "actions_total": len(actions),
        }
    return result


@program_write("finding")
@transaction.atomic
def link_finding_controls(finding: ComplianceFinding, actor, controls) -> ComplianceFinding:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    finding = (
        ComplianceFinding.objects.select_for_update(of=("self",)).select_related("program").get(pk=finding.pk)
    )
    if not can_coordinate_findings(actor, finding.program, action="update"):
        raise ValidationError(gettext("You cannot change this finding."))
    allowed = set(finding_control_choices(finding).values_list("pk", flat=True))
    controls = list(controls)
    chosen = [control for control in controls if control.pk in allowed]
    if len(chosen) != len(controls):
        raise ValidationError(gettext("Select controls of the program's current baseline."))
    finding.related_controls.set(chosen)
    record_transition(finding, actor, "LINK_CONTROLS", metadata={"controls": [c.code for c in chosen]})
    return finding


def finding_control_choices(finding):
    baseline_id = finding.program.current_baseline_id
    if not baseline_id:
        return SCFControl.objects.none()
    rows = {"program_controls__baseline_id": baseline_id}
    if finding.program.unit_id:
        # A unit program never assesses the central controls it inherits, so they can't verify.
        rows["program_controls__execution_mode"] = "LOCAL"
    return SCFControl.objects.filter(**rows).order_by("code").distinct()


FINDING_STEPS = (
    gettext_lazy("Assign"),
    gettext_lazy("Screen risks"),
    gettext_lazy("Remediate"),
    gettext_lazy("Verify"),
)


def finding_next_action(
    finding: ComplianceFinding,
    verification: dict | None = None,
    *,
    decides: frozenset = frozenset(),
    viewer=None,
) -> dict:
    """What happens next to the finding, for the workflow block on its page.

    ``verification`` is the finding's entry of finding_verifications: verification is independent from the remaining administrative obligations.
    ``decides`` lists the waiting items the reader decides ("review", "extension", "dispatch"): they are linked.
    The viewer cannot decide their own extension or review their own response.
    """
    if archived(finding):
        return {"action": gettext("Read only — program archived."), "responsible": "", "step": 0}
    from core.issues import Issue
    from core.localization import format_date

    page = reverse("compliance:finding-detail", kwargs={"pk": finding.pk})

    def mark(issue, kind, author_id=None):
        issue.linked = kind in decides and (viewer is None or viewer.pk != author_id)
        return issue

    # Decisions the finding waits for, whatever step it is in.
    waiting = (
        [
            mark(
                Issue(gettext("A response awaits review"), url=page + "#finding-response"),
                "review",
                response.prepared_by_id,
            )
            for response in finding.responses.all()
            if response.status == FindingResponseStatus.SUBMITTED
        ]
        + [
            mark(
                Issue(
                    gettext("Register the external submission of the approved response"),
                    url=page + "#finding-response",
                ),
                "dispatch",
            )
            for response in finding.responses.all()
            if response.status == FindingResponseStatus.APPROVED
        ]
        + [
            mark(
                Issue(
                    gettext("Deadline extension requested until {value0}").format(
                        value0=format_date(extension.requested_due_date)
                    ),
                    url=page + "#finding-extensions",
                ),
                "extension",
                extension.requested_by_id,
            )
            for extension in finding.deadline_extensions.all()
            if extension.status == DeadlineExtensionStatus.REQUESTED
        ]
    )
    if unassigned(finding, "owner"):
        result = {
            "action": gettext("Assign a person responsible and deadlines"),
            "responsible": gettext("Program coordination"),
            "step": 1,
            "pending": waiting,
        }
        if "assign" in decides:
            result.update(
                viewer_decides=True, decide_url=reverse("compliance:finding-edit", kwargs={"pk": finding.pk})
            )
        return result
    owner = holder_label(finding, "owner")
    if not finding.risks.exists():
        triage_due = finding.assessment.risk_triage_due_date if finding.assessment_id else None
        return {
            "action": gettext("Link the exposed risks in the central risk register"),
            "responsible": gettext("GRC support") if triage_due else owner,
            "deadline": triage_due or finding.remediation_due_date,
            "step": 2,
            "pending": waiting,
        }
    from compliance.services.followup import finding_followup

    followup = finding_followup(finding)
    if followup["disposition"] == "pending":
        return {
            "action": gettext("Decide the corrective measures and planning adjustment"),
            "responsible": owner,
            "step": 3,
            "action_url": page + "#finding-disposition",
            "pending": waiting,
        }
    if verification and verification["state"] == VERIFIED and not followup["pending"]:
        return {
            "action": gettext("Correction verified; follow-up complete"),
            "responsible": "",
            "step": len(FINDING_STEPS) + 1,
            "pending": waiting,
        }
    # Cancelled actions remediate nothing: a finding left with only those still needs a plan.
    actions = [action for action in finding.actions.all() if action.status != FindingActionStatus.CANCELLED]
    if not actions and followup["disposition"] != "decided":
        return {
            "action": gettext("Plan the remediation actions"),
            "responsible": owner,
            "step": 3,
            "pending": waiting,
        }
    open_actions = [action for action in actions if action.status not in CLOSED_ACTION_STATUSES]
    if open_actions:
        action = (
            gettext("Complete the remediation actions by {value0}").format(
                value0=format_date(finding.remediation_due_date)
            )
            if finding.remediation_due_date
            else gettext("Complete the remediation actions")
        )
        return {
            "action": action,
            # Whoever executes the open actions acts now, not the finding's owner.
            "responsible": ", ".join(dict.fromkeys(holder_label(item, "owner") for item in open_actions)),
            "step": 3,
            "pending": [
                Issue(
                    gettext("{value0} — {value1}, due {value2}").format(
                        value0=item.title,
                        value1=holder_label(item, "owner"),
                        value2=format_date(item.due_date),
                    ),
                    url=page + "#finding-actions",
                )
                for item in open_actions
            ]
            + waiting,
        }
    if not finding_control_ids(finding):
        # Without a control no later assessment can verify the correction.
        return {
            "action": gettext("Link the controls concerned so the correction can be confirmed."),
            "responsible": owner,
            "step": 4,
            "pending": [Issue(gettext("Link controls"), url=page + "#finding-link-controls")] + waiting,
        }
    if followup["classification"] == "pending":
        return {
            "action": gettext("Classify the severity of the finding."),
            "responsible": owner,
            "step": 3,
            "pending": waiting,
        }
    if verification and verification["state"] == VERIFIED and finding_reply_open(finding):
        return {
            "action": gettext("Prepare and send the external response"),
            "responsible": owner,
            "step": 4,
            "action_url": page + "#finding-response",
            "pending": waiting,
        }
    if verification and verification.get("confirmations") and verification["state"] == NOT_VERIFIED:
        return {
            "action": gettext("Address the reviewer's observations and record the corrective action"),
            "responsible": owner,
            "step": 3,
            "pending": waiting,
        }
    if followup["verification_work"] == "in_progress":
        return {
            "action": gettext("Awaiting reassessment execution and independent review"),
            "responsible": gettext("Assessment executors and reviewers"),
            "step": 4,
            "pending": waiting,
        }
    return {
        "action": gettext("Review the correction evidence and confirm or return it"),
        "responsible": gettext("Independent reviewer"),
        "step": 4,
        "pending": waiting,
    }
