"""Deliver projects and work (GOVTIC-3.1)."""

from dataclasses import dataclass
from functools import cached_property

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.services.instrumentations.base import Fact, StateFlow, Step, Tally, VolumeFlow, matches
from work.models import (
    Project,
    ProjectActivity,
    ProjectChange,
    Routine,
    ScheduleBaseline,
    Sprint,
    Task,
    TaskDependency,
)

PROJECT_ROLES = (CapabilityCode.PROJECTS_MANAGE,)
TASK_ROLES = (CapabilityCode.TASKS_MANAGE,)


def detail_projects(actor):
    """Projects whose detail the actor may open: unit scope plus membership (work/permissions.py)."""
    from work.permissions import project_queryset_for_user

    return project_queryset_for_user(actor, detail=True).values("pk")


PROJECT_DELIVERY = StateFlow(
    process_key="project-delivery",
    model=Project,
    state_field="status",
    activities={"PLANNED": "create", "ACTIVE": "execute", "PAUSED": "pause"},
    ends={"COMPLETED": ("COMPLETED", "close"), "CANCELLED": ("CANCELLED", "cancel")},
    start=frozenset({"PLANNED"}),
    responsible={"create": "manager", "execute": "manager", "pause": "manager"},
    roles=PROJECT_ROLES,
    rework_definition=_(
        "Projects have no return step; a completed project that is reopened starts a new linked execution."
    ),
    visible=lambda actor: Project.objects.filter(pk__in=detail_projects(actor)),
)


# Leaving the filtered set ends the execution, e.g. a task that becomes a work package.
LEFT = Step(_("No longer an executable manual task"), end="CANCELLED", path="reclassified")


@dataclass(frozen=True, kw_only=True)
class FilteredStateFlow(StateFlow):
    """A ``StateFlow`` whose records can leave ``where`` while open."""

    @cached_property
    def steps(self) -> dict[str, Step]:
        return {**super().steps, "LEFT": LEFT}

    def classify(self, event) -> Fact | None:
        if event.action == "UPDATE" and not matches(event.after or {}, self.where):
            return Fact("LEFT") if matches(event.before or {}, self.where) else None
        return super().classify(event)

    def current_states(self, ids) -> dict[str, str]:
        # A record outside ``where`` reads as gone, so its cancelled execution reconciles.
        rows = self.model._base_manager.filter(pk__in=ids, **_lookups(self.where))
        return {str(pk): state for pk, state in rows.values_list("pk", self.state_field)}


def _lookups(where: dict) -> dict:
    return {f"{k}__in" if isinstance(v, frozenset) else k: v for k, v in where.items()}


EXECUTABLE_TASKS = {"origin": "MANUAL", "structure_type": frozenset({"ACTIVITY", "MILESTONE"})}


def visible_tasks(actor):
    """Tasks the actor participates in or manages (work/permissions.py task_queryset_for_user)."""
    from work.permissions import task_queryset_for_user

    return task_queryset_for_user(actor, Task.objects.filter(**_lookups(EXECUTABLE_TASKS))).order_by()


# ponytail: every audited task save is read here; non-status saves are rejected from the snapshots
# without queries. Packages, recurring, module and operation tasks are outside this workflow.
TASK_EXECUTION = FilteredStateFlow(
    process_key="task-execution",
    model=Task,
    state_field="status",
    activities={"TODO": "assign", "IN_PROGRESS": "execute", "WAITING": "execute", "BLOCKED": "execute"},
    ends={"DONE": ("DONE", "complete"), "CANCELLED": ("CANCELLED", "complete")},
    start=frozenset({"TODO"}),
    rework=frozenset({"TODO"}),
    responsible={"assign": "assignee", "execute": "assignee"},
    where=EXECUTABLE_TASKS,
    roles=TASK_ROLES,
    rework_definition=_(
        "A started task sent back to the to-do list, such as work returned to the pool. A reopened task "
        "starts a new linked execution."
    ),
    visible=visible_tasks,
)

SCRUM_DELIVERY = StateFlow(
    process_key="scrum-delivery",
    model=Sprint,
    activities={"PLANNED": "plan", "ACTIVE": "execute"},
    ends={"CLOSED": ("CLOSED", "review"), "CANCELLED": ("CANCELLED", "cancel")},
    start=frozenset({"PLANNED"}),
    unit_field="project__unit_id",
    roles=PROJECT_ROLES,
    rework_definition=_("Sprints have no return step; none is counted."),
    visible=lambda actor: Sprint.objects.filter(project__in=detail_projects(actor)),
)


def _schedule_applied(event) -> bool:
    """Applied simulations and Gantt edits; automatic recalculations only carry ``changes``."""
    after = event.after or {}
    return after.get("event_type") == "GANTT_APPLIED" or "project_dates" in (after.get("metadata") or {})


def _project_task(event) -> bool:
    return bool((event.after or {}).get("project"))


def _at_activation(event) -> bool:
    """The activation baseline follows the project's PLANNED → ACTIVE change (work/services.py)."""
    last = (
        ProjectActivity.objects.filter(
            project_id=(event.after or {}).get("project"), created_at__lte=event.occurred_at
        )
        .order_by("-created_at")
        .values("event_type", "metadata")
        .first()
    )
    return bool(
        last
        and last["event_type"] == "STATUS_CHANGED"
        and (last["metadata"] or {}).get("from") == "PLANNED"
        and (last["metadata"] or {}).get("to") == "ACTIVE"
    )


BASELINE = ScheduleBaseline._meta.label_lower
PROJECT_SCHEDULING = VolumeFlow(
    process_key="project-scheduling",
    tallies=(
        Tally(
            task="project-scheduling-define-1",
            object_type=TaskDependency._meta.label_lower,
            actions=("CREATE", "UPDATE", "DELETE"),
            unit_field="successor__project__unit_id",
        ),
        Tally(
            task="project-scheduling-define-1",
            object_type=Task._meta.label_lower,
            actions=("CREATE",),
            when=_project_task,
            unit_field="project__unit_id",
        ),
        Tally(
            task="project-scheduling-apply-1",
            object_type=ProjectActivity._meta.label_lower,
            actions=("CREATE",),
            where={"event_type": frozenset({"SCHEDULE_APPLIED", "GANTT_APPLIED"})},
            when=_schedule_applied,
            unit_field="project__unit_id",
        ),
        Tally(
            task="project-scheduling-activation-record",
            object_type=BASELINE,
            actions=("CREATE",),
            when=_at_activation,
            unit_field="project__unit_id",
        ),
        Tally(
            task="project-scheduling-baseline-1",
            object_type=BASELINE,
            actions=("CREATE",),
            unit_field="project__unit_id",
        ),
    ),
    roles=PROJECT_ROLES,
)


def visible_changes(actor):
    """Project members, plus portfolio approvers of the unit (work/permissions.py can_view_project_changes)."""
    from core.permissions import CapabilityGrants

    approver = CapabilityGrants(actor).scope_q(CapabilityCode.PROJECTS_MANAGE, "approve", "project__unit_id")
    return ProjectChange.objects.filter(Q(project__in=detail_projects(actor)) | approver)


# ponytail: a request rejected because its project closed (work/services.py transition_project) has the
# same snapshot as a decided rejection, so the expiry path is not told apart.
PROJECT_CHANGES = StateFlow(
    process_key="project-changes",
    model=ProjectChange,
    activities={"PENDING": "review"},
    ends={"APPROVED": ("APPROVED", "apply"), "REJECTED": ("REJECTED", "reject")},
    start=frozenset({"PENDING"}),
    unit_field="project__unit_id",
    roles=PROJECT_ROLES,
    rework_definition=_("Change requests are immutable and have no return step; none is counted."),
    visible=visible_changes,
)

ROUTINE_LIFECYCLE = StateFlow(
    process_key="routine-lifecycle",
    model=Routine,
    activities={"DRAFT": "define", "ACTIVE": "generate", "PAUSED": "pause"},
    ends={"CLOSED": ("CLOSED", "close")},
    start=frozenset({"DRAFT"}),
    responsible={"define": "owner", "generate": "owner", "pause": "owner"},
    roles=TASK_ROLES,
    rework_definition=_("Routines have no return step; none is counted."),
)

INSTRUMENTATIONS = (
    PROJECT_DELIVERY,
    TASK_EXECUTION,
    SCRUM_DELIVERY,
    PROJECT_SCHEDULING,
    PROJECT_CHANGES,
    ROUTINE_LIFECYCLE,
)

# Workflow -> why it is only partly observable (shown in the coverage matrix).
PARTIAL: dict = {}
