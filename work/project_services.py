"""Shared project rules used by forms, API and operational transitions."""

import json
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from functools import cache
from hashlib import sha256
from types import SimpleNamespace

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance import performance

from .models import (
    TERMINAL_PROJECT_STATUSES,
    CalendarException,
    KeyResult,
    KRContribution,
    OKRCheckIn,
    OKRCycle,
    OKRObjective,
    Project,
    ProjectChange,
    ProjectCharter,
    ProjectCost,
    ProjectRisk,
    ProjectStakeholder,
    ProjectStatus,
    ScheduleBaseline,
    Task,
    TaskActivity,
    TaskAttachment,
    TaskDependency,
    TaskStatus,
    TaskStructure,
)
from .permissions import (
    can_manage_project,
    can_manage_task,
    can_view_project_detail,
    can_view_task,
    can_view_tasks,
)
from .project_configuration import OKR_RESOURCES, require_okr_enabled


class ProjectConflict(ValidationError):
    """The client must reload or simulate again (HTTP 409)."""


def lock_graph():
    # One transaction lock also protects cycle checks across projects.
    # ponytail: global lock. Measured 2026-09-24 (4 board moves + 4 source saves, PostgreSQL):
    # skipping it for source saves only moved the wait to the audit-chain lock (AuditEvent.append,
    # also global until commit) and cut total throughput. Per-project locks pay off only once the
    # audit chain stops serializing writes.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_057])


def require_manager(actor, project):
    if not can_manage_project(actor, project):
        raise PermissionDenied(gettext("You can't run this project."))


def require_detail(actor, project):
    if not can_view_project_detail(actor, project):
        raise PermissionDenied(gettext("Details restricted to the team and authorized managers."))


def record(project, actor, event, description, metadata=None):
    from .services import _project_activity

    _project_activity(project, actor, event, description, metadata=metadata)


def validate_structure(task, *, dependencies=None):
    from .hierarchy import resolve_parent, validate_hierarchy

    resolve_parent(task)
    validate_hierarchy(task)

    def connected(item):
        if dependencies is None:
            return item.incoming_dependencies.exists() or item.outgoing_dependencies.exists()
        return any(dep.predecessor_id == item.pk or dep.successor_id == item.pk for dep in dependencies)

    if task.parent_id:
        current = task.parent
        while current:
            backlog_package = current.structure_type == TaskStructure.PACKAGE and hasattr(
                current, "backlog_entry"
            )
            if (
                current.is_terminal
                and not backlog_package
                and (
                    task._state.adding
                    or Task.objects.filter(pk=task.pk).exclude(parent_id=task.parent_id).exists()
                )
            ):
                raise ValidationError(gettext("Cannot insert items into a closed parent task."))
            if connected(current):
                raise ValidationError(
                    gettext("Remove dependencies before turning a task into a parent task.")
                )
            current = current.parent
    if task.structure_type == TaskStructure.MILESTONE:
        if not task.start_date or task.start_date != task.due_date:
            raise ValidationError(gettext("A milestone requires beginning and ending on the same date."))
    if not task._state.adding:
        if task.structure_type == TaskStructure.PACKAGE and connected(task):
            raise ValidationError(gettext("Parent tasks can't own dependencies."))
        if task.okr_contributions.exclude(key_result__objective__cycle__project_id=task.project_id).exists():
            raise ValidationError(gettext("Remove contributions before moving the task."))
        if task.costs.exists() and (
            task.structure_type != TaskStructure.PACKAGE
            or task.costs.exclude(project_id=task.project_id).exists()
        ):
            raise ValidationError(gettext("A cost delivery must remain as a package in the same project."))
        if (
            OKRCheckIn.objects.filter(attachment__task=task)
            .exclude(key_result__objective__cycle__project_id=task.project_id)
            .exists()
        ):
            raise ValidationError(
                gettext("A task with evidence of check-in must remain in the same project.")
            )
        old = Task.objects.filter(pk=task.pk).first()
        if (
            old
            and old.project_id != task.project_id
            and (task.incoming_dependencies.exists() or task.outgoing_dependencies.exists())
        ):
            raise ValidationError(gettext("Remove dependencies before moving the task."))


def validate_draft_task(task, dependencies):
    """Validate model fields against the proposed dependency graph, without saving."""
    task.clean_fields()
    task.clean(dependencies=dependencies)
    task.validate_unique()
    task.validate_constraints()


def is_group(task):
    return task.structure_type == TaskStructure.PACKAGE or task.children.exists()


def calculate_rollup(tasks):
    """Update grouping instances in memory and return only the changed groups."""
    changed = []
    children = defaultdict(list)
    for task in tasks:
        children[task.parent_id].append(task)

    def visit(task):
        nested = children[task.pk]
        if not nested and task.structure_type != TaskStructure.PACKAGE:
            return
        for child in nested:
            visit(child)
        previous = (task.start_date, task.due_date, task.status)
        active = [child for child in nested if child.status != TaskStatus.CANCELLED]
        starts = [child.start_date for child in active if child.start_date]
        ends = [child.due_date for child in active if child.due_date]
        task.start_date = min(starts) if starts else None
        task.due_date = max(ends) if ends else None
        if not nested:
            task.status = task.status if task.is_terminal else TaskStatus.TODO
        elif not active:
            task.status = TaskStatus.CANCELLED
        elif all(child.status == TaskStatus.DONE for child in active):
            task.status = TaskStatus.DONE
        elif all(child.status == TaskStatus.TODO for child in active):
            task.status = TaskStatus.TODO
        else:
            task.status = TaskStatus.IN_PROGRESS
        if previous == (task.start_date, task.due_date, task.status):
            return
        task.closed_at = timezone.now() if task.is_terminal else None
        changed.append(task)

    for task in children[None]:
        visit(task)

    return changed


_deferred_rollups = ContextVar("deferred_rollups", default=None)


@contextmanager
def deferred_rollup():
    """Roll each project up once on exit, not after every task save of a bulk schedule write."""
    pending = {}
    token = _deferred_rollups.set(pending)
    try:
        yield
    finally:
        _deferred_rollups.reset(token)
    for project in pending.values():
        rollup(project)


def defer_rollup(project):
    """Queue ``project`` inside ``deferred_rollup``; False when it must roll up now."""
    pending = _deferred_rollups.get()
    if pending is None:
        return False
    pending.setdefault(project.pk, project)
    return True


def rollup(project):
    if project is None:
        return
    tasks = project.tasks.only("parent_id", "structure_type", "status", "start_date", "due_date", "closed_at")
    for task in calculate_rollup(list(tasks.order_by("position", "pk"))):
        Task.objects.filter(pk=task.pk).update(
            start_date=task.start_date,
            due_date=task.due_date,
            status=task.status,
            closed_at=task.closed_at,
            updated_at=timezone.now(),
        )


def validate_dependency(dependency, *, dependencies=None, grouped=None):
    predecessor, successor = dependency.predecessor, dependency.successor
    if predecessor.pk == successor.pk:
        raise ValidationError(gettext("A task cannot depend on itself."))
    if not predecessor.project_id or not successor.project_id:
        raise ValidationError(gettext("Dependencies require project tasks."))
    groups = (
        (is_group(predecessor) or is_group(successor))
        if grouped is None
        else any(
            task.pk in grouped or task.structure_type == TaskStructure.PACKAGE
            for task in (predecessor, successor)
        )
    )
    if groups:
        raise ValidationError(gettext("Dependencies cannot involve parent tasks."))
    if successor.source_managed:
        raise ValidationError(gettext("External tasks may only be predecessors."))
    if not all((predecessor.start_date, predecessor.due_date, successor.start_date, successor.due_date)):
        raise ValidationError(gettext("Both tasks need full dates."))
    if dependencies is None:
        # Walk forward from the successor one level per query instead of loading every edge.
        edges = TaskDependency.objects.exclude(pk=dependency.pk)
        frontier, visited = {successor.pk}, set()
        while frontier:
            if predecessor.pk in frontier:
                raise ValidationError(gettext("Dependency would create a cycle."))
            visited |= frontier
            successors = edges.filter(predecessor_id__in=frontier).values_list("successor_id", flat=True)
            frontier = set(successors) - visited
        return
    graph = defaultdict(list)
    for dep in dependencies:
        if dep.pk != dependency.pk:
            graph[dep.predecessor_id].append(dep.successor_id)
    pending, visited = [successor.pk], set()
    while pending:
        node = pending.pop()
        if node == predecessor.pk:
            raise ValidationError(gettext("Dependency would create a cycle."))
        if node not in visited:
            visited.add(node)
            pending.extend(graph[node])


class _RollupRow(SimpleNamespace):
    """The fields calculate_rollup reads; far cheaper to build than a model copy."""

    is_terminal = Task.is_terminal


class WorkCalendar:
    def __init__(self, project):
        self.exceptions = {
            exception.date: exception.working for exception in project.calendar_exceptions.all()
        }
        # Sorted dates with a running sum of each exception's deviation from the weekday rule.
        self._dates = sorted(self.exceptions)
        self._deviation = [0]
        for day in self._dates:
            self._deviation.append(self._deviation[-1] + int(self.exceptions[day]) - int(day.weekday() < 5))

    def working(self, day):
        return self.exceptions.get(day, day.weekday() < 5)

    def add(self, day, count):
        direction = 1 if count >= 0 else -1
        remaining = abs(count)
        step = timedelta(days=direction)
        # Jump whole weeks while the span holds no more working days than remain.
        weeks = remaining // 5
        while weeks:
            try:
                target = day + timedelta(weeks=weeks * direction)
                span = (
                    self.duration(day + step, target) if direction > 0 else self.duration(target, day + step)
                )
            except OverflowError:
                weeks //= 2
                continue
            if span < remaining or (span == remaining and self.working(target)):
                day, remaining = target, remaining - span
                weeks = remaining // 5
            else:
                weeks //= 2
        while remaining:
            try:
                day += step
            except OverflowError as exc:
                raise ValidationError(gettext("Schedule exceeds the supported calendar range.")) from exc
            if self.working(day):
                remaining -= 1
        return day

    def next_working(self, day):
        return day if self.working(day) else self.add(day, 1)

    def duration(self, start, end):
        days = (end - start).days + 1
        if days <= 0:
            return 0
        weeks, remainder = divmod(days, 7)
        count = weeks * 5 + sum((start.weekday() + i) % 7 < 5 for i in range(remainder))
        return (
            count
            + self._deviation[bisect_right(self._dates, end)]
            - self._deviation[bisect_left(self._dates, start)]
        )


def execution_start(task):
    """Resolve the current cycle from immutable history, or the in-memory draft."""
    if hasattr(task, "_gantt_execution_start"):
        return task._gantt_execution_start
    if hasattr(task, "_workspace_execution_start"):
        return task._workspace_execution_start
    started, unstarted = None, False
    # Read the prefetch cache directly; building the related manager per task dominates large schedules.
    events = getattr(task, "_prefetched_objects_cache", {}).get("activities")
    if events is None:
        events = task.activities.all()
    for event in sorted(events, key=lambda event: (event.created_at, str(event.pk))):
        target = event.metadata.get("to") if event.event_type in {"STATUS_CHANGED", "SOURCE_CLOSED"} else None
        previous = event.metadata.get("from")
        if "policy_version" in event.metadata:
            from datetime import date

            value = event.metadata.get("execution_start")
            started = date.fromisoformat(value) if value else None
            unstarted = event.metadata["execution_unstarted"]
            continue
        if (
            event.event_type
            in {"CREATED", "SOURCE_CREATED", "RETURNED_TO_POOL", "SOURCE_REOPENED", "SOURCE_REASSIGNED"}
            or target == "TODO"
        ):
            started, unstarted = None, True
        elif target in {"IN_PROGRESS", "DONE"} or (
            event.event_type == "SOURCE_CLOSED" and task.status == TaskStatus.DONE
        ):
            if previous in {"IN_PROGRESS", "WAITING"}:
                unstarted = False
            if started is None and (previous == "TODO" or unstarted):
                started = timezone.localtime(event.created_at).date()
            unstarted = False
        elif target == "BLOCKED":
            unstarted = previous == "TODO"
    return started


def execution_not_started(task):
    if execution_start(task) is not None:
        return False
    if hasattr(task, "_gantt_execution_unstarted"):
        return task._gantt_execution_unstarted
    if hasattr(task, "_workspace_execution_unstarted"):
        return task._workspace_execution_unstarted
    prefetched = getattr(task, "_prefetched_objects_cache", {}).get("activities")
    if prefetched is not None:
        event = max(
            (event for event in prefetched if event.event_type == "STATUS_CHANGED"),
            key=lambda event: (event.created_at, str(event.pk)),
            default=None,
        )
    else:
        event = task.activities.order_by("-created_at", "-pk").filter(event_type="STATUS_CHANGED").first()
    if event and "policy_version" in event.metadata:
        return event.metadata["execution_unstarted"]
    if task.status in {TaskStatus.TODO, TaskStatus.CANCELLED}:
        return True
    if task.status == TaskStatus.BLOCKED:
        return bool(event and event.metadata.get("from") == "TODO" and event.metadata.get("to") == "BLOCKED")
    return False


def dependency_bound(dependency, start, end, calendar):
    origin = end if dependency.dependency_type[0] == "F" else start
    if origin is None:
        return None
    result = calendar.add(origin, dependency.lag + (dependency.dependency_type == "FS"))
    return calendar.next_working(result)


def dependency_ready(dependency, today=None, calendars=None):
    predecessor = dependency.predecessor
    if dependency.dependency_type[0] == "F":
        if predecessor.status != TaskStatus.DONE or predecessor.closed_at is None:
            return False
        actual = timezone.localtime(predecessor.closed_at).date()
    else:
        actual = execution_start(predecessor)
        if actual is None:
            return False
    project = dependency.successor.project
    calendars = {} if calendars is None else calendars
    if project.pk not in calendars:
        calendars[project.pk] = WorkCalendar(project)
    bound = dependency_bound(dependency, actual, actual, calendars[project.pk])
    return (today or timezone.localdate()) >= bound


def dependency_conflicts(task, action="done", dependencies=None):
    incoming = (
        task.incoming_dependencies.select_related("predecessor", "successor__project")
        if dependencies is None
        else dependencies
    )
    calendars = {}
    return any(
        dep.successor_id == task.pk
        and (action == "done" or dep.dependency_type[1] == "S")
        and not dependency_ready(dep, calendars=calendars)
        for dep in incoming
    )


def validate_executed_dependency(dependency):
    successor = dependency.successor
    if dependency.dependency_type[1] == "F":
        if successor.status != TaskStatus.DONE:
            return
        event = timezone.localtime(successor.closed_at).date() if successor.closed_at else None
    else:
        event = execution_start(successor)
        if event is None and execution_not_started(successor):
            return
    if event is None or not dependency_ready(dependency, event):
        message = gettext(
            "The relationship would invalidate an already executed event from the successor; check the execution history."
        )
        if successor.project_id and not successor.project.task_workflow["require_dependencies"]:
            return [message]
        raise ValidationError(message)
    return []


def successor_event_executed(dependency):
    return (
        dependency.successor.status == TaskStatus.DONE
        if dependency.dependency_type[1] == "F"
        else not execution_not_started(dependency.successor)
    )


def guard_execution_reset(task, dependencies=None):
    outgoing = (
        task.outgoing_dependencies.select_related("successor") if dependencies is None else dependencies
    )
    for dep in outgoing:
        if dep.predecessor_id != task.pk:
            continue
        executed = successor_event_executed(dep)
        if executed:
            raise ValidationError(
                gettext("Resumption would invalidate a successor already initiated or completed.")
            )


def guard_transition(task, action, *, dependencies=None, grouped=None):
    group = (
        is_group(task)
        if grouped is None
        else task.pk in grouped or task.structure_type == TaskStructure.PACKAGE
    )
    children = task.children.exists() if grouped is None else task.pk in grouped
    if group and not (action == "cancel" and not children):
        raise ValidationError(gettext("The status of a parent task is calculated from its subtasks."))
    if action in {"start", "done"} and dependency_conflicts(task, action, dependencies):
        event = (
            gettext("start") if action == "start" else gettext("conclusion (including starting requirements)")
        )
        raise ValidationError(
            gettext(
                "Pending dependence of {value0}: Unexecuted predecessor event, insufficient history or interval on pending business days."
            ).format(value0=f"{event}")
        )
    if action == "reopen":
        guard_execution_reset(task, dependencies)
    if (
        action == "done"
        and task.structure_type == TaskStructure.MILESTONE
        and not task.acceptance_criteria.strip()
    ):
        raise ValidationError(gettext("Register the accept criteria for the milestone."))


@transaction.atomic
def save_dependency(
    *,
    actor,
    predecessor,
    successor,
    lag=0,
    instance=None,
    justification="",
    remove=False,
    dependency_type=None,
    preview_token=None,
):
    lock_graph()

    def require_endpoint_manager(tasks):
        # Unlinking from a closed project needs only the open side's manager.
        closed = [task.project.status in TERMINAL_PROJECT_STATUSES for task in tasks]
        for task, is_closed in zip(tasks, closed, strict=True):
            if not (remove and is_closed and not all(closed)):
                require_manager(actor, task.project)

    if instance is not None:
        instance = TaskDependency.objects.select_for_update().get(pk=instance.pk)
        require_endpoint_manager((instance.predecessor, instance.successor))
        if not can_view_task(actor, instance.predecessor) or not can_view_task(actor, instance.successor):
            raise PermissionDenied(gettext("Restricted dependence."))
        if not justification.strip():
            raise ValidationError(gettext("Please inform the justification for the change in dependence."))
    predecessor = Task.objects.select_for_update().get(pk=predecessor.pk)
    successor = Task.objects.select_for_update().get(pk=successor.pk)
    for task in (predecessor, successor):
        if not task.project_id:
            raise ValidationError(gettext("Dependencies require project tasks."))
        if not can_view_task(actor, task):
            raise PermissionDenied(gettext("Restricted assignment."))
    require_endpoint_manager((predecessor, successor))
    dependency = instance or TaskDependency(created_by=actor)
    old = (
        {
            "predecessor": str(dependency.predecessor_id),
            "successor": str(dependency.successor_id),
            "lag": dependency.lag,
            "dependency_type": dependency.dependency_type,
        }
        if instance
        else None
    )
    dependency.predecessor, dependency.successor, dependency.lag = predecessor, successor, lag
    dependency.dependency_type = dependency_type or dependency.dependency_type
    from .scheduling import persist_calculation, review_mutation

    if not remove:
        dependency.clean_fields()
        dependency.clean()
        dependency.transition_warnings = validate_executed_dependency(dependency) or []
    calculation = review_mutation(
        actor=actor,
        project=successor.project,
        dependency=dependency,
        remove=remove,
        preview_token=preview_token,
        request_values={
            "dependency": str(instance.pk) if instance else "new",
            "predecessor": str(predecessor.pk),
            "successor": str(successor.pk),
            "lag": lag,
            "type": dependency.dependency_type,
            "remove": remove,
            "justification": justification,
        },
    )
    if remove:
        dependency.delete()
    else:
        dependency.full_clean()
        dependency.transition_warnings = validate_executed_dependency(dependency) or []
        dependency.save()
    persist_calculation(actor, successor.project, calculation)
    for project in {predecessor.project, successor.project}:
        record(
            project,
            actor,
            "DEPENDENCY_CHANGED",
            gettext("Dependence removed.") if remove else gettext("Registered dependence."),
            {
                "before": old,
                "predecessor": str(predecessor.pk),
                "successor": str(successor.pk),
                "lag": lag,
                "dependency_type": dependency.dependency_type,
                "justification": justification,
            },
        )
    return dependency


def schedule_tasks(projects, queryset=None):
    """Every task of ``projects`` keyed by str(pk), sharing the given project instances.

    Loads only what scheduling, visibility and the snapshot read: select_related would
    build one Project per task, and the free-text columns are never used here.
    """
    by_pk = {p.pk: p for p in projects}
    queryset = (Task.objects if queryset is None else queryset).filter(project__in=projects)
    tasks = {}
    for task in queryset.defer("description", "acceptance_criteria", "status_note"):
        task.project = by_pk[task.project_id]
        # A plain list: only execution_start/execution_not_started read it. prefetch_related
        # would build a queryset per task and send every task id as a parameter.
        task._prefetched_objects_cache = {"activities": []}
        tasks[str(task.pk)] = task
    events = TaskActivity.objects.filter(task__project__in=projects).only(
        "task_id", "event_type", "metadata", "created_at"
    )
    for event in events:
        if task := tasks.get(str(event.task_id)):
            task._prefetched_objects_cache["activities"].append(event)
    return tasks


def schedule_dependencies(projects):
    """Dependencies with both endpoints in ``projects``, via subqueries rather than id lists."""
    ids = Task.objects.filter(project__in=projects).values("pk")
    return list(TaskDependency.objects.filter(predecessor_id__in=ids, successor_id__in=ids))


def schedule_snapshot(projects, *, facts=None, tasks=None, dependencies=None):
    """``tasks``: every task of ``projects``, already loaded with activities, to avoid a second load.

    ``dependencies``: every dependency touching them; the connected project set is closed, so
    the dependencies loaded for the calculation are exactly the snapshot's.
    """
    if facts is not None:
        tasks = facts.tasks.values()
    elif tasks is None:
        tasks = Task.objects.filter(project__in=projects).prefetch_related("activities")
    tasks = sorted(tasks, key=lambda task: task.pk)
    # No "today" here: apply paths recompute and compare the reviewed result instead.
    return {
        "projects": [
            {
                "id": str(p.pk),
                "start": p.planned_start.isoformat(),
                "end": p.planned_end.isoformat(),
                "version": p.updated_at.isoformat(),
                "default_scheduling_mode": p.default_scheduling_mode,
                "needs_recalculation": p.schedule_needs_recalculation,
                "workflow": p.task_workflow,
                "status": p.status,
            }
            for p in sorted(projects, key=lambda p: str(p.pk))
        ],
        "tasks": [
            {
                "id": str(t.pk),
                "project": str(t.project_id),
                "parent": str(t.parent_id) if t.parent_id else None,
                "title": t.title,
                "type": t.structure_type,
                "position": t.position,
                "start": t.start_date.isoformat() if t.start_date else None,
                "end": t.due_date.isoformat() if t.due_date else None,
                "version": t.updated_at.isoformat(),
                "source_managed": t.source_managed,
                "execution_unstarted": execution_not_started(t),
                "status": t.status,
                "scheduling_mode": t.scheduling_mode,
                "working_duration": t.working_duration,
                "earliest_start": t.earliest_start.isoformat() if t.earliest_start else None,
                "deadline": t.deadline.isoformat() if t.deadline else None,
                "closed_at": t.closed_at.isoformat() if t.closed_at else None,
                "execution_start": start.isoformat() if (start := execution_start(t)) else None,
            }
            for t in tasks
        ],
        "dependencies": [
            {
                "id": str(d.pk),
                "predecessor": str(d.predecessor_id),
                "successor": str(d.successor_id),
                "lag": d.lag,
                "dependency_type": d.dependency_type,
                "version": d.updated_at.isoformat(),
            }
            for d in (
                facts.dependencies
                if facts is not None
                else sorted(dependencies, key=lambda d: d.pk)
                if dependencies is not None
                else TaskDependency.objects.filter(
                    Q(predecessor__project__in=projects) | Q(successor__project__in=projects)
                ).order_by("pk")
            )
        ],
        "calendar": [
            {"project": str(c.project_id), "date": c.date.isoformat(), "working": c.working}
            for c in (
                facts.calendar()
                if facts is not None
                else CalendarException.objects.filter(project__in=projects).order_by("project_id", "date")
            )
        ],
    }


def fingerprint(snapshot):
    def canonical(value):
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items() if key != "structure_label"}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        return value

    return sha256(json.dumps(canonical(snapshot), sort_keys=True).encode()).hexdigest()


def connected_project_ids(project_ids):
    """Projects linked to these through task dependencies, loaded one level per query."""
    ids = frontier = set(project_ids)
    while frontier:
        # Two index lookups per level; an OR across both endpoints scans every task.
        tasks = Task.objects.filter(project_id__in=frontier).values("pk")
        forward = TaskDependency.objects.filter(predecessor_id__in=tasks)
        backward = TaskDependency.objects.filter(successor_id__in=tasks)
        neighbors = forward.values_list("successor__project_id", flat=True).union(
            backward.values_list("predecessor__project_id", flat=True)
        )
        frontier = {pk for pk in neighbors if pk} - ids
        ids = ids | frontier
    return ids


def connected_projects(project):
    return list(Project.objects.filter(pk__in=connected_project_ids({project.pk})).order_by("pk"))


def calculate_schedule(*, projects, tasks, dependencies, changes, project_dates=None):
    """Pure forward scheduling: manual dates are anchors, automatic dates are ASAP."""
    dependencies = list(dependencies)
    project_dates = project_dates or {}
    calendars = {p.pk: WorkCalendar(p) for p in projects}
    dates = {key: (t.start_date, t.due_date) for key, t in tasks.items()}
    grouped = {str(t.parent_id) for t in tasks.values() if t.parent_id}
    fixed = {
        key
        for key, t in tasks.items()
        if t.status != TaskStatus.TODO
        or t.source_managed
        or key in grouped
        or t.structure_type == TaskStructure.PACKAGE
    }
    constraints = {key: t.earliest_start for key, t in tasks.items()}
    durations = {key: t.working_duration for key, t in tasks.items()}
    warnings, conflicts = [], []
    for key, change in changes.items():
        if key not in tasks or key in fixed:
            raise ValidationError(gettext("Only uninitiated, locally managed leaf tasks can be rescheduled."))
        start, end = change["start"], change["end"]
        cal = calendars[tasks[key].project_id]
        if start > end:
            raise ValidationError(gettext("Report ordered dates on business days."))
        if tasks[key].structure_type == TaskStructure.MILESTONE and start != end:
            raise ValidationError(gettext("A milestone has a zero-duration."))
        dates[key] = start, end
        durations[key] = (
            0 if tasks[key].structure_type == TaskStructure.MILESTONE else cal.duration(start, end)
        )
        if tasks[key].scheduling_mode == "AUTO":
            constraints[key] = start
    incoming, outgoing = defaultdict(list), defaultdict(list)
    indegree = dict.fromkeys(tasks, 0)
    # Once per predecessor, not per edge: it walks the task's activity history.
    started = cache(execution_start)
    for dep in dependencies:
        left, right = str(dep.predecessor_id), str(dep.successor_id)
        if left not in tasks or right not in tasks:
            raise ValidationError(gettext("Dependency outside the available schedule."))
        incoming[right].append(dep)
        outgoing[left].append(right)
        indegree[right] += 1
    queue = deque(sorted(key for key in tasks if not indegree[key]))
    processed = 0
    while queue:
        key = queue.popleft()
        processed += 1
        task = tasks[key]
        cal = calendars[task.project_id]
        start, end = dates[key]
        duration = durations[key]
        if duration is None and start and end:
            duration = 0 if task.structure_type == TaskStructure.MILESTONE else cal.duration(start, end)
        anchor = project_dates.get(str(task.project_id), {}).get("start", task.project.planned_start)
        earliest = max(anchor, constraints[key] or anchor)
        earliest = cal.next_working(earliest)
        manual_violation = bool(start and start < earliest)
        for dep in incoming[key]:
            predecessor = tasks[str(dep.predecessor_id)]
            left_start, left_end = dates[str(predecessor.pk)]
            actual_start = started(predecessor)
            if actual_start:
                left_start = actual_start
            if predecessor.status == TaskStatus.DONE and predecessor.closed_at:
                left_end = timezone.localtime(predecessor.closed_at).date()
            if (
                dep.dependency_type[0] == "S" and not actual_start and not execution_not_started(predecessor)
            ) or (
                dep.dependency_type[0] == "F"
                and predecessor.status == TaskStatus.DONE
                and not predecessor.closed_at
            ):
                warnings.append(
                    gettext(
                        "%(task)s: insufficient execution history; scheduled dates are used for forecasting."
                    )
                    % {"task": predecessor.title}
                )
            bound = dependency_bound(dep, left_start, left_end, cal)
            if bound is None or duration is None:
                conflicts.append(gettext("Dependency requires complete dates or a calculable duration."))
                continue
            event = start if dep.dependency_type[1] == "S" else end
            manual_violation = manual_violation or bool(event and event < bound)
            if dep.dependency_type[1] == "F":
                bound = cal.add(bound, -max(0, duration - 1))
            earliest = max(earliest, bound)
        if task.scheduling_mode == "AUTO" and key not in fixed:
            if (
                duration is None
                or duration < 0
                or (duration == 0 and task.structure_type != TaskStructure.MILESTONE)
            ):
                conflicts.append(
                    gettext("%(task)s: automatic scheduling requires a valid working duration.")
                    % {"task": task.title}
                )
            else:
                dates[key] = earliest, cal.add(earliest, max(0, duration - 1))
        elif manual_violation:
            warnings.append(
                gettext("%(task)s: fixed or manual dates conflict with scheduling constraints.")
                % {"task": task.title}
            )
        for right in outgoing[key]:
            indegree[right] -= 1
            if not indegree[right]:
                queue.append(right)
    if processed != len(tasks):
        raise ValidationError(gettext("The schedule contains a cycle."))
    # Include derived summary dates in the reviewed result without mutating inputs.
    rolled = [
        _RollupRow(
            pk=task.pk,
            parent_id=task.parent_id,
            structure_type=task.structure_type,
            status=task.status,
            closed_at=task.closed_at,
            start_date=dates[key][0],
            due_date=dates[key][1],
        )
        for key, task in tasks.items()
    ]
    for item in calculate_rollup(rolled):
        dates[str(item.pk)] = item.start_date, item.due_date
    if set(project_dates) - {str(p.pk) for p in projects}:
        raise ValidationError(gettext("Project off schedule."))
    for item in projects:
        limits = project_dates.get(str(item.pk), {"start": item.planned_start, "end": item.planned_end})
        if limits["start"] > limits["end"]:
            raise ValidationError(gettext("Invalid project period."))
        for key, task in tasks.items():
            if task.project_id != item.pk or key in grouped:
                continue
            start, end = dates[key]
            if start and start < limits["start"]:
                conflicts.append(gettext("Scheduled start cannot precede the project start."))
            if end and end > limits["end"]:
                warnings.append(
                    gettext("%(task)s: forecast exceeds the approved project target.") % {"task": task.title}
                )
            if task.deadline and not task.is_terminal and task.deadline < timezone.localdate():
                warnings.append(gettext("%(task)s: task deadline has passed.") % {"task": task.title})
            if end and task.deadline and end > task.deadline:
                warnings.append(
                    gettext("%(task)s: forecast exceeds the task deadline.") % {"task": task.title}
                )
        if item.okr_cycles.filter(Q(start_date__lt=limits["start"]) | Q(end_date__gt=limits["end"])).exists():
            conflicts.append(
                gettext("The period would leave OKR cycles outside the approved project period.")
            )
    proposed = [
        {
            "id": key,
            "title": tasks[key].title,
            "before_start": tasks[key].start_date.isoformat() if tasks[key].start_date else None,
            "before_end": tasks[key].due_date.isoformat() if tasks[key].due_date else None,
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
        }
        for key, (start, end) in dates.items()
        if (start, end) != (tasks[key].start_date, tasks[key].due_date)
    ]
    return proposed, list(dict.fromkeys(conflicts)), list(dict.fromkeys(warnings))


def simulate_schedule(*, actor, project, changes, project_dates=None):
    projects = connected_projects(project)
    from .services import baseline_dates_locked

    for item in projects:
        require_manager(actor, item)
        dates = (project_dates or {}).get(str(item.pk))
        if (
            dates
            and baseline_dates_locked(item)
            and (dates["start"], dates["end"]) != (item.planned_start, item.planned_end)
        ):
            raise ValidationError(
                gettext("{code} is active: request a change to move its planned dates.").format(
                    code=item.code
                )
            )
    tasks = schedule_tasks(projects)
    if not can_view_tasks(actor, tasks.values()):
        raise PermissionDenied(
            gettext("The schedule contains restricted tasks; look for a manager with access to the set.")
        )
    dependencies = schedule_dependencies(projects)
    snapshot = schedule_snapshot(projects, tasks=tasks.values(), dependencies=dependencies)
    proposed, conflicts, warnings = calculate_schedule(
        projects=projects,
        tasks=tasks,
        dependencies=dependencies,
        changes=changes,
        project_dates=project_dates,
    )
    project_dates = project_dates or {}
    payload = {
        "actor": actor.pk,
        "project": str(project.pk),
        "fingerprint": fingerprint(snapshot),
        "changes": {key: {k: v.isoformat() for k, v in val.items()} for key, val in changes.items()},
        "project_dates": {
            key: {k: v.isoformat() for k, v in val.items()} for key, val in project_dates.items()
        },
    }
    return {
        "changes": proposed,
        "warnings": warnings,
        "conflicts": list(dict.fromkeys(conflicts)),
        "project_dates": payload["project_dates"],
        "token": signing.dumps(payload, salt="work.schedule"),
    }


@transaction.atomic
def apply_schedule(*, actor, project, token):
    lock_graph()
    try:
        payload = signing.loads(token, salt="work.schedule", max_age=3600)
    except signing.BadSignature as exc:
        raise ProjectConflict(gettext("The simulation has expired or is invalid; simulate again.")) from exc
    if payload["actor"] != actor.pk or payload["project"] != str(project.pk):
        raise PermissionDenied(gettext("This simulation belongs to another user or project."))
    projects = connected_projects(project)
    list(Project.objects.select_for_update().filter(pk__in=[p.pk for p in projects]).order_by("pk"))
    locked = schedule_tasks(projects, Task.objects.select_for_update().order_by("pk"))
    # The same dependency filter as simulate_schedule, so both fingerprints read the same rows.
    dependencies = schedule_dependencies(projects)
    snapshot = schedule_snapshot(projects, tasks=locked.values(), dependencies=dependencies)
    if fingerprint(snapshot) != payload["fingerprint"]:
        raise ProjectConflict(gettext("The schedule has changed; simulate again."))
    changes = {
        key: {k: date.fromisoformat(v) for k, v in val.items()} for key, val in payload["changes"].items()
    }
    limits = {
        key: {k: date.fromisoformat(v) for k, v in val.items()}
        for key, val in payload["project_dates"].items()
    }
    result = simulate_schedule(actor=actor, project=project, changes=changes, project_dates=limits)
    if result["conflicts"]:
        raise ValidationError(result["conflicts"])
    for key, val in limits.items():
        Project.objects.filter(pk=key).update(
            planned_start=val["start"], planned_end=val["end"], updated_by=actor, updated_at=timezone.now()
        )
    from .scheduling import normalize_task

    with deferred_rollup():
        for key, edit in changes.items():
            task = Task.objects.get(pk=key)
            task.start_date, task.due_date = edit["start"], edit["end"]
            normalize_task(task, {"start_date": edit["start"], "due_date": edit["end"]})
            task.full_clean()
            task.save()
        for change in result["changes"]:
            task = Task.objects.get(pk=change["id"])
            task.start_date, task.due_date = (
                date.fromisoformat(change["start"]) if change["start"] else None,
                date.fromisoformat(change["end"]) if change["end"] else None,
            )
            task.updated_by = actor
            task.full_clean()
            task.save()
    Project.objects.filter(pk__in=[p.pk for p in projects]).update(schedule_needs_recalculation=False)
    owners = {
        str(pk): owner
        for pk, owner in Task.objects.filter(pk__in=[c["id"] for c in result["changes"]]).values_list(
            "pk", "project_id"
        )
    }
    for item in projects:
        rollup(item)
        record(
            item,
            actor,
            "SCHEDULE_APPLIED",
            gettext("Time frame rescheduled after simulation."),
            {
                "changes": [c for c in result["changes"] if owners.get(c["id"]) == item.pk],
                "project_dates": payload["project_dates"].get(str(item.pk)),
            },
        )
    return result


@transaction.atomic
def create_baseline(*, actor, project, title, justification):
    lock_graph()
    require_manager(actor, project)
    if not justification.strip():
        raise ValidationError(gettext("Please state the justification for the baseline."))
    if not can_view_tasks(actor, project.tasks.all()):
        raise PermissionDenied(gettext("The project contains restricted tasks."))
    baseline = ScheduleBaseline(
        project=project,
        title=title,
        justification=justification,
        snapshot=schedule_snapshot([project]),
        created_by=actor,
    )
    if not baseline_visible(actor, baseline):
        raise PermissionDenied(gettext("The baseline contains restricted dependencies."))
    baseline.full_clean()
    baseline.save()
    record(
        project,
        actor,
        "BASELINE_CREATED",
        gettext("Baseline registered."),
        {"baseline": str(baseline.pk), "justification": justification},
    )
    return baseline


@transaction.atomic
def move_card(*, actor, task, version, action="", target_status=None, justification="", before=None):
    from .services import transition_task

    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    require_detail(actor, task.project)
    from .project_configuration import require_project_view

    require_project_view(task.project, "kanban")
    if not can_view_task(actor, task):
        raise PermissionDenied(gettext("Restricted assignment."))
    try:
        expected_version = parse_datetime(version)
    except (ValueError, TypeError):
        expected_version = None
    if task.updated_at != expected_version:
        raise ProjectConflict(gettext("The card changed; refresh the board."))
    if is_group(task):
        raise ValidationError(gettext("Parent tasks aren't cards."))
    from .task_workflow import resolve_target

    if action and target_status:
        resolve_target(action, target_status)
    if target_status == task.status:
        target_status = None
    if action or target_status:
        task = transition_task(
            actor=actor, task=task, action=action, target_status=target_status, justification=justification
        )
    elif not has_action_capability(
        actor,
        CapabilityCode.TASKS_MANAGE,
        "update",
        unit_id=str(task.unit_id or ""),
    ) or (task.assignee_id != actor.pk and not can_manage_task(actor, task)):
        raise PermissionDenied(gettext("You can't order this card."))
    siblings = list(
        Task.objects.select_for_update()
        .filter(project=task.project, status=task.status)
        .exclude(pk=task.pk)
        .order_by("board_position", "pk")
    )
    if before:
        index = next(
            (i for i, t in enumerate(siblings) if str(t.pk) == str(before) and can_view_task(actor, t)), None
        )
        if index is None:
            raise ValidationError(gettext("Invalid destination position."))
        siblings.insert(index, task)
    else:
        siblings.append(task)
    now = timezone.now()
    for index, sibling in enumerate(siblings):
        if sibling.board_position != index or sibling.pk == task.pk:
            Task.objects.filter(pk=sibling.pk).update(board_position=index, updated_at=now)
    record(
        task.project,
        actor,
        "BOARD_MOVED",
        gettext("Busy card."),
        {"task": str(task.pk), "status": task.status},
    )
    task.refresh_from_db()
    return task


RESOURCE_MODELS = {
    "calendar": CalendarException,
    "cycles": OKRCycle,
    "objectives": OKRObjective,
    "key-results": KeyResult,
    "check-ins": OKRCheckIn,
    "contributions": KRContribution,
    "charter": ProjectCharter,
    "stakeholders": ProjectStakeholder,
    "costs": ProjectCost,
    "risks": ProjectRisk,
    "changes": ProjectChange,
}
RESOURCE_FIELDS = {
    "calendar": ["date", "working", "label"],
    "cycles": ["title", "start_date", "end_date"],
    "objectives": ["cycle", "title", "owner"],
    "key-results": [
        "objective",
        "title",
        "owner",
        "unit_of_measure",
        "initial_value",
        "target_value",
        "direction",
        "due_date",
        "indicator",
        "ambition",
    ],
    "check-ins": [
        "key_result",
        "date",
        "value",
        "confidence",
        "comment",
        "evidence_reference",
        "attachment",
        "corrects",
    ],
    "contributions": ["key_result", "task"],
    "charter": ["justification", "scope", "sponsor", "success_criteria", "acceptance", "lessons_learned"],
    "stakeholders": ["name", "role", "expectations"],
    "costs": ["delivery", "description", "estimated", "actual"],
    "risks": [
        "title",
        "probability",
        "impact",
        "risk_owner",
        "status",
        "assessment",
        "response",
        "institutional_risk",
    ],
    "changes": [
        "title",
        "justification",
        "scope_impact",
        "schedule_impact",
        "cost_impact",
        "proposed_scope",
        "planned_start",
        "planned_end",
        "cost",
        "proposed_estimated",
    ],
}


def resource_project(obj):
    if isinstance(obj, OKRObjective):
        return obj.cycle.project
    if isinstance(obj, KeyResult):
        return obj.objective.cycle.project
    if isinstance(obj, (OKRCheckIn, KRContribution)):
        return obj.key_result.objective.cycle.project
    return obj.project


def resource_cycle(obj):
    if isinstance(obj, OKRCycle):
        return obj
    if isinstance(obj, OKRObjective):
        return obj.cycle
    if isinstance(obj, KeyResult):
        return obj.objective.cycle
    if isinstance(obj, (OKRCheckIn, KRContribution)):
        return obj.key_result.objective.cycle
    return None


def resource_queryset(kind, project):
    model = RESOURCE_MODELS[kind]
    path = {
        OKRObjective: "cycle__project",
        KeyResult: "objective__cycle__project",
        OKRCheckIn: "key_result__objective__cycle__project",
        KRContribution: "key_result__objective__cycle__project",
    }.get(model, "project")
    queryset = model.objects.filter(**{path: project})
    if model is ProjectRisk:
        # Highest exposure first; closed risks at the end.
        from django.db.models import Case, F, IntegerField, Value, When

        return queryset.select_related("risk_owner").order_by(
            Case(When(status="CLOSED", then=Value(1)), default=Value(0), output_field=IntegerField()),
            -(F("probability") * F("impact")),
            "created_at",
            "pk",
        )
    return queryset.order_by("created_at", "pk")


def can_reference(actor, obj):
    from core.permissions import (
        GOVERNANCE_READ_CAPABILITIES,
        globally_scoped,
        has_action_capability,
        permitted_unit_ids,
    )

    if not any(
        has_action_capability(actor, capability, "read") for capability in GOVERNANCE_READ_CAPABILITIES
    ):
        return False
    return globally_scoped(actor, capability=CapabilityCode.PROJECTS_MANAGE) or str(
        obj.unit_id
    ) in permitted_unit_ids(actor, capability=CapabilityCode.PROJECTS_MANAGE)


@transaction.atomic
def save_resource(*, actor, project, kind, values, instance=None, justification="", preview_token=None):
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_detail(actor, project)
    from .services import require_open_project

    require_open_project(project)
    if kind in OKR_RESOURCES:
        require_okr_enabled(project)
    model = RESOURCE_MODELS[kind]
    if model == ProjectChange and not instance:
        # Any project member may ask for a change; a different person decides it.
        if not can_request_change(actor, project):
            raise PermissionDenied(gettext("Only project members can request changes."))
    elif model != OKRCheckIn:
        require_manager(actor, project)
    if instance:
        instance = model.objects.select_for_update().get(pk=instance.pk)
        if resource_project(instance).pk != project.pk:
            raise PermissionDenied(gettext("This record belongs to a different project."))
        if model == OKRCheckIn:
            raise ValidationError(gettext("Register a fix to preserve the history."))
        if model == ProjectChange:
            raise ValidationError(gettext("Requests are immutable; register another request."))
    obj = instance or model()
    old = {field: str(getattr(obj, field)) for field in RESOURCE_FIELDS[kind]} if instance else None
    old_cycle = resource_cycle(obj) if instance else None
    for field in RESOURCE_FIELDS[kind]:
        if field in values:
            value = values[field]
            model_field = model._meta.get_field(field)
            if model_field.is_relation and value is not None:
                # Serializer/form relations may predate the graph lock or a cycle transition.
                value = model_field.remote_field.model.objects.get(pk=value.pk)
            setattr(obj, field, value)
    if any(f.name == "project" for f in model._meta.fields):
        obj.project = project
    if resource_project(obj).pk != project.pk:
        raise PermissionDenied(gettext("Link to another project."))
    if instance and project_is_baselined(project):
        # After activation the scope and cost baseline change only through an approved change request.
        locked = {ProjectCharter: "scope", ProjectCost: "estimated"}.get(model)
        if locked and getattr(model.objects.get(pk=obj.pk), locked) != getattr(obj, locked):
            raise ValidationError(
                {locked: gettext("The project is active: request a change to alter its baseline.")}
            )
    if not instance and any(f.name == "created_by" for f in model._meta.fields):
        obj.created_by = actor
    cycle = resource_cycle(obj)
    if old_cycle and cycle and old_cycle.pk != cycle.pk:
        raise ValidationError(gettext("The cycle of a record is immutable; use objective transport."))
    if cycle and model != OKRCheckIn:
        if cycle.state == OKRCycle.State.CLOSED:
            raise ValidationError(gettext("The cycle is closed."))
        if cycle.state == OKRCycle.State.ACTIVE and not justification.strip():
            raise ValidationError(gettext("Adjustments in active cycle require justification."))
    if model == OKRCheckIn:
        result = obj.key_result
        if not (
            can_manage_project(actor, project) or actor.pk in {result.owner_id, result.objective.owner_id}
        ):
            raise PermissionDenied(gettext("Only guardians and managers can register check-ins."))
    for field in ("task", "delivery"):
        linked = getattr(obj, field, None)
        if linked and not can_view_task(actor, linked):
            raise PermissionDenied(gettext("Restricted assignment."))
    if isinstance(obj, OKRCheckIn) and obj.attachment_id:
        obj.attachment = TaskAttachment.objects.select_for_update().get(pk=obj.attachment_id)
        if not can_view_task(actor, obj.attachment.task):
            raise PermissionDenied(gettext("Limited evidence."))
    for field in ("indicator", "institutional_risk"):
        linked = getattr(obj, field, None)
        if linked and not can_reference(actor, linked):
            raise PermissionDenied(gettext("Organizational reference outside your access."))
    obj.full_clean()
    from .scheduling import persist_calculation, review_mutation

    calculation = (
        review_mutation(
            actor=actor,
            project=project,
            calendar=obj,
            preview_token=preview_token,
            request_values={"calendar": str(instance.pk) if instance else "new", **values},
        )
        if kind == "calendar"
        else None
    )
    obj.save()
    persist_calculation(actor, project, calculation)
    if isinstance(obj, ProjectChange) and not instance:
        from django.urls import reverse

        from .services import _notify

        for decider in change_deciders(obj):
            _notify(
                decider,
                key=f"work:change:{obj.pk}:requested:{decider.pk}",
                title=gettext_lazy("Change request to decide"),
                message=f"{project.code} · {obj.title}",
                link=reverse("management:project-workspace", args=[project.pk, "changes"]),
            )
    if isinstance(obj, OKRCycle):
        if (
            OKRCheckIn.objects.filter(key_result__objective__cycle=obj)
            .filter(Q(date__lt=obj.start_date) | Q(date__gt=obj.end_date))
            .exists()
        ):
            raise ValidationError(gettext("The period would leave measurements out of the cycle."))
        for result in KeyResult.objects.filter(objective__cycle=obj):
            result.full_clean()
    record(
        project,
        actor,
        "PROJECT_RECORD_SAVED",
        gettext("Project log updated."),
        {
            "resource": kind,
            "id": str(obj.pk),
            "before": old,
            "after": {field: str(getattr(obj, field)) for field in RESOURCE_FIELDS[kind]},
            "justification": justification,
        },
    )
    return obj


@transaction.atomic
def transition_cycle(*, actor, cycle, action, justification=""):
    lock_graph()
    cycle = OKRCycle.objects.select_for_update().get(pk=cycle.pk)
    require_manager(actor, cycle.project)
    require_okr_enabled(cycle.project)
    if action == "activate" and cycle.state == OKRCycle.State.DRAFT:
        objectives = list(cycle.objectives.all())
        if not objectives or any(not obj.key_results.exists() for obj in objectives):
            raise ValidationError(gettext("Each cycle requires goals with key results."))
        cycle.full_clean()
        for obj in objectives:
            obj.full_clean()
            for result in obj.key_results.all():
                result.full_clean()
        cycle.state = OKRCycle.State.ACTIVE
    elif action == "close" and cycle.state == OKRCycle.State.ACTIVE:
        if not justification.strip():
            raise ValidationError(gettext("Record the final cycle evaluation."))
        cycle.state = OKRCycle.State.CLOSED
        objective_rows = []
        for obj in cycle.objectives.all():
            result_rows = []
            progress_values = []
            for kr in obj.key_results.all():
                progress = kr.progress_for(actor)
                progress_values.append(progress)
                result_rows.append(
                    {
                        "id": str(kr.pk),
                        "title": kr.title,
                        "initial": str(kr.initial_value),
                        "target": str(kr.target_value),
                        "progress": float(progress) if progress is not None else None,
                        "ambition": kr.ambition,
                        "score": float(performance.score(progress)) if progress is not None else None,
                        "achieved": performance.achieved(progress, kr.ambition),
                    }
                )
            objective_rows.append(
                {
                    "id": str(obj.pk),
                    "title": obj.title,
                    "progress": float(
                        round(sum(value or 0 for value in progress_values) / len(progress_values), 2)
                    )
                    if progress_values
                    else None,
                    "coverage": round(
                        sum(value is not None for value in progress_values) * 100 / len(progress_values)
                    )
                    if progress_values
                    else 0,
                    "key_results": result_rows,
                }
            )
        cycle.final_assessment = {
            "assessment": justification,
            "date": timezone.now().isoformat(),
            "actor": actor.pk,
            "objectives": objective_rows,
        }
    else:
        raise ValidationError(gettext("Invalid cycle transition."))
    cycle.save()
    record(
        cycle.project,
        actor,
        "OKR_CYCLE_TRANSITION",
        gettext("Altered OKR cycle situation."),
        {"cycle": str(cycle.pk), "state": cycle.state, "justification": justification},
    )
    return cycle


@transaction.atomic
def carry_objective(*, actor, objective, target_cycle):
    lock_graph()
    objective = OKRObjective.objects.select_for_update().get(pk=objective.pk)
    target_cycle = OKRCycle.objects.select_for_update().get(pk=target_cycle.pk)
    require_manager(actor, objective.cycle.project)
    require_okr_enabled(objective.cycle.project)
    if (
        objective.cycle.project_id != target_cycle.project_id
        or target_cycle.state != OKRCycle.State.DRAFT
        or target_cycle.start_date <= objective.cycle.end_date
    ):
        raise ValidationError(gettext("Choose a later cycle in draft in the same project."))
    copied = OKRObjective(
        cycle=target_cycle, title=objective.title, owner=objective.owner, original=objective
    )
    copied.full_clean()
    copied.save()
    for source in objective.key_results.all():
        result = KeyResult(
            objective=copied,
            title=source.title,
            owner=source.owner,
            unit_of_measure=source.unit_of_measure,
            initial_value=source.initial_value,
            target_value=source.target_value,
            direction=source.direction,
            due_date=target_cycle.end_date,
            indicator=source.indicator,
            ambition=source.ambition,
        )
        result.full_clean()
        result.save()
    record(
        target_cycle.project,
        actor,
        "OKR_CARRIED",
        gettext("Objective copied for the next cycle, without measurements or contributions."),
        {"original": str(objective.pk), "copy": str(copied.pk)},
    )
    return copied


def can_request_change(user, project) -> bool:
    return can_manage_project(user, project) or project.memberships.filter(user=user).exists()


def project_is_baselined(project) -> bool:
    return project.status in {ProjectStatus.ACTIVE, ProjectStatus.PAUSED}


def can_decide_change(user, change) -> bool:
    """Someone other than the requester: a project manager, or a portfolio approver of its unit."""
    if not user.is_authenticated or user.pk == change.created_by_id:
        return False
    return can_manage_project(user, change.project) or has_action_capability(
        user, CapabilityCode.PROJECTS_MANAGE, "approve", unit_id=str(change.project.unit_id or "")
    )


def change_deciders(change):
    from django.contrib.auth import get_user_model

    from core.permissions import action_capability_candidates

    project = change.project
    people = {project.manager_id, project.created_by_id} - {None, change.created_by_id}
    approvers = (
        get_user_model()
        .objects.filter(
            is_active=True,
            role_assignments__role__active=True,
            role_assignments__role__capabilities__code__in=list(
                action_capability_candidates(CapabilityCode.PROJECTS_MANAGE, "approve")
            ),
        )
        .filter(Q(role_assignments__unit__isnull=True) | Q(role_assignments__unit_id=project.unit_id))
    )
    candidates = (
        get_user_model()
        .objects.filter(Q(pk__in=people) | Q(pk__in=approvers.values("pk")))
        .exclude(pk=change.created_by_id)
    )
    return [user for user in candidates.distinct() if can_decide_change(user, change)]


@transaction.atomic
def decide_change(*, actor, change, approve, justification, preview_token=None):
    from .services import approved_change, update_project

    lock_graph()
    change = ProjectChange.objects.select_for_update().get(pk=change.pk)
    if not can_decide_change(actor, change):
        raise PermissionDenied(
            gettext("Another project manager or a portfolio approver must decide this request.")
        )
    if change.state != "PENDING" or not justification.strip():
        raise ValidationError(gettext("The decision requires pending request and justification."))
    calculation = None
    if approve:
        # decide_change authorized the actor; the project's own manager checks don't apply again.
        with approved_change(change.project):
            from copy import copy

            from .scheduling import applying_schedule, persist_calculation, review_mutation

            dates = {
                key: getattr(change, key) for key in ("planned_start", "planned_end") if getattr(change, key)
            }
            if dates:
                candidate = copy(change.project)
                for key, value in dates.items():
                    setattr(candidate, key, value)
                candidate.full_clean()
                calculation = review_mutation(
                    actor=actor,
                    project=change.project,
                    project_override=candidate,
                    preview_token=preview_token,
                    request_values={
                        "change": str(change.pk),
                        "version": change.updated_at.isoformat(),
                        "justification": justification,
                        **dates,
                    },
                )
            if change.proposed_scope:
                charter = ProjectCharter.objects.select_for_update().filter(project=change.project).first()
                if charter is None:
                    raise ValidationError(gettext("List the opening term before changing its scope."))
                charter.scope = change.proposed_scope
                charter.save()
            if dates:
                with applying_schedule():
                    update_project(actor=actor, project=change.project, **dates)
            if change.cost_id:
                cost = ProjectCost.objects.select_for_update().get(pk=change.cost_id)
                cost.estimated = change.proposed_estimated
                cost.full_clean()
                cost.save()
    if approve:
        persist_calculation(actor, change.project, calculation)
    change.state = "APPROVED" if approve else "REJECTED"
    change.decision_note, change.decided_by, change.decided_at = justification, actor, timezone.now()
    change.save()
    record(
        change.project,
        actor,
        "CHANGE_DECIDED",
        gettext("Request for a decided change."),
        {"change": str(change.pk), "state": change.state, "justification": justification},
    )
    from django.urls import reverse

    from .services import _notify

    _notify(
        change.created_by,
        key=f"work:change:{change.pk}:decided",
        title=gettext_lazy("Request for a decided change."),
        message=f"{change.title}: {change.get_state_display()}",
        link=reverse("management:project-workspace", args=[change.project_id, "changes"]),
    )
    return change


def emit_okr_reminders(*, today=None):
    from django.urls import reverse

    from .services import _notify

    today = today or timezone.localdate()
    week = today - timedelta(days=today.weekday())
    sent = 0
    for result in KeyResult.objects.filter(
        objective__cycle__state="ACTIVE",
        objective__cycle__start_date__lte=today,
        objective__cycle__end_date__gte=today,
    ).select_related("owner", "objective__cycle__project"):
        if result.checkins.filter(date__gte=week).exists() or not can_view_project_detail(
            result.owner, result.objective.cycle.project
        ):
            continue
        notification = _notify(
            result.owner,
            key="work:okr:{value0}:{value1}".format(value0=f"{result.pk}", value1=f"{week.isoformat()}"),
            title=gettext_lazy("OKR weekly check-in"),
            message=format_lazy(gettext_lazy("Update measurement: {value0}"), value0=f"{result.title}"),
            link=reverse("management:project-workspace", args=[result.objective.cycle.project_id, "okrs"]),
        )
        sent += notification is not None
    return {"reminders": sent}


def baseline_visible(actor, baseline):
    ids = {row["id"] for row in baseline.snapshot["tasks"]}
    for dep in baseline.snapshot["dependencies"]:
        ids.update((dep["predecessor"], dep["successor"]))
    return can_view_tasks(actor, Task.objects.filter(pk__in=ids))


@transaction.atomic
def remove_resource(*, actor, project, kind, instance, justification, preview_token=None):
    lock_graph()
    require_manager(actor, project)
    from .services import require_open_project

    require_open_project(Project.objects.get(pk=project.pk))
    if kind in OKR_RESOURCES:
        require_okr_enabled(Project.objects.get(pk=project.pk))
    if kind not in {"calendar", "contributions"}:
        raise ValidationError(gettext("This record must be preserved in history."))
    instance = RESOURCE_MODELS[kind].objects.select_for_update().get(pk=instance.pk)
    if resource_project(instance).pk != project.pk:
        raise PermissionDenied(gettext("This record belongs to a different project."))
    if not justification.strip():
        raise ValidationError(gettext("Please state the justification for the removal."))
    cycle = resource_cycle(instance)
    if cycle and cycle.state == OKRCycle.State.CLOSED:
        raise ValidationError(gettext("The cycle is closed."))
    if isinstance(instance, KRContribution) and not can_view_task(actor, instance.task):
        raise PermissionDenied(gettext("Restricted assignment."))
    before = {field: str(getattr(instance, field)) for field in RESOURCE_FIELDS[kind]}
    from .scheduling import persist_calculation, review_mutation

    calculation = (
        review_mutation(
            actor=actor,
            project=project,
            calendar=instance,
            remove=True,
            preview_token=preview_token,
            request_values={"remove_calendar": str(instance.pk), "reason": justification},
        )
        if kind == "calendar"
        else None
    )
    instance.delete()
    persist_calculation(actor, project, calculation)
    record(
        project,
        actor,
        "PROJECT_RECORD_REMOVED",
        gettext("Log removed from project."),
        {"resource": kind, "before": before, "justification": justification},
    )
