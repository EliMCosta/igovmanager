"""Shared project rules used by forms, API and operational transitions."""

import json
from collections import defaultdict, deque
from datetime import date, timedelta
from hashlib import sha256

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

from .models import (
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
    ScheduleBaseline,
    Task,
    TaskAttachment,
    TaskDependency,
    TaskStatus,
    TaskStructure,
)
from .permissions import can_manage_project, can_manage_task, can_view_project_detail, can_view_task
from .project_configuration import OKR_RESOURCES, require_okr_enabled


class ProjectConflict(ValidationError):
    """The client must reload or simulate again (HTTP 409)."""


def lock_graph():
    # One transaction lock also protects cycle checks across projects.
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
                raise ValidationError(gettext("Cannot insert items into closed grouper."))
            if connected(current):
                raise ValidationError(gettext("Remove dependencies before turning a task into a grouper."))
            current = current.parent
    if task.structure_type == TaskStructure.MILESTONE:
        if not task.start_date or task.start_date != task.due_date:
            raise ValidationError(gettext("A milestone requires beginning and ending on the same date."))
    if not task._state.adding:
        if task.structure_type == TaskStructure.PACKAGE and connected(task):
            raise ValidationError(gettext("Groupers can't own dependencies."))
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


def rollup(project):
    if project is None:
        return
    for task in calculate_rollup(list(project.tasks.order_by("position", "pk"))):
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
        raise ValidationError(gettext("Dependencies cannot involve groupers."))
    if successor.source_managed:
        raise ValidationError(gettext("External tasks may only be predecessors."))
    if not all((predecessor.start_date, predecessor.due_date, successor.start_date, successor.due_date)):
        raise ValidationError(gettext("Both tasks need full dates."))
    graph = defaultdict(list)
    edges = (
        TaskDependency.objects.exclude(pk=dependency.pk).values_list("predecessor_id", "successor_id")
        if dependencies is None
        else [(dep.predecessor_id, dep.successor_id) for dep in dependencies if dep.pk != dependency.pk]
    )
    for left, right in edges:
        graph[left].append(right)
    pending, visited = [successor.pk], set()
    while pending:
        node = pending.pop()
        if node == predecessor.pk:
            raise ValidationError(gettext("Dependency would create a cycle."))
        if node not in visited:
            visited.add(node)
            pending.extend(graph[node])


class WorkCalendar:
    def __init__(self, project):
        self.exceptions = {
            exception.date: exception.working for exception in project.calendar_exceptions.all()
        }

    def working(self, day):
        return self.exceptions.get(day, day.weekday() < 5)

    def add(self, day, count):
        direction = 1 if count >= 0 else -1
        while count:
            day += timedelta(days=direction)
            if self.working(day):
                count -= direction
        return day

    def duration(self, start, end):
        return sum(self.working(start + timedelta(days=i)) for i in range((end - start).days + 1))


def execution_start(task):
    """Resolve the current cycle from immutable history, or the in-memory draft."""
    if hasattr(task, "_gantt_execution_start"):
        return task._gantt_execution_start
    started, unstarted = None, False
    for event in sorted(task.activities.all(), key=lambda event: (event.created_at, str(event.pk))):
        target = event.metadata.get("to") if event.event_type in {"STATUS_CHANGED", "SOURCE_CLOSED"} else None
        previous = event.metadata.get("from")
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
    if task.status in {TaskStatus.TODO, TaskStatus.CANCELLED}:
        return True
    if task.status == TaskStatus.BLOCKED:
        if hasattr(task, "_gantt_execution_unstarted"):
            return task._gantt_execution_unstarted
        event = task.activities.filter(event_type="STATUS_CHANGED").order_by("-created_at", "-pk").first()
        return bool(event and event.metadata.get("from") == "TODO" and event.metadata.get("to") == "BLOCKED")
    return False


def dependency_bound(dependency, start, end, calendar):
    origin = end if dependency.dependency_type[0] == "F" else start
    if origin is None:
        return None
    result = calendar.add(origin, dependency.lag + (dependency.dependency_type == "FS"))
    while not calendar.working(result):
        result += timedelta(days=1)
    return result


def dependency_ready(dependency, today=None):
    predecessor = dependency.predecessor
    if dependency.dependency_type[0] == "F":
        if predecessor.status != TaskStatus.DONE or predecessor.closed_at is None:
            return False
        actual = timezone.localtime(predecessor.closed_at).date()
    else:
        actual = execution_start(predecessor)
        if actual is None:
            return False
    bound = dependency_bound(dependency, actual, actual, WorkCalendar(dependency.successor.project))
    return (today or timezone.localdate()) >= bound


def dependency_conflicts(task, action="done", dependencies=None):
    incoming = (
        task.incoming_dependencies.select_related("predecessor", "successor__project")
        if dependencies is None
        else dependencies
    )
    return any(
        dep.successor_id == task.pk
        and (action == "done" or dep.dependency_type[1] == "S")
        and not dependency_ready(dep)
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
        raise ValidationError(
            gettext(
                "The relationship would invalidate an already executed event from the successor; check the execution history."
            )
        )


def guard_execution_reset(task, dependencies=None):
    outgoing = (
        task.outgoing_dependencies.select_related("successor") if dependencies is None else dependencies
    )
    for dep in outgoing:
        if dep.predecessor_id != task.pk:
            continue
        successor = dep.successor
        executed = (
            successor.status == TaskStatus.DONE
            if dep.dependency_type[1] == "F"
            else not execution_not_started(successor)
        )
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
        raise ValidationError(gettext("The situation of the grouper is calculated by the daughter tasks."))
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
):
    lock_graph()
    if instance is not None:
        instance = TaskDependency.objects.select_for_update().get(pk=instance.pk)
        require_manager(actor, instance.predecessor.project)
        require_manager(actor, instance.successor.project)
        if not can_view_task(actor, instance.predecessor) or not can_view_task(actor, instance.successor):
            raise PermissionDenied(gettext("Restricted dependence."))
        if not justification.strip():
            raise ValidationError(gettext("Please inform the justification for the change in dependence."))
    predecessor = Task.objects.select_for_update().get(pk=predecessor.pk)
    successor = Task.objects.select_for_update().get(pk=successor.pk)
    for task in (predecessor, successor):
        if not task.project_id:
            raise ValidationError(gettext("Dependencies require project tasks."))
        require_manager(actor, task.project)
        if not can_view_task(actor, task):
            raise PermissionDenied(gettext("Restricted assignment."))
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
    if remove:
        dependency.delete()
    else:
        dependency.full_clean()
        validate_executed_dependency(dependency)
        dependency.save()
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


def schedule_snapshot(projects):
    tasks = Task.objects.filter(project__in=projects).prefetch_related("activities").order_by("pk")
    return {
        "projects": [
            {
                "id": str(p.pk),
                "start": p.planned_start.isoformat(),
                "end": p.planned_end.isoformat(),
                "version": p.updated_at.isoformat(),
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
                "status": t.status,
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
            for d in TaskDependency.objects.filter(
                Q(predecessor__project__in=projects) | Q(successor__project__in=projects)
            ).order_by("pk")
        ],
        "calendar": [
            {"project": str(c.project_id), "date": c.date.isoformat(), "working": c.working}
            for c in CalendarException.objects.filter(project__in=projects).order_by("project_id", "date")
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


def connected_projects(project):
    ids = {project.pk}
    edges = list(TaskDependency.objects.values_list("predecessor__project_id", "successor__project_id"))
    while True:
        expanded = ids | {b for a, b in edges if a in ids} | {a for a, b in edges if b in ids}
        if ids == expanded:
            return list(Project.objects.filter(pk__in=ids).order_by("pk"))
        ids = expanded


def calculate_schedule(*, projects, tasks, dependencies, changes, project_dates=None):
    """Calculate dates from model instances, including an unsaved Gantt draft."""
    dates = {key: (task.start_date, task.due_date) for key, task in tasks.items()}
    calendars = {p.pk: WorkCalendar(p) for p in projects}
    conflicts = []
    grouped_ids = {str(t.parent_id) for t in tasks.values() if t.parent_id}
    fixed = {
        key
        for key, task in tasks.items()
        if task.status != TaskStatus.TODO
        or task.source_managed
        or key in grouped_ids
        or task.structure_type == TaskStructure.PACKAGE
    }
    for key, change in changes.items():
        if key not in tasks:
            raise ValidationError(gettext("Job off schedule."))
        if key in fixed:
            raise ValidationError(
                gettext("Groupers and tasks initiated, closed or external cannot be rescheduled.")
            )
        start, end = change["start"], change["end"]
        calendar = calendars[tasks[key].project_id]
        if start > end or not calendar.working(start) or not calendar.working(end):
            raise ValidationError(gettext("Report ordered dates on business days."))
        if tasks[key].structure_type == TaskStructure.MILESTONE and start != end:
            raise ValidationError(gettext("A milestone has a zero-duration."))
        dates[key] = (start, end)
    outgoing, indegree = defaultdict(list), dict.fromkeys(tasks, 0)
    for dep in dependencies:
        left, right = str(dep.predecessor_id), str(dep.successor_id)
        outgoing[left].append((right, dep))
        indegree[right] += 1
    queue = deque(sorted(key for key in tasks if not indegree[key]))
    processed = 0
    while queue:
        key = queue.popleft()
        processed += 1
        for right, dep in outgoing[key]:
            start, end = dates[right]
            finish = dates[key][1]
            if not all((start, end, finish)):
                conflicts.append(gettext("Dependency with no full dates."))
            else:
                calendar = calendars[tasks[right].project_id]
                if (
                    dep.dependency_type[0] == "F"
                    and tasks[key].status == TaskStatus.DONE
                    and not tasks[key].closed_at
                ):
                    conflicts.append(
                        gettext("{value0}: insufficient history to determine effective termination.").format(
                            value0=f"{tasks[key].title}"
                        )
                    )
                if tasks[key].status == TaskStatus.DONE and tasks[key].closed_at:
                    finish = timezone.localtime(tasks[key].closed_at).date()
                origin_start = dates[key][0]
                actual_start = execution_start(tasks[key])
                if (
                    dep.dependency_type[0] == "S"
                    and actual_start is None
                    and not execution_not_started(tasks[key])
                ):
                    conflicts.append(
                        gettext("{value0}: insufficient history to determine the effective start.").format(
                            value0=f"{tasks[key].title}"
                        )
                    )
                if actual_start:
                    origin_start = actual_start
                earliest = dependency_bound(dep, origin_start, finish, calendar)
                if earliest is None:
                    conflicts.append(gettext("Insufficient history or dates to calculate dependency."))
                    earliest = start
                if dep.dependency_type[1] == "F":
                    earliest = calendar.add(earliest, -max(0, calendar.duration(start, end) - 1))
                if start < earliest:
                    if right in fixed:
                        conflicts.append(
                            gettext("{value0}: fixed task conflicted with precedence.").format(
                                value0=f"{tasks[right].title}"
                            )
                        )
                    else:
                        duration = calendar.duration(start, end)
                        dates[right] = (
                            earliest,
                            earliest
                            if tasks[right].structure_type == TaskStructure.MILESTONE
                            else calendar.add(earliest, max(0, duration - 1)),
                        )
            indegree[right] -= 1
            if not indegree[right]:
                queue.append(right)
    if processed != len(tasks):
        raise ValidationError(gettext("The schedule contains a cycle."))
    project_dates = project_dates or {}
    if set(project_dates) - {str(p.pk) for p in projects}:
        raise ValidationError(gettext("Project off schedule."))
    for item in projects:
        limits = project_dates.get(str(item.pk), {"start": item.planned_start, "end": item.planned_end})
        if limits["start"] > limits["end"]:
            raise ValidationError(gettext("Invalid project period."))
        for key, task in tasks.items():
            if task.project_id == item.pk and key not in grouped_ids:
                if any(day and not limits["start"] <= day <= limits["end"] for day in dates[key]):
                    conflicts.append(
                        gettext("{value0}: explicitly include a period that carries out all tasks.").format(
                            value0=f"{item.code}"
                        )
                    )
        if item.okr_cycles.filter(Q(start_date__lt=limits["start"]) | Q(end_date__gt=limits["end"])).exists():
            conflicts.append(
                gettext("{value0}: the period would leave OKR cycles out of the project.").format(
                    value0=f"{item.code}"
                )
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
    return proposed, list(dict.fromkeys(conflicts))


def simulate_schedule(*, actor, project, changes, project_dates=None):
    projects = connected_projects(project)
    for item in projects:
        require_manager(actor, item)
    tasks = {
        str(t.pk): t
        for t in Task.objects.filter(project__in=projects)
        .select_related("project")
        .prefetch_related("activities")
    }
    if any(not can_view_task(actor, task) for task in tasks.values()):
        raise PermissionDenied(
            gettext("The schedule contains restricted tasks; look for a manager with access to the set.")
        )
    snapshot = schedule_snapshot(projects)
    proposed, conflicts = calculate_schedule(
        projects=projects,
        tasks=tasks,
        dependencies=TaskDependency.objects.filter(predecessor_id__in=tasks, successor_id__in=tasks),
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
    list(Task.objects.select_for_update().filter(project__in=projects).order_by("pk"))
    if fingerprint(schedule_snapshot(projects)) != payload["fingerprint"]:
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
    for change in result["changes"]:
        task = Task.objects.get(pk=change["id"])
        task.start_date, task.due_date = (
            date.fromisoformat(change["start"]),
            date.fromisoformat(change["end"]),
        )
        task.updated_by = actor
        task.full_clean()
        task.save()
    for item in projects:
        rollup(item)
        record(
            item,
            actor,
            "SCHEDULE_APPLIED",
            gettext("Time frame rescheduled after simulation."),
            {
                "changes": [
                    c for c in result["changes"] if Task.objects.filter(pk=c["id"], project=item).exists()
                ],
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
    if any(not can_view_task(actor, t) for t in project.tasks.all()):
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
def move_card(*, actor, task, version, action="", justification="", before=None):
    from .services import transition_task

    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    require_detail(actor, task.project)
    if not can_view_task(actor, task):
        raise PermissionDenied(gettext("Restricted assignment."))
    try:
        expected_version = parse_datetime(version)
    except (ValueError, TypeError):
        expected_version = None
    if task.updated_at != expected_version:
        raise ProjectConflict(gettext("The card changed; update the frame."))
    if is_group(task):
        raise ValidationError(gettext("Groupers aren't cards."))
    if action:
        task = transition_task(actor=actor, task=task, action=action, justification=justification)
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
    "calendario": CalendarException,
    "ciclos": OKRCycle,
    "objetivos": OKRObjective,
    "resultados-chave": KeyResult,
    "check-ins": OKRCheckIn,
    "contribuicoes": KRContribution,
    "abertura": ProjectCharter,
    "partes-interessadas": ProjectStakeholder,
    "custos": ProjectCost,
    "riscos": ProjectRisk,
    "mudancas": ProjectChange,
}
RESOURCE_FIELDS = {
    "calendario": ["date", "working", "label"],
    "ciclos": ["title", "start_date", "end_date"],
    "objetivos": ["cycle", "title", "owner"],
    "resultados-chave": [
        "objective",
        "title",
        "owner",
        "unit_of_measure",
        "initial_value",
        "target_value",
        "direction",
        "due_date",
        "indicator",
    ],
    "check-ins": ["key_result", "date", "value", "comment", "evidence_reference", "attachment", "corrects"],
    "contribuicoes": ["key_result", "task"],
    "abertura": ["justification", "scope", "sponsor", "success_criteria", "acceptance", "lessons_learned"],
    "partes-interessadas": ["name", "role", "expectations"],
    "custos": ["delivery", "description", "estimated", "actual"],
    "riscos": ["title", "assessment", "response", "institutional_risk"],
    "mudancas": [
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
    return model.objects.filter(**{path: project}).order_by("created_at", "pk")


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
def save_resource(*, actor, project, kind, values, instance=None, justification=""):
    lock_graph()
    project = Project.objects.select_for_update().get(pk=project.pk)
    require_detail(actor, project)
    if kind in OKR_RESOURCES:
        require_okr_enabled(project)
    model = RESOURCE_MODELS[kind]
    if model != OKRCheckIn:
        require_manager(actor, project)
    if instance:
        instance = model.objects.select_for_update().get(pk=instance.pk)
        if resource_project(instance).pk != project.pk:
            raise PermissionDenied(gettext("Registration of another project."))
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
    obj.save()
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
        cycle.final_assessment = {
            "assessment": justification,
            "date": timezone.now().isoformat(),
            "actor": actor.pk,
            "objectives": [
                {
                    "id": str(obj.pk),
                    "title": obj.title,
                    "progress": float(obj.progress) if obj.progress is not None else None,
                    "coverage": obj.measurement_coverage,
                    "key_results": [
                        {
                            "id": str(kr.pk),
                            "title": kr.title,
                            "initial": str(kr.initial_value),
                            "target": str(kr.target_value),
                            "progress": float(kr.progress) if kr.progress is not None else None,
                        }
                        for kr in obj.key_results.all()
                    ],
                }
                for obj in cycle.objectives.all()
            ],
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


@transaction.atomic
def decide_change(*, actor, change, approve, justification):
    from .services import update_project

    lock_graph()
    change = ProjectChange.objects.select_for_update().get(pk=change.pk)
    require_manager(actor, change.project)
    if change.state != "PENDING" or not justification.strip():
        raise ValidationError(gettext("The decision requires pending request and justification."))
    if approve:
        if change.proposed_scope:
            charter = ProjectCharter.objects.select_for_update().filter(project=change.project).first()
            if charter is None:
                raise ValidationError(gettext("List the opening term before changing its scope."))
            charter.scope = change.proposed_scope
            charter.save()
        dates = {
            key: getattr(change, key) for key in ("planned_start", "planned_end") if getattr(change, key)
        }
        if dates:
            update_project(actor=actor, project=change.project, **dates)
        if change.cost_id:
            cost = ProjectCost.objects.select_for_update().get(pk=change.cost_id)
            cost.estimated = change.proposed_estimated
            cost.full_clean()
            cost.save()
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
    return all(can_view_task(actor, task) for task in Task.objects.filter(pk__in=ids))


@transaction.atomic
def remove_resource(*, actor, project, kind, instance, justification):
    lock_graph()
    require_manager(actor, project)
    if kind in OKR_RESOURCES:
        require_okr_enabled(Project.objects.get(pk=project.pk))
    if kind not in {"calendario", "contribuicoes"}:
        raise ValidationError(gettext("This record must be preserved in history."))
    instance = RESOURCE_MODELS[kind].objects.select_for_update().get(pk=instance.pk)
    if resource_project(instance).pk != project.pk:
        raise PermissionDenied(gettext("Registration of another project."))
    if not justification.strip():
        raise ValidationError(gettext("Please state the justification for the removal."))
    cycle = resource_cycle(instance)
    if cycle and cycle.state == OKRCycle.State.CLOSED:
        raise ValidationError(gettext("The cycle is closed."))
    if isinstance(instance, KRContribution) and not can_view_task(actor, instance.task):
        raise PermissionDenied(gettext("Restricted assignment."))
    before = {field: str(getattr(instance, field)) for field in RESOURCE_FIELDS[kind]}
    instance.delete()
    record(
        project,
        actor,
        "PROJECT_RECORD_REMOVED",
        gettext("Log removed from project."),
        {"resource": kind, "before": before, "justification": justification},
    )
