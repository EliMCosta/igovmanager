"""Comments and followers on governance and compliance records, under the rules of task comments."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy

from core.forms import person_label
from core.models import AuditEvent, CapabilityCode
from core.permissions import authorized_queryset, has_action_capability

from .models import DiscussedRecord, RecordComment, RecordFollower
from .services import notify_comment

NAMESPACES = {
    DiscussedRecord.RISK: "management",
    DiscussedRecord.CONTRACT: "management",
    DiscussedRecord.DECISION: "management",
    DiscussedRecord.FINDING: "compliance",
}


def route(kind: str, action: str) -> str:
    """The route of a record's detail page, or of its comment and follow actions."""
    return f"{NAMESPACES[kind]}:{kind}-{action}"


def readable(kind: str, user):
    """The records of ``kind`` that ``user`` may read, as their detail pages read them."""
    if kind == DiscussedRecord.RISK:
        from governance.services.institutional_risks import visible_risks

        return visible_risks(user)
    if kind == DiscussedRecord.CONTRACT:
        from governance.models import Contract

        return authorized_queryset(Contract.objects.all(), user)
    if kind == DiscussedRecord.DECISION:
        from governance.models import GovernanceDecision

        return authorized_queryset(GovernanceDecision.objects.all(), user)
    from compliance.permissions import can_access_compliance, scoped_findings

    findings = scoped_findings(user)
    return findings if can_access_compliance(user) else findings.none()


def record_for(user, kind: str, pk):
    if kind not in DiscussedRecord.values:
        raise Http404
    return get_object_or_404(readable(kind, user), pk=pk)


def _ensure_record_mutable(record) -> None:
    from compliance.lifecycle import ProgramArchived, archived, ensure_program_mutable, owning_program

    program = owning_program(record)
    if program is not None or archived(record):
        try:
            ensure_program_mutable(program or record)
        except ProgramArchived as exc:
            raise PermissionDenied(exc.messages[0]) from exc


def can_follow(user, kind: str, record) -> bool:
    from compliance.lifecycle import archived, owning_program

    program = owning_program(record)
    return (
        user.is_authenticated
        and user.is_active
        and not archived(record)
        and not getattr(program, "is_archived", False)
    )


def can_comment(user, kind: str, record) -> bool:
    if not can_follow(user, kind, record):
        return False
    # Whoever takes part in tasks of the record's unit may comment; readers and auditors only read.
    unit_id = record.program.unit_id if kind == DiscussedRecord.FINDING else record.unit_id
    if unit_id is not None:
        return has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(unit_id))
    if has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create", unit_id=""):
        return True
    return getattr(record, "owner_id", None) == user.pk and has_action_capability(
        user, CapabilityCode.TASKS_MANAGE, "create"
    )


def link(kind: str, record) -> str:
    return f"{reverse(route(kind, 'detail'), args=[record.pk])}#discussion"


@transaction.atomic
def follow_record(*, actor, kind: str, record, enabled: bool = True) -> None:
    _ensure_record_mutable(record)
    if not can_follow(actor, kind, record) or not readable(kind, actor).filter(pk=record.pk).exists():
        raise PermissionDenied(gettext("You are not allowed to follow this record."))
    if enabled:
        RecordFollower.objects.get_or_create(kind=kind, record_id=record.pk, user=actor)
    else:
        RecordFollower.objects.filter(kind=kind, record_id=record.pk, user=actor).delete()


@transaction.atomic
def add_record_comment(*, actor, kind: str, record, body: str) -> RecordComment:
    _ensure_record_mutable(record)
    if not can_comment(actor, kind, record) or not readable(kind, actor).filter(pk=record.pk).exists():
        raise PermissionDenied(gettext("You are not allowed to comment on this record."))
    body = (body or "").strip()
    if not body:
        raise ValidationError(gettext("Write a comment."))
    comment = RecordComment(kind=kind, record_id=record.pk, author=actor, body=body)
    comment.save()
    follow_record(actor=actor, kind=kind, record=record)
    # The record's own trail shows the discussion next to its changes.
    AuditEvent.append(
        action="COMMENT_ADDED",
        object_type=record._meta.label_lower,
        object_id=str(record.pk),
        actor=actor,
        after={"comment": str(comment.pk)},
    )
    followers = RecordFollower.objects.filter(kind=kind, record_id=record.pk).select_related("user")
    comment.unnotified_mentions = notify_comment(
        actor=actor,
        body=comment.body,
        followers=[follower.user for follower in followers],
        can_read=lambda user: readable(kind, user).filter(pk=record.pk).exists(),
        # The key's prefix files the notification under the record's own category (contracts, compliance...).
        key=f"{kind}:{record.pk}:comment:{comment.pk}",
        link=link(kind, record),
        message=f"{record} · {person_label(actor)}: {comment.body[:300]}",
        mention_title=gettext_lazy("You were mentioned in a discussion"),
        follower_title=gettext_lazy("New comment on a record you follow"),
    )
    return comment
