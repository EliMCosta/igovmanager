"""Planning links and execution gates shared by work and source modules."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import Http404
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from core.review import record_transition
from governance.models import PlanningAction, PlanningScope
from work.models import TaskKind
from work.project_services import lock_graph

from .models import TERMINAL_TASK_STATUSES, PlanningActionRoutineLink, PlanningActionTaskLink, Routine, Task
from .permissions import task_queryset_for_user
from .planning import action_for_user, current_action_links
from .routines import occurrence_summary, visible_routines


def eligible_targets(actor, action, kind, *, unlinked=False):
    """Work the action may take as execution; ``unlinked`` (the picker) also drops items it already has.

    Linking accepts tasks already linked, so re-confirming one refreshes its scope snapshot.
    """
    from core.module_access import current_availability

    if not current_availability().enabled("tasks"):
        return (Task if kind == "tasks" else Routine).objects.none()
    if kind == "tasks":
        from governance.services.execution_authority import source_link_policy

        # Open work the action can execute: not closed and not a module record that only
        # mirrors a review (those run under their own gate).
        open_activities = Task.objects.filter(
            project__isnull=True, structure_type="ACTIVITY", routine_occurrence__isnull=True
        ).exclude(status__in=TERMINAL_TASK_STATUSES)
        rows = task_queryset_for_user(actor, open_activities)
        # ponytail: the policy reads each source task's snapshot in Python; fine for open tasks.
        context = [
            task.pk
            for task in Task.objects.filter(pk__in=rows.filter(source_managed=True).values("pk")).only(
                "kind", "source_type", "source_snapshot", "source_object_id", "source_key"
            )
            if source_link_policy(task) == "CONTEXT"
        ]
        rows = rows.exclude(pk__in=context)
    else:
        rows = visible_routines(actor)
    if unlinked:
        rows = rows.exclude(planning_action_links__action=action)
    cycle = action.plan_revision.plan.cycle
    if cycle.scope != PlanningScope.INSTITUTIONAL:
        rows = rows.filter(unit__in=cycle.covered_units.all())
    return rows


def project_task_message() -> str:
    return _(
        "Only tasks without a project can be linked to a plan action. Link the task's project to the "
        "action instead."
    )


def is_project_task(actor, kind, pk) -> bool:
    """A task the actor sees that belongs to a project: never eligible (see eligible_targets)."""
    try:
        return kind == "tasks" and task_queryset_for_user(actor).filter(pk=pk, project__isnull=False).exists()
    except (TypeError, ValueError, ValidationError):
        return False


def linked_targets(actor, action, kind):
    """Linked items stay listed and removable after they leave the cycle scope."""
    if kind == "tasks":
        return task_queryset_for_user(
            actor, Task.objects.filter(planning_action_links__action=action)
        ).distinct()
    return visible_routines(actor).filter(planning_action_links__action=action).distinct()


def offered_rows(rows, targets):
    """Keep the summary rows (dicts with an ``id``) whose item ``targets`` still offers."""
    ids = {str(pk) for pk in targets.values_list("pk", flat=True)}
    return [row for row in rows if row["id"] in ids]


def drifted_task_ids(action, task_ids):
    """Linked tasks whose scope changed since the link was confirmed (refused at start once authorized)."""
    from governance.services.planning_solutions import execution_scope_snapshot

    drifted = set()
    for link in PlanningActionTaskLink.objects.filter(action=action, task_id__in=task_ids).select_related(
        "task"
    ):
        try:
            if link.scope_snapshot != execution_scope_snapshot(action, link.task):
                drifted.add(str(link.task_id))
        except ValidationError:
            continue  # the action cannot take execution: re-confirming would fail anyway
    return drifted


def task_link_kind(task):
    if task.kind not in {TaskKind.EXECUTE, TaskKind.ALERT}:
        return "CONTEXT"
    if task.source_managed:
        from governance.services.execution_authority import source_link_policy

        return source_link_policy(task)
    return "EXECUTION"


@transaction.atomic
def link_execution(*, actor, action, target, kind, remove=False):
    if kind not in {"tasks", "routines"}:
        raise ValidationError(_("Invalid execution type."))
    lock_graph()
    PlanningAction.objects.select_for_update().get(pk=action.pk)
    action = action_for_user(actor, action.pk, edit=True)
    model, field, link_model = (
        (Task, "task", PlanningActionTaskLink)
        if kind == "tasks"
        else (Routine, "routine", PlanningActionRoutineLink)
    )
    target = model.objects.select_for_update().get(pk=target.pk)
    allowed = linked_targets if remove else eligible_targets
    if not allowed(actor, action, kind).filter(pk=target.pk).exists():
        if not remove and is_project_task(actor, kind, target.pk):
            raise ValidationError(project_task_message())
        raise PermissionDenied(_("The execution item is outside the authorized scope."))
    values = {"action": action, field: target}
    if remove:
        count, _unused = link_model.objects.filter(**values).delete()
        changed = bool(count)
    else:
        from governance.services.planning_solutions import execution_scope_snapshot

        defaults = {"created_by": actor, "scope_snapshot": execution_scope_snapshot(action, target)}
        if kind == "tasks":
            defaults["kind"] = task_link_kind(target)
        _link, changed = link_model.objects.get_or_create(**values, defaults=defaults)
        if not changed:
            dirty = []
            if _link.scope_snapshot != defaults["scope_snapshot"]:
                _link.scope_snapshot = defaults["scope_snapshot"]
                dirty.append("scope_snapshot")
            if kind == "tasks" and _link.kind != defaults["kind"]:
                _link.kind = defaults["kind"]
                dirty.append("kind")
            if dirty:
                _link.save(update_fields=[*dirty, "updated_at"])
                changed = True
    if changed:
        metadata = {"type": kind, "target": str(target.pk)}
        record_transition(
            action, actor, "EXECUTION_UNLINKED" if remove else "EXECUTION_LINKED", metadata=metadata
        )
        record_transition(
            target,
            actor,
            "PLANNING_UNLINKED" if remove else "PLANNING_LINKED",
            metadata={"action": str(action.pk)},
        )
    return target


def _release_change_tasks(task):
    if not task.source_managed:
        return None
    from governance.services.execution_authority import source_identity

    label, pk, _key = source_identity(task)
    if label != "governance.release":
        return None
    from governance.release_models import ReleaseStage

    changes = ReleaseStage.objects.filter(
        release_id=pk, change__status__in=["ASSESSED", "APPROVED"]
    ).values_list("change_id", flat=True)
    return Task.objects.filter(
        Q(source_snapshot__model_label="governance.changeassessment")
        | Q(source_type="governance.changeassessment"),
        source_managed=True,
        source_object_id__in=[str(change) for change in changes],
    ).exclude(status__in=TERMINAL_TASK_STATUSES)


def _direct_task_actions(task):
    # Operational occurrences inherit the explicit service-operation commitment.
    from governance import models as governance_models

    service_ids = set(
        governance_models.PlanningDemand.objects.filter(
            triage_task=task, triage_service__isnull=False
        ).values_list("triage_service_id", flat=True)
    )
    if task.source_managed:
        from django.apps import apps

        from governance.services.execution_authority import source_identity

        label, pk, _key = source_identity(task)
        try:
            source_model = apps.get_model(label)
        except (LookupError, ValueError):
            source_model = None
        if source_model and any(field.name == "service" for field in source_model._meta.fields):
            service_ids.update(source_model.objects.filter(pk=pk).values_list("service_id", flat=True))
    return PlanningAction.objects.filter(
        Q(task_links__task=task, task_links__kind="EXECUTION")
        | Q(routine_links__routine__occurrences__task=task)
        | Q(execution_mode="SUSTAIN", services__pk__in=service_ids, execution_unit_id=task.unit_id)
    ).distinct()


def task_actions(task):
    direct = _direct_task_actions(task)
    # A release carrying out changes inherits their plan coverage: one link, not two (XCUT-02),
    # but only once every live change (in decision or approved, with an open task) is linked.
    change_tasks = _release_change_tasks(task)
    if change_tasks is not None:
        rows = set(change_tasks.values_list("source_object_id", "planning_action_links__kind"))
        live = {change for change, _kind in rows}
        if live and live == {change for change, kind in rows if kind == "EXECUTION"}:
            return PlanningAction.objects.filter(
                Q(pk__in=direct.values("pk"))
                | Q(task_links__kind="EXECUTION", task_links__task__in=change_tasks)
            ).distinct()
    return direct


def _start_gated(task):
    """Whether starting the task still has to pass the planning gate."""
    if task.planning_started_at:
        return False
    if task.source_managed:
        from governance.services.execution_authority import source_policy, source_started

        from .adapters import get_adapter

        # A source without an adapter (an operational handover) follows the default policy.
        adapter = get_adapter(task.source_type)
        policy, started = (
            (adapter.planning_policy, adapter.planning_started)
            if adapter
            else (source_policy, source_started)
        )
        if policy(task) != "EXECUTION" or started(task):
            return False
    from .project_services import execution_not_started

    return execution_not_started(task)


def _lacks_plan_action(task, actions):
    from governance.services.pdca import planning_enforced

    # Independent work (manual, routine, BPM-created) runs free; linked work is gated by its action;
    # module work only where its module gates (``_start_gated`` applies ``source_policy``).
    return (
        task.source_managed
        and not task.project_id
        and task.kind in {TaskKind.EXECUTE, TaskKind.ALERT}
        and planning_enforced()
        and not actions.exists()
    )


def window_reason(action):
    """The window wording of ``authorization_reason`` when today is outside the action's window, else None."""
    from governance.services.pdca import authorization_reason

    today = timezone.localdate()
    if not action.planned_start <= today <= action.planned_end:
        return authorization_reason(action)
    return None


def _require_actions_with_window_message(actions):
    from governance.services.pdca import require_actions

    try:
        require_actions(actions)
    except ValidationError as exc:
        # Only window causes (after require_actions hides revised copies): say when it starts.
        windows = {window_reason(action) for action in actions} - {None}
        if windows and all(error.message in windows for error in exc.error_list):
            raise
        raise ValidationError(
            _("Execution requires a current plan or urgent authorization. Contact the planning manager.")
        ) from exc


def require_task_start(task):
    """Mark the first authorized start; source callbacks call this before their mutation."""
    if not _start_gated(task):
        return
    actions = task_actions(task)
    from governance.services.pdca import action_authorized, planning_enforced
    from governance.services.planning_solutions import check_execution_scope

    # Only an authorized action's scope gates: a draft revision's copy may still change it.
    for link in task.planning_action_links.filter(kind="EXECUTION").select_related("action__plan_revision"):
        if action_authorized(link.action):
            check_execution_scope(link, task)
    if getattr(task, "routine_occurrence", None):
        routine = task.routine_occurrence.routine
        for link in routine.planning_action_links.select_related("action__plan_revision"):
            if action_authorized(link.action):
                check_execution_scope(link, routine)
    if task.project_id:
        from governance.services.pdca import require_project

        require_project(task.project)
        task.planning_started_at = timezone.now()
        return
    if _lacks_plan_action(task, actions):
        raise ValidationError(
            _("Link this activity or its routine to an authorized plan action before starting.")
        )
    change_tasks = _release_change_tasks(task)
    direct_actions = _direct_task_actions(task) if change_tasks is not None else None
    direct_authorized = bool(
        direct_actions is not None
        and any(action_authorized(action) for action in direct_actions.select_related("plan_revision__plan"))
    )
    if change_tasks is not None and not direct_authorized:
        change_task_list = list(change_tasks)
        if change_task_list:
            live_changes = {change_task.source_object_id for change_task in change_task_list}
            links_by_change = {}
            for link in PlanningActionTaskLink.objects.filter(
                task_id__in=[change_task.pk for change_task in change_task_list], kind="EXECUTION"
            ).select_related("action__plan_revision__plan", "task"):
                links_by_change.setdefault(link.task.source_object_id, []).append(link)
            enforced = planning_enforced()
            for change_id in live_changes:
                links = links_by_change.get(change_id, [])
                if not links:
                    if enforced:
                        raise ValidationError(
                            _(
                                "Link this activity or its routine to an authorized plan action before starting."
                            )
                        )
                    continue
                for link in links:
                    if action_authorized(link.action):
                        check_execution_scope(link, link.task)
                change_actions = PlanningAction.objects.filter(
                    pk__in={link.action_id for link in links}
                ).distinct()
                _require_actions_with_window_message(change_actions)
            task.planning_started_at = timezone.now()
            return
    if actions.exists():
        _require_actions_with_window_message(actions)
        task.planning_started_at = timezone.now()


def execution_summary(actor, action, *, start=None, end=None):
    from .models import with_schedule_rollups
    from .planning import project_references

    action = action_for_user(actor, action.pk)
    tasks = linked_targets(actor, action, "tasks")
    routines = linked_targets(actor, action, "routines")
    kinds = dict(
        PlanningActionTaskLink.objects.filter(action=action, task__in=tasks).values_list("task_id", "kind")
    )
    start = start or action.planned_start
    end = end or min(timezone.localdate(), action.planned_end)
    future_window = bool(start and end and end < start)
    return {
        "effort": consolidated_effort(actor, [action], start=start, end=end),
        "projects": [
            {
                "id": str(p.pk),
                "code": p.code,
                "title": p.title,
                "status": p.status,
                "progress_percent": p.progress_percent,
            }
            for p in with_schedule_rollups(project_references(action, actor))
        ],
        "tasks": [
            {
                "id": str(t.pk),
                "title": t.display_title,
                "status": t.status,
                "due_date": t.due_date,
                "origin": t.origin,
                "kind": kinds[t.pk],
            }
            for t in tasks
        ],
        "routines": [
            {
                "id": str(r.pk),
                "title": r.title,
                "state": r.state,
                "occurrences": (
                    {"expected": 0, "generated": 0, "completed": 0, "cancelled": 0, "overdue": 0}
                    if future_window
                    else occurrence_summary(actor, r, start, end)
                ),
            }
            for r in routines
        ],
    }


def has_nonproject_execution(action):
    return action.task_links.filter(kind="EXECUTION").exists() or action.routine_links.exists()


def consolidated_effort(actor, actions, *, start=None, end=None):
    """Each visible task/time entry contributes once, even when actions share execution."""
    from .catalog_links import module_enabled
    from .models import PlanningActionProjectLink, TaskTimeEntry
    from .permissions import project_queryset_for_user

    action_ids = [action_for_user(actor, action.pk).pk for action in actions]
    project_ids = (
        set(
            project_queryset_for_user(actor, detail=True)
            .filter(
                pk__in=PlanningActionProjectLink.objects.filter(action_id__in=action_ids).values("project_id")
            )
            .values_list("pk", flat=True)
        )
        if action_ids and module_enabled("projects")
        else set()
    )
    activities = Task.objects.filter(
        Q(project_id__in=project_ids)
        | Q(planning_action_links__action_id__in=action_ids, planning_action_links__kind="EXECUTION")
        | Q(routine_occurrence__routine__planning_action_links__action_id__in=action_ids),
        structure_type="ACTIVITY",
    )
    task_ids = task_queryset_for_user(actor, activities).values("pk").distinct()
    if start and end and end < start:
        logged_hours = 0
    else:
        entries = TaskTimeEntry.objects.filter(task_id__in=task_ids)
        if start:
            entries = entries.filter(spent_on__gte=start)
        if end:
            entries = entries.filter(spent_on__lte=end)
        logged_hours = entries.aggregate(total=Sum("hours"))["total"] or 0
    return {
        "task_count": task_ids.count(),
        "logged_hours": logged_hours,
    }


def mark_awaiting_project(tasks):
    """Set ``awaiting_project`` on open tasks of projects not started yet (or active but whose plan
    action window has not opened), so lists show why they wait.

    ``from`` is the project's start gate: while none of its actions' windows is open (one open window
    lets the gate pass), the earliest one ahead; with the gate open, no date (R9-PLAN-04). A planned
    project's tasks wait for its activation anyway; an active project's only while the gate is shut.
    """
    from .models import PlanningActionProjectLink, ProjectStatus

    waiting = [
        task
        for task in tasks
        if task.project_id
        and not task.is_terminal
        and task.project.status in {ProjectStatus.PLANNED, ProjectStatus.ACTIVE}
    ]
    windows = {}
    # The revision in force sets the window, as at the project's start gate (R8-PLAN-03).
    for project_id, start, end in current_action_links(
        PlanningActionProjectLink.objects.filter(project_id__in={task.project_id for task in waiting})
    ).values_list("project_id", "action__planned_start", "action__planned_end"):
        windows.setdefault(project_id, []).append((start, end))
    today = timezone.localdate()
    for task in waiting:
        spans = windows.get(task.project_id, [])
        ahead = [start for start, _end in spans if start and start > today]
        gate = (
            min(ahead)
            if ahead and not any(start and end and start <= today <= end for start, end in spans)
            else None
        )
        planned = task.project.planned_start
        if not spans and task.project.status == ProjectStatus.PLANNED and planned and planned > today:
            gate = planned  # not under a plan action: the project's own planned start
        if gate or task.project.status == ProjectStatus.PLANNED:
            task.awaiting_project = {"from": gate}


def planning_link_required(task):
    """Open activities that `require_task_start` would refuse for lack of a plan action."""
    return not task.is_terminal and _lacks_plan_action(task, task_actions(task)) and _start_gated(task)


def task_planning_context(actor, task):
    from governance.services.pdca import action_authorized

    rows = []
    for action in task_actions(task):
        try:
            visible = action_for_user(actor, action.pk)
        except (PermissionDenied, Http404):
            continue
        rows.append(
            {
                "action": visible,
                "authorized": action_authorized(action),
                "url": reverse("management:planning-pdca", args=[action.plan_revision_id]),
            }
        )
    return rows
