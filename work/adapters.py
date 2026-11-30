from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import Q
from django.utils.translation import gettext


@dataclass(frozen=True)
class SourceTaskSpec:
    """Canonical responsibility produced by a business-module adapter."""

    source_type: str
    source_object_id: str
    responsibility_key: str
    title: str
    unit_id: str | None
    assignee_id: int | None = None
    # The position the assignee answers for: the task follows whoever occupies it (core.holders).
    assignee_holder_id: str | None = None
    required_role_id: str | None = None
    required_capability_id: str | None = None
    description: str = ""
    domain: str = ""
    source_url: str = ""
    due_date: date | None = None
    # Left out of the managed fields when None, so existing sources keep user-set starts.
    start_date: date | None = None
    priority: str = "NORMAL"
    kind: str = "EXECUTE"
    origin: str = "MODULE"
    snapshot: dict = field(default_factory=dict)
    # Applied when the task is created only: afterwards its custom values belong to whoever carries it out.
    template_id: str | None = None
    custom_values: dict = field(default_factory=dict)
    # Also applied when the task is created only: the project's planning owns them afterwards.
    project_id: str | None = None
    parent_id: str | None = None
    deadline: date | None = None

    @property
    def source_key(self) -> str:
        return f"{self.source_type}:{self.source_object_id}:{self.responsibility_key}"


class SourceAdapter(Protocol):
    source_type: str

    def planning_identity(self, task) -> tuple[str, str, str]: ...

    def planning_policy(self, task) -> str: ...

    def planning_started(self, task) -> bool: ...

    def can_view(self, *, user, task) -> bool: ...

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None: ...

    # Optional: why the source refuses a status change a person asks for (None: no objection). ``authorized``:
    # a process moves the task as itself (``prepare_task_transition``), so the actor's own checks give way.
    def transition_blocker(self, *, task, target, actor, authorized=False) -> str | None: ...


_REGISTRY: dict[str, SourceAdapter] = {}


def register_adapter(adapter: SourceAdapter) -> SourceAdapter:
    source_type = adapter.source_type.strip().casefold()
    if not source_type:
        raise ImproperlyConfigured(gettext("A task adapter needs to declare source_type."))
    if source_type in _REGISTRY:
        raise ImproperlyConfigured(
            gettext("There is already a task adaptor for {value0}.").format(value0=f"{source_type}")
        )
    from governance.services.execution_authority import source_identity, source_policy, source_started

    if not hasattr(adapter, "planning_identity"):
        adapter.planning_identity = source_identity
    if not hasattr(adapter, "planning_policy"):
        adapter.planning_policy = source_policy
    if not hasattr(adapter, "planning_started"):
        adapter.planning_started = source_started
    _REGISTRY[source_type] = adapter
    return adapter


def get_adapter(source_type: str) -> SourceAdapter | None:
    return _REGISTRY.get(source_type.strip().casefold())


def completion_note_required(task) -> bool:
    """Work whose source records what was done (a mitigation action) is finished with a note."""
    adapter = get_adapter(task.source_type) if task.source_type else None
    return bool(getattr(adapter, "completion_note_required", False))


def completion_form_offered(task) -> bool:
    """Whether finishing shows the note-and-evidence form (required, or merely offered)."""
    adapter = get_adapter(task.source_type) if task.source_type else None
    return completion_note_required(task) or bool(getattr(adapter, "completion_form_offered", False))


def require_completion_note(task, justification: str) -> None:
    if completion_note_required(task) and not justification.strip():
        raise ValidationError(gettext("Describe what was done to finish this action."))


def source_transition_blocker(task, target, actor, authorized=False) -> str | None:
    """Why the task's source refuses moving it to ``target`` (a status code), or None.

    Asked for the moves people make (page, bulk, API, board, Gantt, pool return), never for the source's own
    sync. Decide from ``target``: outside projects the task may already carry it in memory."""
    adapter = get_adapter(task.source_type) if task.source_managed else None
    blocker = getattr(adapter, "transition_blocker", None)
    return blocker(task=task, target=target, actor=actor, authorized=authorized) if blocker else None


# ponytail: once set, a step's dates stay the project's until it ends; add a "Return dates to the process" action
# (clear the flag, then bpms_plan.schedule_reprojection) if managers ask to hand them back.
PROJECT_DATES = "dates_by_project"


def source_editable_fields(task) -> set[str]:
    """The fields of a source task its project's planning may edit (adapter hook, none by default)."""
    adapter = get_adapter(task.source_type) if task.source_managed else None
    hook = getattr(adapter, "source_editable_fields", None)
    return set(hook(task)) if hook else set()


def can_plan_source_dates(user, task) -> bool:
    """Only the project manager plans the dates a source leaves to its project."""
    from .permissions import is_project_manager

    return bool(
        task.project_id
        and {"start_date", "due_date"} & source_editable_fields(task)
        and is_project_manager(user, task.project)
    )


def set_planned_dates(task, start, due) -> None:
    """Dates a source task, marking the ones its project changed as the project's: its source keeps them."""
    if task.source_managed and (task.start_date, task.due_date) != (start, due):
        task.source_snapshot = {**task.source_snapshot, PROJECT_DATES: True}
    task.start_date, task.due_date = start, due


def source_can_view(*, user, task) -> bool:
    if not task.source_managed:
        return True
    adapter = get_adapter(task.source_type)
    if adapter is not None:
        return adapter.can_view(user=user, task=task)
    participant_ids = {
        int(value) for value in task.source_snapshot.get("participant_ids", []) if str(value).isdigit()
    }
    if task.assignee_id:
        participant_ids.add(task.assignee_id)
    return user.pk in participant_ids


def source_visibility_q(user, grants):
    """SQL twin of ``source_can_view`` for source-managed rows: ``(visible, undecided)``.

    Adapters may expose ``visibility_q(user, grants)``; rows of any other type,
    or rows an adapter leaves undecided, still need ``adapter.can_view``.
    Adapters declaring the same ``visibility_group`` share a single emitted predicate
    via ``source_type__in`` instead of duplicating complex SQL subqueries per type.
    """
    visible, undecided, decided_types = Q(pk__in=[]), Q(pk__in=[]), []
    grouped: dict[str, tuple[list[str], SourceAdapter]] = {}
    ungrouped: list[tuple[str, SourceAdapter]] = []
    for source_type, adapter in _REGISTRY.items():
        if not hasattr(adapter, "visibility_q"):
            continue
        group = getattr(adapter, "visibility_group", None)
        if group:
            if group not in grouped:
                grouped[group] = ([source_type], adapter)
            else:
                grouped[group][0].append(source_type)
        else:
            ungrouped.append((source_type, adapter))
    for source_types, adapter in grouped.values():
        shown, unknown = adapter.visibility_q(user=user, grants=grants)
        match = Q(source_type__in=source_types)
        visible |= match & shown & ~unknown
        undecided |= match & unknown
        decided_types.extend(source_types)
    for source_type, adapter in ungrouped:
        shown, unknown = adapter.visibility_q(user=user, grants=grants)
        match = Q(source_type=source_type)
        visible |= match & shown & ~unknown
        undecided |= match & unknown
        decided_types.append(source_type)
    return visible, undecided | ~Q(source_type__in=decided_types)


def apply_source_assignment(*, task, assignee, actor, reason="") -> None:
    if not task.source_managed:
        return
    adapter = get_adapter(task.source_type)
    if adapter is None:
        raise ValidationError(
            gettext(
                "The origin of this task does not allow changing the person responsible for the central list."
            )
        )
    adapter.apply_assignment(task=task, assignee=assignee, actor=actor, reason=reason)
