from __future__ import annotations

import hashlib

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import program_write
from compliance.models import (
    ComplianceFinding,
    DiligenceArtifactDirection,
    DiligenceExtensionStatus,
    DiligenceResponseStatus,
    ExternalAuditDiligence,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    FindingResponseStatus,
)
from compliance.permissions import (
    can_handle_diligence,
    can_manage_external_audit,
    can_prepare_diligence_response,
    can_review_program,
)
from compliance.services.evidence import inspect_evidence_file
from compliance.services.findings import open_review_task
from core.holders import assignee_ref, set_assignee
from core.localization import localized_choice_label, localized_date
from core.models import CapabilityCode, NotificationSeverity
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


@program_write("program")
@transaction.atomic
def create_external_audit_engagement(
    *,
    program,
    actor,
    reference: str,
    title: str,
    audit_firm: str,
    scope: str,
    starts_on,
    expected_report_on=None,
    notes: str = "",
) -> ExternalAuditEngagement:
    if not can_manage_external_audit(actor, program, action="create"):
        raise ValidationError(gettext("Only the second line can register external audits."))
    engagement = ExternalAuditEngagement(
        program=program,
        reference=reference.strip(),
        title=title.strip(),
        audit_firm=audit_firm.strip(),
        scope=scope.strip(),
        starts_on=starts_on,
        expected_report_on=expected_report_on,
        status=ExternalAuditEngagementStatus.IN_PROGRESS,
        notes=notes.strip(),
        registered_by=actor,
    )
    engagement.full_clean()
    engagement.save()
    return engagement


def external_audit_closure_issues(engagement: ExternalAuditEngagement) -> list[str]:
    issues = []
    if engagement.status not in {
        ExternalAuditEngagementStatus.IN_PROGRESS,
        ExternalAuditEngagementStatus.REPORT_RECEIVED,
    }:
        issues.append(
            gettext("The external audit may be closed only while running or after receipt of the report.")
        )
    if engagement.diligences.exclude(status=ExternalAuditDiligenceStatus.CLOSED).exists():
        issues.append(gettext("Close all investigations before closing the external audit."))
    if (
        ComplianceFinding.objects.filter(external_report__engagement=engagement)
        .exclude(responses__status=FindingResponseStatus.SENT)
        .exists()
    ):
        issues.append(gettext("Send the formal responses to the findings before closing the external audit."))
    return issues


@program_write("engagement")
@transaction.atomic
def close_external_audit_engagement(
    engagement: ExternalAuditEngagement,
    actor,
    *,
    justification: str = "",
) -> ExternalAuditEngagement:
    engagement = (
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_manage_external_audit(actor, engagement.program, action="execute"):
        raise ValidationError(gettext("Only the second line can close external audits."))
    issues = external_audit_closure_issues(engagement)
    if issues:
        raise ValidationError(issues)
    without_report = engagement.status != ExternalAuditEngagementStatus.REPORT_RECEIVED
    justification = justification.strip()
    if without_report and not justification:
        raise ValidationError(gettext("Justify closing the audit without a report."))
    engagement.status = ExternalAuditEngagementStatus.CLOSED
    engagement.closure_justification = justification
    engagement.save(update_fields=["status", "closure_justification", "updated_at"])
    record_transition(
        engagement,
        actor,
        "CLOSE",
        metadata={"without_report": without_report, "justification": justification},
    )
    return engagement


@program_write("engagement")
@transaction.atomic
def create_external_audit_diligence(
    *,
    engagement: ExternalAuditEngagement,
    actor,
    reference: str,
    title: str,
    request_text: str,
    received_on,
    response_due_date,
    owner,
) -> ExternalAuditDiligence:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    engagement = (
        ExternalAuditEngagement.objects.select_for_update(of=("self",))
        .select_related("program")
        .get(pk=engagement.pk)
    )
    if not can_manage_external_audit(actor, engagement.program, action="create"):
        raise ValidationError(gettext("Only the second line can record external audit requests."))
    if engagement.status == ExternalAuditEngagementStatus.CLOSED:
        raise ValidationError(gettext("The external audit is closed."))
    diligence = ExternalAuditDiligence(
        engagement=engagement,
        reference=reference.strip(),
        title=title.strip(),
        request_text=request_text.strip(),
        received_on=received_on,
        response_due_date=response_due_date,
    )
    set_assignee(diligence, "owner", owner)
    diligence.full_clean()
    diligence.save()
    notify_holders(
        diligence,
        "owner",
        key=f"external-audit-diligence-assigned:{diligence.pk}",
        title=format_lazy(gettext_lazy("Audit request assigned: {value0}"), value0=f"{diligence.reference}"),
        message=format_lazy(
            gettext_lazy("The answer shall be sent by {value0}."),
            value0=localized_date(diligence.response_due_date),
        ),
        link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
        about=diligence,
    )
    return diligence


@program_write("diligence")
@transaction.atomic
def reassign_diligence(
    diligence: ExternalAuditDiligence, actor, owner, *, reason: str
) -> ExternalAuditDiligence:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program")
        .get(pk=diligence.pk)
    )
    if not can_manage_external_audit(actor, diligence.engagement.program, action="reassign"):
        raise ValidationError(gettext("You cannot reassign this responsibility."))
    if diligence.status not in {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }:
        raise ValidationError(gettext("The audit request has already been answered or closed."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    previous_id = assignee_ref(diligence.owner_holder or diligence.owner)
    set_assignee(diligence, "owner", owner)
    diligence.full_clean()
    diligence.save(update_fields=["owner", "owner_holder", "updated_at"])
    notify_holders(
        diligence,
        "owner",
        key=f"external-audit-diligence-reassigned:{diligence.pk}:{diligence.updated_at.isoformat()}",
        title=format_lazy(gettext_lazy("Audit request assigned: {value0}"), value0=f"{diligence.reference}"),
        message=reason,
        link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
        about=diligence,
    )
    record_transition(
        diligence,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": assignee_ref(owner), "reason": reason},
    )
    return diligence


@program_write("diligence")
@transaction.atomic
def create_diligence_artifact(
    *,
    diligence: ExternalAuditDiligence,
    actor,
    direction: str,
    title: str,
    description: str = "",
    upload=None,
    url: str = "",
) -> ExternalAuditDiligenceArtifact:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_handle_diligence(actor, diligence, action="create"):
        raise ValidationError(gettext("You cannot attach documents to this audit request."))
    if direction in {
        DiligenceArtifactDirection.RECEIVED,
        DiligenceArtifactDirection.DELIVERY,
    } and not can_manage_external_audit(
        actor,
        diligence.engagement.program,
        action="create",
    ):
        raise ValidationError(
            gettext("Only the 2nd line can register documents received or proof of shipment.")
        )
    if diligence.status == ExternalAuditDiligenceStatus.CLOSED:
        raise ValidationError(gettext("A closed audit request cannot be changed."))
    if direction == DiligenceArtifactDirection.RESPONSE and diligence.status in {
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
        ExternalAuditDiligenceStatus.RESPONDED,
    }:
        raise ValidationError(
            gettext("The evidence of the answer cannot change after its submission to the review.")
        )
    if (
        direction == DiligenceArtifactDirection.DELIVERY
        and diligence.status != ExternalAuditDiligenceStatus.RESPONDED
    ):
        raise ValidationError(gettext("The voucher can only be registered after sending the reply."))
    if upload:
        original_name, size, mime_type, digest = inspect_evidence_file(upload)
    elif url:
        original_name = ""
        size = 0
        mime_type = "text/uri-list"
        digest = hashlib.sha256(url.encode()).hexdigest()
    else:
        raise ValidationError(gettext("Please enter a file or link."))
    artifact = ExternalAuditDiligenceArtifact(
        diligence=diligence,
        direction=direction,
        title=title.strip(),
        description=description.strip(),
        url=url,
        file=upload,
        original_name=original_name,
        mime_type=mime_type,
        size=size,
        sha256=digest,
        uploaded_by=actor,
    )
    artifact.full_clean()
    artifact.save()
    if (
        direction == DiligenceArtifactDirection.RESPONSE
        and diligence.status == ExternalAuditDiligenceStatus.RECEIVED
    ):
        diligence.status = ExternalAuditDiligenceStatus.IN_PROGRESS
        diligence.save(update_fields=["status", "updated_at"])
    record_transition(
        diligence,
        actor,
        "ARTIFACT_UPLOAD",
        metadata={"document": str(artifact.pk), "direction": direction, "title": artifact.title},
    )
    return artifact


@program_write("diligence")
@transaction.atomic
def submit_diligence_response(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    response_text: str,
    semver: str | None = None,
) -> ExternalAuditDiligenceResponse:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_prepare_diligence_response(actor, diligence, action="update"):
        raise ValidationError(
            gettext("Only the person responsible or the second line can prepare the answer.")
        )
    if diligence.status in {
        ExternalAuditDiligenceStatus.RESPONDED,
        ExternalAuditDiligenceStatus.CLOSED,
    }:
        raise ValidationError(gettext("The audit request has already been answered."))
    if not response_text.strip():
        raise ValidationError(gettext("Tell the administration response."))
    if diligence.responses.filter(
        status__in={DiligenceResponseStatus.SUBMITTED, DiligenceResponseStatus.APPROVED}
    ).exists():
        raise ValidationError(gettext("There is already a response under review or approved."))
    revision = (diligence.responses.aggregate(value=Max("revision"))["value"] or 0) + 1
    response = ExternalAuditDiligenceResponse.objects.create(
        semver=semver or "",
        diligence=diligence,
        revision=revision,
        response_text=response_text.strip(),
        status=DiligenceResponseStatus.SUBMITTED,
        prepared_by=actor,
    )
    diligence.status = ExternalAuditDiligenceStatus.UNDER_REVIEW
    diligence.save(update_fields=["status", "updated_at"])
    # The answer the owner was asked for (or asked to redo) is now with the second line.
    settle_requests(request_subject(diligence))
    for reviewer in _reviewers(diligence.engagement.program).exclude(pk=actor.pk):
        notify(
            recipient=reviewer,
            key=f"external-audit-diligence-review:{response.pk}:{reviewer.pk}",
            title=format_lazy(
                gettext_lazy("Responding to review: {value0}"), value0=f"{diligence.reference}"
            ),
            message=format_lazy(
                gettext_lazy("Version {value0} awaits revision of the second line."),
                value0=f"{response.revision}",
            ),
            link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk})
            + "#diligence-response",
            about=response,
        )
    open_review_task(
        response,
        program=diligence.engagement.program,
        title=format_lazy("{}: {}", gettext_lazy("Review response"), diligence.reference),
        url=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
        due_date=diligence.response_due_date,
    )
    record_transition(response, actor, "SUBMIT", metadata={"revision": response.revision})
    return response


@program_write("response")
@transaction.atomic
def review_diligence_response(
    response: ExternalAuditDiligenceResponse,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> ExternalAuditDiligenceResponse:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    response = (
        ExternalAuditDiligenceResponse.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program", "prepared_by")
        .get(pk=response.pk)
    )
    if not can_review_program(
        actor,
        response.diligence.engagement.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError(gettext("Only the second line can review the answer."))
    if actor.pk == response.prepared_by_id:
        raise ValidationError(gettext("Whoever prepared the answer can't approve it."))
    if response.status != DiligenceResponseStatus.SUBMITTED:
        raise ValidationError(gettext("Only submitted answers can be reviewed."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Provide a reason for returning this item."))
    response.status = DiligenceResponseStatus.APPROVED if approve else DiligenceResponseStatus.REJECTED
    response.review_notes = notes.strip()
    response.reviewed_by = actor
    response.reviewed_at = timezone.now()
    response.save()
    from governance.services.grc_work import finish_task

    finish_task(response, actor=actor)
    settle_notifications(f"external-audit-diligence-review:{response.pk}:")
    if not approve:
        response.diligence.status = ExternalAuditDiligenceStatus.IN_PROGRESS
        response.diligence.save(update_fields=["status", "updated_at"])
    record_transition(
        response,
        actor,
        "APPROVE" if approve else "RETURN",
        metadata={"decision": response.status, "notes": response.review_notes},
    )
    notify(
        recipient=response.prepared_by,
        key=f"external-audit-diligence-response-reviewed:{response.pk}:{response.status}",
        title=format_lazy(
            gettext_lazy("Response {value0}: {value1}"),
            value0=localized_choice_label(response, "status", lower=True),
            value1=f"{response.diligence.reference}",
        ),
        message=notes.strip() or gettext_lazy("The answer was approved by the second line."),
        link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": response.diligence_id}),
        # A rejection asks for a new answer, which settles it (submit_diligence_response).
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
        about=None if approve else response.diligence,
    )
    return response


@program_write("response")
@transaction.atomic
def send_diligence_response(
    response: ExternalAuditDiligenceResponse,
    actor,
    *,
    delivery_reference: str,
) -> ExternalAuditDiligenceResponse:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    response = (
        ExternalAuditDiligenceResponse.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program")
        .get(pk=response.pk)
    )
    if not can_review_program(
        actor,
        response.diligence.engagement.program,
        action="publish",
    ):
        raise ValidationError(gettext("Only the 2nd line can register sending the reply."))
    if response.status != DiligenceResponseStatus.APPROVED:
        raise ValidationError(gettext("Only approved answers can be sent."))
    if response.diligence.deadline_extensions.filter(status=DiligenceExtensionStatus.REQUESTED).exists():
        raise ValidationError(gettext("Decide the pending extension before sending the reply."))
    if not delivery_reference.strip():
        raise ValidationError(gettext("Enter the protocol, message or dispatch reference."))
    response.status = DiligenceResponseStatus.SENT
    response.sent_by = actor
    response.sent_at = timezone.now()
    response.delivery_reference = delivery_reference.strip()
    response.save()
    response.diligence.status = ExternalAuditDiligenceStatus.RESPONDED
    response.diligence.save(update_fields=["status", "updated_at"])
    record_transition(response, actor, "SEND", metadata={"delivery_reference": response.delivery_reference})
    notify_holders(
        response.diligence,
        "owner",
        key=f"external-audit-diligence-response-sent:{response.pk}",
        title=format_lazy(gettext_lazy("Reply sent: {value0}"), value0=f"{response.diligence.reference}"),
        message=format_lazy(
            gettext_lazy("Dispatch registered under reference {value0}."),
            value0=f"{response.delivery_reference}",
        ),
        link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": response.diligence_id}),
    )
    return response


@program_write("diligence")
@transaction.atomic
def close_diligence(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    notes: str,
) -> ExternalAuditDiligence:
    from work.project_services import lock_graph

    # Graph before rows and audit, as every compliance write on these records takes them.
    lock_graph()
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program")
        .get(pk=diligence.pk)
    )
    if not can_review_program(actor, diligence.engagement.program, action="execute"):
        raise ValidationError(gettext("Only the second line can close the stage."))
    if diligence.status != ExternalAuditDiligenceStatus.RESPONDED:
        raise ValidationError(gettext("Only answered audit requests can be closed."))
    if not notes.strip():
        raise ValidationError(gettext("Record confirmation or reason for closure."))
    diligence.status = ExternalAuditDiligenceStatus.CLOSED
    diligence.closure_notes = notes.strip()
    diligence.closed_by = actor
    diligence.closed_at = timezone.now()
    diligence.save()
    record_transition(diligence, actor, "CLOSE", metadata={"notes": diligence.closure_notes})
    return diligence


@program_write("diligence")
@transaction.atomic
def request_diligence_extension(
    diligence: ExternalAuditDiligence,
    actor,
    *,
    requested_due_date,
    justification: str,
) -> ExternalAuditDiligenceExtension:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    diligence = (
        ExternalAuditDiligence.objects.select_for_update(of=("self",))
        .select_related("engagement__program", "owner")
        .get(pk=diligence.pk)
    )
    if not can_handle_diligence(actor, diligence, action="create"):
        raise ValidationError(gettext("You may not request an extension for this audit request."))
    if diligence.status not in {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }:
        raise ValidationError(gettext("Only unanswered audit requests can be extended."))
    extension = ExternalAuditDiligenceExtension(
        diligence=diligence,
        previous_due_date=diligence.response_due_date,
        requested_due_date=requested_due_date,
        justification=justification.strip(),
        requested_by=actor,
    )
    extension.full_clean()
    extension.save()
    record_transition(
        diligence,
        actor,
        "EXTENSION_REQUEST",
        metadata={
            "extension": str(extension.pk),
            "requested_due_date": str(extension.requested_due_date),
            "justification": extension.justification,
        },
    )
    for reviewer in _reviewers(diligence.engagement.program).exclude(pk=actor.pk):
        notify(
            recipient=reviewer,
            key=f"external-audit-diligence-extension:{extension.pk}:{reviewer.pk}",
            title=format_lazy(gettext_lazy("Extension requested: {value0}"), value0=f"{diligence.reference}"),
            message=format_lazy(
                gettext_lazy("New deadline requested: {value0}."),
                value0=localized_date(extension.requested_due_date),
            ),
            link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk})
            + "#diligence-extensions",
            about=extension,
        )
    open_review_task(
        extension,
        program=diligence.engagement.program,
        title=format_lazy("{}: {}", gettext_lazy("Decide deadline extension"), diligence.reference),
        url=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": diligence.pk}),
        due_date=extension.previous_due_date,
    )
    return extension


@program_write("extension")
@transaction.atomic
def decide_diligence_extension(
    extension: ExternalAuditDiligenceExtension,
    actor,
    *,
    approve: bool,
    notes: str = "",
) -> ExternalAuditDiligenceExtension:
    from work.project_services import lock_graph

    # Graph before the audit trail and rows, as task writes take them: this syncs a task below.
    lock_graph()
    extension = (
        ExternalAuditDiligenceExtension.objects.select_for_update(of=("self", "diligence"))
        .select_related("diligence__engagement__program", "requested_by")
        .get(pk=extension.pk)
    )
    if extension.status != DiligenceExtensionStatus.REQUESTED:
        raise ValidationError(gettext("The request for extension has already been decided."))
    if not can_review_program(
        actor,
        extension.diligence.engagement.program,
        action="approve" if approve else "review",
    ):
        raise ValidationError(gettext("Only the second line may decide to extend."))
    if actor.pk == extension.requested_by_id:
        raise ValidationError(gettext("The applicant shall not decide on the extension itself."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Give the reason for the rejection."))
    # A request overtaken by the answer or a new deadline can no longer be granted, only rejected:
    # rejecting it clears the queue, its review task and the slot for a new request.
    if approve:
        if extension.diligence.status not in {
            ExternalAuditDiligenceStatus.RECEIVED,
            ExternalAuditDiligenceStatus.IN_PROGRESS,
            ExternalAuditDiligenceStatus.UNDER_REVIEW,
        }:
            raise ValidationError(gettext("The audit request has already been answered or closed."))
        if extension.diligence.response_due_date != extension.previous_due_date:
            raise ValidationError(gettext("The current deadline has changed; register a new extension."))
        extension.diligence.response_due_date = extension.requested_due_date
        extension.diligence.save(update_fields=["response_due_date", "updated_at"])
    extension.status = DiligenceExtensionStatus.APPROVED if approve else DiligenceExtensionStatus.REJECTED
    extension.decided_by = actor
    extension.decided_at = timezone.now()
    extension.decision_notes = notes.strip()
    extension.save()
    record_transition(
        extension.diligence,
        actor,
        "EXTENSION_APPROVE" if approve else "EXTENSION_REJECT",
        metadata={
            "extension": str(extension.pk),
            "decision": extension.status,
            "notes": extension.decision_notes,
            "due_date": str(extension.diligence.response_due_date),
        },
    )
    from governance.services.grc_work import finish_task

    finish_task(extension, actor=actor)
    settle_notifications(f"external-audit-diligence-extension:{extension.pk}:")
    notify(
        recipient=extension.requested_by,
        key=f"external-audit-diligence-extension-decided:{extension.pk}:{extension.status}",
        title=format_lazy(
            gettext_lazy("Extension {value0}: {value1}"),
            value0=localized_choice_label(extension, "status", lower=True),
            value1=f"{extension.diligence.reference}",
        ),
        message=notes.strip()
        or format_lazy(
            gettext_lazy("Existing deadline: {value0}."),
            value0=localized_date(extension.diligence.response_due_date),
        ),
        link=reverse("compliance:external-audit-diligence-detail", kwargs={"pk": extension.diligence_id}),
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
    )
    return extension
