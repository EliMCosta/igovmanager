"""Shared scheduling inputs and reviewed mutations for project entry points."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from uuid import UUID

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from django.utils.translation import gettext, gettext_lazy

from work.models import SchedulingMode, TaskStructure

from .models import Project, Task, TaskDependency

_applying = ContextVar("applying_project_schedule", default=False)
FIELDS = {"scheduling_mode", "working_duration", "earliest_start", "deadline"}


@contextmanager
def applying_schedule():
    token = _applying.set(True)
    try:
        yield
    finally:
        _applying.reset(token)


class SchedulePreviewRequired(ValidationError):
    def __init__(self, preview):
        self.preview = {"code": "schedule_preview_required", **preview}
        super().__init__(gettext("Review the schedule changes before applying."))


def normalize_task(task, values, *, creating=False, previous_dates=None):
    from .project_services import WorkCalendar

    if not task.project_id and task.scheduling_mode == SchedulingMode.AUTO:
        raise ValidationError(gettext("Automatic scheduling requires a project calendar."))
    if not task.project_id or task.structure_type == TaskStructure.PACKAGE:
        task.scheduling_mode = "MANUAL"
        return
    calendar = WorkCalendar(task.project)
    if task.start_date and task.start_date < task.project.planned_start:
        raise ValidationError(gettext("Scheduled start cannot precede the project start."))
    start_only = (
        not creating
        and task.scheduling_mode == SchedulingMode.AUTO
        and "start_date" in values
        and "due_date" not in values
        and (
            task.working_duration is not None
            or task.structure_type == TaskStructure.MILESTONE
            or (previous_dates is not None and previous_dates.get("start_date") is not None)
        )
    )
    if (
        start_only
        and task.structure_type != TaskStructure.MILESTONE
        and task.working_duration is None
        and previous_dates is not None
        and previous_dates.get("start_date")
        and previous_dates.get("due_date")
    ):
        task.working_duration = max(
            1, calendar.duration(previous_dates["start_date"], previous_dates["due_date"])
        )
    if task.start_date and task.due_date and task.start_date > task.due_date and not start_only:
        raise ValidationError(gettext("Report ordered dates on business days."))
    if start_only and task.structure_type == TaskStructure.MILESTONE:
        task.due_date = task.start_date
    if (
        task.structure_type == TaskStructure.MILESTONE
        and task.start_date
        and task.due_date
        and task.start_date != task.due_date
    ):
        raise ValidationError(gettext("Milestones need the same start and end date."))
    if task.structure_type == TaskStructure.MILESTONE:
        task.working_duration = 0
    elif (
        task.start_date
        and task.due_date
        and not start_only
        and (
            task.working_duration is None
            or ({"start_date", "due_date"} & values.keys() and "working_duration" not in values)
        )
    ):
        task.working_duration = calendar.duration(task.start_date, task.due_date) or (
            1 if task.scheduling_mode == SchedulingMode.AUTO else None
        )
    task.working_duration = task._meta.get_field("working_duration").clean(task.working_duration, task)
    if start_only and task.start_date and task.working_duration is not None:
        task.due_date = calendar.add(task.start_date, max(0, task.working_duration - 1))
    if (
        task.scheduling_mode == SchedulingMode.AUTO
        and "start_date" in values
        and "earliest_start" not in values
    ):
        task.earliest_start = task.start_date
    if task.scheduling_mode == SchedulingMode.AUTO and task.working_duration is None:
        raise ValidationError(
            gettext("Automatic scheduling requires a duration or complete scheduled dates.")
        )
    if (
        task.structure_type != TaskStructure.MILESTONE
        and task.working_duration is not None
        and task.working_duration < 1
    ):
        raise ValidationError(gettext("An activity requires at least one working day."))


def review_mutation(
    *,
    actor,
    project,
    candidate=None,
    dependency=None,
    remove=False,
    calendar=None,
    preview_token=None,
    request_values=None,
    force=False,
    project_override=None,
):
    """Return a read-only calculation, or request confirmation. Called under graph lock."""
    from .permissions import can_view_tasks
    from .project_services import (
        ProjectConflict,
        calculate_schedule,
        connected_project_ids,
        fingerprint,
        require_manager,
        schedule_snapshot,
        schedule_tasks,
    )
    from .services import change_approved_for

    if _applying.get():
        return None
    project_ids = connected_project_ids(
        {project.pk, dependency.predecessor.project_id} if dependency else {project.pk}
    )
    projects = list(Project.objects.filter(pk__in=project_ids).order_by("pk"))
    for item in projects:
        closed = item.status in {"COMPLETED", "CANCELLED"}
        if closed and item.pk != project.pk:
            # Closed projects only hold terminal tasks, which calculate_schedule keeps fixed.
            continue
        if not change_approved_for(item):
            require_manager(actor, item)
        if closed and not remove:
            raise ValidationError(gettext("A connected project is closed."))
    tasks = schedule_tasks(projects)
    if not can_view_tasks(actor, tasks.values()):
        raise PermissionDenied(gettext("The schedule contains restricted tasks."))
    # Both endpoints are rebound to the loaded tasks below, so nothing is joined here.
    deps = list(TaskDependency.objects.filter(successor__project__in=projects))
    version = fingerprint(schedule_snapshot(projects, tasks=tasks.values(), dependencies=deps))
    before = {key: (t.start_date, t.due_date) for key, t in tasks.items()}
    if project_override is not None:
        projects = [project_override if p.pk == project_override.pk else p for p in projects]
    if candidate:
        tasks[str(candidate.pk)] = candidate
    if dependency:
        deps = [d for d in deps if d.pk != dependency.pk]
        if not remove:
            deps.append(dependency)
    for dep in deps:
        dep.predecessor = tasks[str(dep.predecessor_id)]
        dep.successor = tasks[str(dep.successor_id)]
    if calendar:
        owner = next(p for p in projects if p.pk == calendar.project_id)
        rows = [c for c in owner.calendar_exceptions.all() if c.pk != calendar.pk]
        if not remove:
            rows.append(calendar)
        owner._prefetched_objects_cache = {"calendar_exceptions": rows}
    project_map = {p.pk: p for p in projects}
    for task in tasks.values():
        task.project = project_map[task.project_id]
    changes, conflicts, warnings = calculate_schedule(
        projects=projects, tasks=tasks, dependencies=deps, changes={}
    )
    if conflicts:
        raise ValidationError(conflicts)
    if candidate and candidate.scheduling_mode == SchedulingMode.AUTO:
        warnings.append(
            gettext(
                "Automatic scheduling uses %(duration)s working days and starts no earlier than %(start)s."
            )
            % {
                "duration": candidate.working_duration,
                "start": candidate.earliest_start or candidate.project.planned_start,
            }
        )
    # The initiating candidate can have edited dates even when it does not need propagation.
    effective = {c["id"]: c for c in changes}
    if candidate:
        key = str(candidate.pk)
        if key not in effective and before.get(key) != (candidate.start_date, candidate.due_date):
            effective[key] = {
                "id": key,
                "title": candidate.title,
                "start": candidate.start_date.isoformat() if candidate.start_date else None,
                "end": candidate.due_date.isoformat() if candidate.due_date else None,
            }
    changes = []
    for key, change in effective.items():
        old = before.get(key, (None, None))
        changes.append(
            {
                **change,
                "before_start": old[0].isoformat() if old[0] else None,
                "before_end": old[1].isoformat() if old[1] else None,
                "project": str(tasks[key].project_id),
                "project_code": tasks[key].project.code,
                "reason": gettext("Calendar, duration, earliest start and dependency calculation."),
            }
        )

    def serialized(value):
        if isinstance(value, dict):
            return {k: serialized(v) for k, v in value.items()}

        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, (list, tuple, QuerySet)):
            return [serialized(v) for v in value]
        return (
            str(value.pk) if hasattr(value, "pk") else value.isoformat() if isinstance(value, date) else value
        )

    request_key = fingerprint(serialized(request_values or {}))
    # Only state-derived values: warnings depend on today's date and translated text on the language.
    digest = fingerprint([{k: v for k, v in change.items() if k != "reason"} for change in changes])
    payload = {
        "actor": actor.pk,
        "project": str(project.pk),
        "version": version,
        "request": request_key,
        "review": digest,
    }
    preview = {
        "changes": changes,
        "projects": [str(p.pk) for p in projects],
        "warnings": warnings,
        "conflicts": [],
        "token": signing.dumps(payload, salt="work.schedule.mutation", compress=True),
    }
    parents = {str(t.parent_id) for t in tasks.values() if t.parent_id}
    if preview_token:
        try:
            accepted = signing.loads(preview_token, salt="work.schedule.mutation", max_age=3600)
        except signing.BadSignature as exc:
            raise ProjectConflict(gettext("The preview expired or is invalid; review again.")) from exc
        if accepted.get("actor") != actor.pk:
            raise PermissionDenied(gettext("This preview belongs to another user."))
        if accepted != payload:
            raise ProjectConflict(gettext("The schedule or submitted edit changed; review again."))
    elif force or any(
        (not candidate or c["id"] != str(candidate.pk))
        and tasks[c["id"]].structure_type != TaskStructure.PACKAGE
        and c["id"] not in parents
        for c in changes
    ):
        raise SchedulePreviewRequired(preview)
    return preview


def persist_calculation(actor, project, calculation):
    from .adapters import set_planned_dates
    from .project_services import defer_rollup, deferred_rollup, record

    if calculation is None:
        return
    affected = {project.pk, *calculation.get("projects", [])}
    with deferred_rollup():
        for change in calculation["changes"]:
            task = Task.objects.get(pk=change["id"])
            set_planned_dates(
                task,
                date.fromisoformat(change["start"]) if change["start"] else None,
                date.fromisoformat(change["end"]) if change["end"] else None,
            )
            task.updated_by = actor
            task.full_clean()
            task.save()
            affected.add(task.project_id)
        affected_projects = list(Project.objects.filter(pk__in=affected))
        for item in affected_projects:
            defer_rollup(item)
    for item in affected_projects:
        item.schedule_needs_recalculation = False
        item.save(update_fields=["schedule_needs_recalculation"])
        record(
            item,
            actor,
            "SCHEDULE_APPLIED",
            gettext_lazy("Schedule recalculated."),
            {"changes": [c for c in calculation["changes"] if c["project"] == str(item.pk)]},
        )


def mark_schedule_dirty(task) -> bool:
    if not task.project_id:
        return False
    if (
        task.project.is_agile
        and task.scheduling_mode == SchedulingMode.MANUAL
        and not task.start_date
        and not task.due_date
        and not task.incoming_dependencies.exists()
        and not task.outgoing_dependencies.exists()
    ):
        return False
    from .project_services import connected_project_ids

    Project.objects.filter(pk__in=connected_project_ids({task.project_id})).update(
        schedule_needs_recalculation=True
    )
    return True


def schedule_float(project, rows, dependencies, external=()) -> dict[str, int]:
    """Total float in working days of open, dated leaf tasks (negative when behind).

    A backward pass inverting dependency_bound on the project calendar. Late finishes start
    at the approved target when the forecast exceeds it (else the latest planned end), are
    capped by task deadlines and by the external dependencies to dated successors in other
    projects, which keep their current dates. Tasks caught in a dependency cycle, which the engine rejects, get no value."""
    from .project_services import WorkCalendar

    calendar = WorkCalendar(project)
    tasks = {
        row["id"]: (date.fromisoformat(row["start"]), date.fromisoformat(row["end"]))
        for row in rows
        if row["start"] and row["end"] and not row["group"] and row["status"] != "CANCELLED"
    }
    if not tasks:
        return {}
    deadlines = {row["id"]: row.get("deadline") for row in rows if row["id"] in tasks}
    successors = {}
    for dep in dependencies:
        if not dep["external"] and dep["predecessor"] in tasks and dep["successor"] in tasks:
            successors.setdefault(dep["predecessor"], []).append(dep)
    outgoing = {}
    for dep in external:
        outgoing.setdefault(str(dep.predecessor_id), []).append(dep)

    def last_working(day):
        return calendar.add(day + timedelta(days=1), -1)

    # The last working day on or before the finish: a task may end on a holiday.
    finish = last_working(min(max(end for _, end in tasks.values()), project.planned_end))
    late_start, late_finish = {}, {}
    spans: dict[str, int] = {}

    def span(task_id):
        cached = spans.get(task_id)
        if cached is not None:
            return cached
        start, end = tasks[task_id]
        value = max(calendar.duration(start, end), 1) - 1
        spans[task_id] = value
        return value

    def latest_origin(task_id, dependency_type, lag, successor_start, successor_end):
        event = successor_start if dependency_type[1] == "S" else successor_end
        shift = lag + (dependency_type == "FS")
        origin = calendar.add(last_working(event), -shift)
        return calendar.add(origin, span(task_id)) if dependency_type[0] == "S" else origin

    # Successors before predecessors (Kahn on the reversed graph).
    pending = {task_id: len(successors.get(task_id, [])) for task_id in tasks}
    predecessors = {}
    for items in successors.values():
        for dep in items:
            predecessors.setdefault(dep["successor"], []).append(dep["predecessor"])
    ready = [task_id for task_id, count in pending.items() if not count]
    while ready:
        task_id = ready.pop()
        latest = finish
        if deadlines[task_id]:
            latest = min(latest, last_working(date.fromisoformat(str(deadlines[task_id]))))
        for dep in successors.get(task_id, []):
            successor = dep["successor"]
            latest = min(
                latest,
                latest_origin(
                    task_id, dep["dependency_type"], dep["lag"], late_start[successor], late_finish[successor]
                ),
            )
        for dep in outgoing.get(task_id, []):
            latest = min(
                latest,
                latest_origin(
                    task_id, dep.dependency_type, dep.lag, dep.successor.start_date, dep.successor.due_date
                ),
            )
        late_finish[task_id] = latest
        late_start[task_id] = calendar.add(latest, -span(task_id))
        for predecessor in predecessors.get(task_id, []):
            pending[predecessor] -= 1
            if not pending[predecessor]:
                ready.append(predecessor)

    def working_days(early, late):
        early = calendar.next_working(early)
        if late >= early:
            return calendar.duration(early, late) - 1
        return -(calendar.duration(late, early) - 1)

    return {
        row["id"]: working_days(tasks[row["id"]][0], late_start[row["id"]])
        for row in rows
        if row["id"] in late_start and row["status"] != "DONE"
    }


def annotate_float(project, rows, dependencies):
    """Set total_float and critical (no float left) on workspace rows."""
    external = (
        TaskDependency.objects.filter(
            predecessor__project=project,
            successor__start_date__isnull=False,
            successor__due_date__isnull=False,
        )
        .exclude(successor__project=project)
        .exclude(successor__status="CANCELLED")
        .select_related("successor")
    )
    floats = schedule_float(project, rows, dependencies, external)
    for row in rows:
        row["total_float"] = floats.get(row["id"])
        row["critical"] = row["total_float"] is not None and row["total_float"] <= 0
