"""Editorial hand-offs own their tasks; source access and editorial access stay independent."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.models import CapabilityCode
from core.permissions import read_capability_snapshot, unit_tree_scope
from core.review import notify, record_transition, reviewer_queryset
from governance.models import (
    ICTPlan,
    PlanningScope,
    Publication,
    PublicationCorrectionRequest,
    PublicationResource,
    PublicationState,
)
from governance.services.publication import (
    can_see_publication_drafts,
    has_publication_capability,
    is_publication_administrator,
    publication_unit_id,
)
from governance.services.publication_sources import (
    SOURCE_CORRECTION_CAPABILITIES,
    _can_open_publication_source,
    can_correct_source,
    publication_source,
)
from work.adapters import SourceTaskSpec
from work.project_services import lock_graph
from work.services import close_source_task, upsert_source_task

State = PublicationCorrectionRequest.State


def can_manage_correction(user, publication):
    return bool(
        user.is_authenticated
        and user.is_active
        and has_publication_capability(
            user, CapabilityCode.PUBLICATIONS_PREPARE, publication, action="update"
        )
        and (publication.updated_by_id == user.pk or is_publication_administrator(user, publication))
    )


def can_request_correction(user, publication):
    return publication.state in {PublicationState.DRAFT, PublicationState.RETURNED} and can_manage_correction(
        user, publication
    )


def can_view_request(user, item):
    if not user.is_authenticated or not user.is_active:
        return False
    if can_manage_correction(user, item.publication):
        return True
    if item.requested_by_id == user.pk and can_see_publication_drafts(user, item.publication):
        return True
    if item.assignee_id != user.pk:
        return False
    source = publication_source(item.publication)
    return source is not None and _can_open_publication_source(user, source)


def _corrector_candidates(source):
    if isinstance(source, ICTPlan):
        from governance.services.planning_access import cycle_unit_ids

        cycle = source.cycle
        units = cycle_unit_ids(cycle)
        if cycle.scope != PlanningScope.INSTITUTIONAL and not units:
            return get_user_model().objects.none()
        # One covered unit is a safe prefilter: the final domain check still
        # requires management permission in every unit of a shared cycle.
        return reviewer_queryset(
            roles=(CapabilityCode.PLANNING_MANAGE,),
            unit_id=sorted(units)[0] if units else None,
            action="update",
        ).filter(
            Q(pk=cycle.owner_id)
            | Q(planning_team_memberships__cycle=cycle, planning_team_memberships__active=True)
        )
    capability = SOURCE_CORRECTION_CAPABILITIES.get(type(source))
    if not capability:
        return get_user_model().objects.none()
    return reviewer_queryset(roles=(capability,), unit_id=getattr(source, "unit_id", None), action="update")


def eligible_correctors(publication):
    source = publication_source(publication)
    if source is None:
        return []
    result = []
    with unit_tree_scope():
        for user in _corrector_candidates(source):
            with read_capability_snapshot(user):
                if can_correct_source(user, source):
                    result.append(user)
    return result


def _require_assignee(publication, assignee):
    if assignee is None or not can_correct_source(assignee, publication_source(publication)):
        raise ValidationError(gettext("Select an active person authorized to correct this source."))


def _record(item, actor, action, message):
    record_transition(
        item,
        actor,
        f"EDITORIAL_CORRECTION_{action}",
        metadata={
            "message": message,
            "state": item.state,
            "assignee_id": item.assignee_id,
            "publication_id": str(item.publication_id),
        },
    )


def _task_unit_id(publication):
    if publication.resource_type == PublicationResource.PLAN:
        from governance.services.planning_access import cycle_unit_ids

        plan = publication_source(publication)
        if plan is not None:
            # A task has one unit; corrections still require permission for the complete cycle.
            return str(plan.unit_id) if plan.unit_id else min(cycle_unit_ids(plan.cycle), default=None)
    return publication_unit_id(publication) or None


def _sync(item, actor):
    url = reverse("management:publication-correction-detail", args=[item.pk])
    for key, active, recipient, title, kind in (
        (
            "correct",
            item.state == State.OPEN,
            item.assignee,
            gettext_lazy("Correct publication source: {title}"),
            "EXECUTE",
        ),
        (
            "confirm",
            item.state == State.ANSWERED,
            item.publication.updated_by,
            gettext_lazy("Check editorial correction: {title}"),
            "REVIEW",
        ),
    ):
        source_key = f"{item._meta.label_lower}:{item.pk}:{key}"
        if not active:
            close_source_task(source_key=source_key, cancelled=item.state == State.CANCELLED, actor=actor)
            continue
        upsert_source_task(
            SourceTaskSpec(
                source_type=item._meta.label_lower,
                source_object_id=str(item.pk),
                responsibility_key=key,
                title=format_lazy(title, title=item.description[:100]),
                description=item.description,
                unit_id=_task_unit_id(item.publication),
                assignee_id=recipient.pk,
                source_url=url,
                domain="publicacoes",
                kind=kind,
                snapshot={"model_label": item._meta.label_lower},
            ),
            actor=actor,
        )
        notify(
            recipient,
            key=f"publication-correction:{item.pk}:{key}:{item.updated_at.isoformat()}:{recipient.pk}",
            title=format_lazy(title, title=item.description[:100]),
            message=gettext("Open the request to check its latest instructions and response."),
            link=url,
            actor=actor,
            about=item,
        )


@transaction.atomic
def sync_confirmation_task(publication, actor):
    """The confirmation follows the current editor, including a new editorial cycle."""
    lock_graph()
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    for item in publication.correction_requests.select_for_update().filter(state=State.ANSWERED):
        item.publication = publication
        _sync(item, actor)


@transaction.atomic
def reconcile_corrections(user_ids=None):
    """Repair missing/obsolete projections without changing a live editorial decision.

    Deleting a source makes a request impossible to answer; cancel that request and its tasks.
    Task rows whose request was deleted (including a publication cascade) are cancelled too.
    """
    from work.models import Task

    lock_graph()
    requests = PublicationCorrectionRequest.objects.filter(state__in=[State.OPEN, State.ANSWERED])
    if user_ids is not None:
        requests = requests.filter(Q(assignee_id__in=user_ids) | Q(publication__updated_by_id__in=user_ids))
    for item in requests.select_related("publication", "assignee", "publication__updated_by"):
        if publication_source(item.publication) is None:
            item.state, item.closed_at = State.CANCELLED, timezone.now()
            item.save()
            _record(item, None, "CANCELLED", gettext("The publication source no longer exists."))
        recipient = item.assignee if item.state == State.OPEN else item.publication.updated_by
        # Identity revocation needs an explicit reassignment, not a new implicit executor.
        if item.state == State.CANCELLED or (recipient and recipient.is_active):
            _sync(item, None)
    tasks = Task.objects.filter(source_type=PublicationCorrectionRequest._meta.label_lower).exclude(
        status__in=["DONE", "CANCELLED"]
    )
    if user_ids is not None:
        tasks = tasks.filter(assignee_id__in=user_ids)
    tasks = list(tasks)
    states = {
        str(pk): state
        for pk, state in PublicationCorrectionRequest.objects.filter(
            pk__in=[task.source_object_id for task in tasks]
        ).values_list("pk", "state")
    }
    for task in tasks:
        key = task.source_key.rpartition(":")[2]
        state = states.get(task.source_object_id)
        if (key, state) not in {("correct", State.OPEN), ("confirm", State.ANSWERED)}:
            close_source_task(source_key=task.source_key, cancelled=state in {None, State.CANCELLED})


@transaction.atomic
def request_correction(publication, actor, *, description, assignee):
    lock_graph()
    publication = Publication.objects.select_for_update().get(pk=publication.pk)
    if not can_request_correction(actor, publication):
        raise PermissionDenied
    if not description.strip():
        raise ValidationError(gettext("Describe the correction needed."))
    _require_assignee(publication, assignee)
    active = publication.correction_requests.filter(state__in=[State.OPEN, State.ANSWERED]).first()
    if active:
        return active
    item = PublicationCorrectionRequest.objects.create(
        publication=publication, requested_by=actor, assignee=assignee, description=description.strip()
    )
    _record(item, actor, "REQUESTED", item.description)
    _sync(item, actor)
    return item


@transaction.atomic
def transition_correction(item, actor, *, action, text="", assignee=None, version=None):
    lock_graph()
    publication = Publication.objects.select_for_update().get(pk=item.publication_id)
    item = PublicationCorrectionRequest.objects.select_for_update().get(pk=item.pk)
    item.publication = publication
    editor = can_manage_correction(actor, publication)
    responder = actor.pk == item.assignee_id and can_correct_source(actor, publication_source(publication))
    if (action == "answer" and not responder) or (action != "answer" and not editor):
        raise PermissionDenied
    if version is not None and item.updated_at.isoformat() != version:
        raise ValidationError(gettext("This request changed. Reload it before acting."))
    if item.state not in {State.OPEN, State.ANSWERED}:
        raise ValidationError(gettext("This request is already closed."))
    text = text.strip()
    if action in {"answer", "complement", "cancel", "reassign"} and not text:
        raise ValidationError(gettext("Describe the response or reason for this action."))
    if action == "answer" and item.state == State.OPEN:
        item.response, item.state, item.answered_at = text, State.ANSWERED, timezone.now()
    elif action == "confirm" and item.state == State.ANSWERED:
        item.state, item.closed_at = State.CLOSED, timezone.now()
        text = gettext("The editor confirmed the response.")
    elif action == "complement" and item.state == State.ANSWERED:
        _require_assignee(publication, item.assignee)
        item.state = State.OPEN
    elif action == "cancel":
        item.state, item.closed_at = State.CANCELLED, timezone.now()
    elif action == "reassign":
        _require_assignee(publication, assignee)
        item.assignee = assignee
        item.state = State.OPEN
    else:
        raise ValidationError(gettext("This action is not available in the current state."))
    item.save()
    _record(item, actor, action.upper(), text)
    _sync(item, actor)
    return item
