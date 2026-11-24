from __future__ import annotations

from collections.abc import Iterable

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.audit import audit_request_id, audit_source
from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    EmailDelivery,
    EmailServiceConfiguration,
    EmailState,
    EmailTransport,
    Notification,
    NotificationEventPreference,
    NotificationPreference,
    NotificationSeverity,
    Role,
    notification_category,
    notification_event_type,
)
from core.people import people
from core.permissions import action_capability_candidates, has_action_capability


def _unit_scope(unit_id) -> str:
    return str(unit_id) if unit_id else ""


def reviewer_queryset(
    *,
    roles: Iterable[str],
    unit_id=None,
    exclude_user_ids: Iterable[int] = (),
    people_only: bool = True,
    action: str = "review",
) -> QuerySet:
    capability_values = list(
        dict.fromkeys(candidate for role in roles for candidate in action_capability_candidates(role, action))
    )
    assignment_scope = Q(role_assignments__unit__isnull=True)
    if unit_id:
        assignment_scope |= Q(role_assignments__unit_id=unit_id)
    queryset = (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(
            Q(
                role_assignments__role__active=True,
                role_assignments__role__capabilities__code__in=capability_values,
                # The configuration-only Administrator role never reviews, as in validate_reviewer.
                role_assignments__role__in=AccessRole.objects.exclude(pk=Role.ADMIN),
            )
            & assignment_scope
        )
        .exclude(pk__in=set(exclude_user_ids))
        .distinct()
        .order_by("first_name", "last_name", "username")
    )
    # Reconciliation sets pass people_only=False: responsibility rules still give technical accounts their tasks.
    return people(queryset) if people_only else queryset


def validate_reviewer(
    reviewer,
    *,
    roles: Iterable[str],
    unit_id=None,
    exclude_user_ids: Iterable[int] = (),
) -> None:
    if reviewer is None:
        raise ValidationError(gettext("Select the reviewer."))
    if not reviewer.is_active:
        raise ValidationError(gettext("The selected reviewer is not active."))
    if reviewer.pk in set(exclude_user_ids):
        raise ValidationError(
            gettext("The reviewer must be different from who prepared or submitted the item.")
        )
    if not all(
        has_action_capability(reviewer, role, "review", unit_id=_unit_scope(unit_id)) for role in roles
    ):
        raise ValidationError(gettext("The reviewer does not have permission in the scope of this item."))


def require_assigned_reviewer(
    reviewer,
    actor,
    *,
    roles: Iterable[str],
    unit_id=None,
    exclude_user_ids: Iterable[int] = (),
) -> None:
    validate_reviewer(
        reviewer,
        roles=roles,
        unit_id=unit_id,
        exclude_user_ids=exclude_user_ids,
    )
    if reviewer.pk != actor.pk:
        raise ValidationError(gettext("Only the designated reviewer can decide this item."))


def resolve_email_delivery(user, *, category: str, event_type: str) -> str:
    """Resolve effective e-mail delivery: per-event override -> category default -> IMMEDIATE."""
    if event_type:
        event_delivery = (
            NotificationEventPreference.objects.filter(user=user, event_type=event_type)
            .values_list("delivery", flat=True)
            .first()
        )
        if event_delivery:
            return event_delivery
    return (
        NotificationPreference.objects.filter(user=user, category=category)
        .values_list("delivery", flat=True)
        .first()
        or EmailDelivery.IMMEDIATE
    )


def notify(
    recipient,
    *,
    key: str,
    title: str,
    message: str,
    link: str,
    severity: str = NotificationSeverity.INFO,
    actor=None,
    about=None,
    event_type: str | None = None,
):
    """Notify ``recipient`` once per ``key``.

    ``about`` is the record the recipient must act on (the one their task is sourced from): the
    notice becomes an action request, and it settles itself when that task closes. A warning
    (a return) keeps its severity.
    """
    if recipient is None or not recipient.is_active:
        return None
    if actor is not None and recipient.pk == actor.pk:
        return None
    resolved_event_type = event_type or notification_event_type(key)
    category = notification_category(key, resolved_event_type)
    delivery = resolve_email_delivery(recipient, category=category, event_type=resolved_event_type)
    transport_disabled = (
        EmailServiceConfiguration.objects.filter(singleton=1, transport=EmailTransport.DISABLED).exists()
    )
    if transport_disabled:
        email_state = EmailState.SKIPPED
    else:
        email_state = {
            EmailDelivery.DIGEST: EmailState.DIGEST,
            EmailDelivery.OFF: EmailState.SKIPPED,
        }.get(delivery, EmailState.PENDING)
    notification, created = Notification.objects.get_or_create(
        dedup_key=key,
        defaults={
            "recipient": recipient,
            "title": title,
            "message": message,
            "link": link,
            "severity": NotificationSeverity.ACTION
            if about is not None and severity == NotificationSeverity.INFO
            else severity,
            "about": request_subject(about) if about is not None else "",
            "category": category,
            "event_type": resolved_event_type,
            # The recipient chose how this kind of notification reaches their inbox.
            "email_state": email_state,
        },
    )
    if created and not transport_disabled and delivery == EmailDelivery.IMMEDIATE:
        BackgroundJob.enqueue(
            "notification.email",
            {"notification_id": str(notification.pk)},
            unique_key=f"email:{key}",
        )
    return notification


def request_subject(record) -> str:
    """How a notification names the record it asks the recipient to act on."""
    return f"{record._meta.label_lower}:{record.pk}"


# Stages of records that are drafted, reviewed by a second person and approved.
REVIEW_STEPS = (gettext_lazy("Draft"), gettext_lazy("Review"), gettext_lazy("Approved"))
IN_REVIEW_STEP = 2  # 1-based stepper position of "Review" in REVIEW_STEPS

# ponytail: hardcoded overdue milestones; revisit if reminders need finer-grained steps.
_OVERDUE_MILESTONES = (30, 7, 0)


def settle_notifications(prefix: str) -> None:
    """Mark read the requests to decide an item once it is decided, for every recipient.

    ``prefix`` is their dedup key up to the item's pk and the colon after it.
    """
    now = timezone.now()
    Notification.objects.filter(dedup_key__startswith=prefix, read_at=None).update(
        read_at=now, updated_at=now
    )


def settle_requests(about: str, *, recipient_id=None, recipient_ids=None) -> None:
    """Mark read the requests to act on ``about`` (``request_subject``), once that work is done.

    Only ``recipient_id``'s (or those of ``recipient_ids``) when given: a task handed on settles
    the requests of whoever held it.
    """
    now = timezone.now()
    requests = Notification.objects.filter(about=about.lower(), read_at=None)
    if recipient_id is not None:
        requests = requests.filter(recipient_id=recipient_id)
    if recipient_ids is not None:
        requests = requests.filter(recipient_id__in=recipient_ids)
    requests.update(read_at=now, updated_at=now)


def settle_own_requests(record, actor) -> None:
    """The submitter resending a returned record has answered the return notice they got for it."""
    settle_requests(request_subject(record), recipient_id=actor.pk)


def overdue_milestone(days_overdue: int) -> int | None:
    """Highest overdue milestone (0/7/30 days) reached, or None if not yet due."""
    return next((milestone for milestone in _OVERDUE_MILESTONES if days_overdue >= milestone), None)


def record_transition(instance, actor, action: str, *, metadata: dict | None = None) -> None:
    AuditEvent.append(
        action=f"WORKFLOW_{action}",
        object_type=instance._meta.label_lower,
        object_id=str(instance.pk),
        actor=actor,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        metadata=metadata or {},
    )


def notify_holders(obj, field: str, *, key: str, exclude_user_ids=(), **kwargs):
    """Notify eligible holders of ``obj.field``, using one key per recipient for roles."""
    from core.holders import holder_users

    people = holder_users(obj, field)
    pooled = getattr(obj, f"{field}_id") is None
    for person in people:
        if person.pk not in exclude_user_ids:
            notify(person, key=f"{key}:{person.pk}" if pooled else key, **kwargs)
