"""Planned workload against capacity, per person and week, across every project."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import TERMINAL_TASK_STATUSES, CalendarException, Task
from .permissions import task_queryset_for_user
from .project_services import WorkCalendar

HOURS_PER_DAY = 8  # one full-time working day; matches the MS Project exchange


def resource_load(project, actor, *, weeks=8, today=None):
    """Weekly planned hours of the project's team against their capacity.

    Open, dated leaf tasks spread their remaining work (estimated hours, or a full day per
    working day without an estimate, i.e. 100% units) evenly over their remaining working days
    on their own project's calendar. A person is overallocated in a week when all their projects
    plan more than their working hours, or this project more than their allocation to it. Only
    tasks visible to the requester contribute to either total."""
    today = today or timezone.localdate()
    first = today - timedelta(days=today.weekday())
    starts = [first + timedelta(weeks=n) for n in range(weeks)]
    horizon = starts[-1] + timedelta(days=6)
    allocations = {project.manager_id: 100}
    allocations.update(project.memberships.values_list("user_id", "allocation_percent"))
    people = (
        get_user_model().objects.filter(pk__in=allocations, is_active=True).order_by("first_name", "username")
    )
    tasks = list(
        task_queryset_for_user(actor, Task.objects.all())
        .filter(
            assignee_id__in=allocations,
            structure_type="ACTIVITY",
            children__isnull=True,
            start_date__lte=horizon,
            due_date__isnull=False,
        )
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .exclude(project__isnull=True)
        .select_related(None)
        .prefetch_related(None)
        .only("assignee_id", "project_id", "start_date", "due_date", "estimated_hours", "percent_complete")
    )
    project_ids = {project.pk, *(task.project_id for task in tasks)}
    exceptions_by_project = {pk: {} for pk in project_ids}
    for proj_id, exc_date, working in CalendarException.objects.filter(
        project_id__in=project_ids
    ).values_list("project_id", "date", "working"):
        exceptions_by_project[proj_id][exc_date] = working
    calendars = {pk: WorkCalendar(exceptions=exc) for pk, exc in exceptions_by_project.items()}

    load = {}  # (user, week start) -> [project hours, all hours]
    for task in tasks:
        cal = calendars[task.project_id]
        begin = max(task.start_date, today)
        if begin > task.due_date:
            begin = cal.next_working(today)  # overdue work still has to happen from today on
            end = begin
        else:
            end = task.due_date
        days = max(cal.duration(begin, end), 1)
        remaining = 1 - task.percent_complete / 100
        per_day = (
            float(task.estimated_hours) * remaining / days
            if task.estimated_hours
            else HOURS_PER_DAY * remaining
        )
        day = max(begin, first)
        stop = min(end, horizon)
        while day <= stop:
            if cal.working(day):
                bucket = load.setdefault((task.assignee_id, day - timedelta(days=day.weekday())), [0.0, 0.0])
                bucket[1] += per_day
                if task.project_id == project.pk:
                    bucket[0] += per_day
            day += timedelta(days=1)
    own = calendars[project.pk]
    working_days = {start: own.duration(start, start + timedelta(days=6)) for start in starts}
    rows = []
    for person in people:
        cells = []
        for start in starts:
            project_hours, total_hours = load.get((person.pk, start), (0.0, 0.0))
            capacity = HOURS_PER_DAY * working_days[start]
            allocated = capacity * allocations[person.pk] / 100
            cells.append(
                {
                    "week": start,
                    "project_hours": round(project_hours, 1),
                    "total_hours": round(total_hours, 1),
                    "allocated_hours": round(allocated, 1),
                    "capacity_hours": capacity,
                    "overallocated": total_hours > capacity + 0.05 or project_hours > allocated + 0.05,
                }
            )
        rows.append({"user": person, "allocation": allocations[person.pk], "weeks": cells})
    return {"weeks": starts, "rows": rows}
