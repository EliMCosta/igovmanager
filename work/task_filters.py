"""Task-list predicates shared by list, board and exports, over authorized inputs."""

from datetime import timedelta
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import BadRequest, ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext

from core.list_filters import filter_field, filter_options, filter_values, query_params

from .models import TERMINAL_TASK_STATUSES, TaskKind, TaskStatus, WorkPriority

MAX_DB_INT = 2**63 - 1
MAX_DB_INT_DIGITS = len(str(MAX_DB_INT))


def bounded_pk(value: str) -> int | None:
    if not (isinstance(value, str) and value.isascii() and value.isdigit()):
        return None
    stripped = value.lstrip("0")
    if not stripped or len(stripped) > MAX_DB_INT_DIGITS:
        return None
    parsed = int(stripped)
    return parsed if parsed <= MAX_DB_INT else None


def filter_tasks(tasks, params, user, *, board_view=False):
    params = query_params(params)
    legacy_group = params.get("group", "").strip()
    query = params.get("q", "").strip()
    status = params.get("status", "").strip()
    priority = params.get("priority", "").strip()
    project_id = params.get("project", "").strip()

    domain = params.get("domain", "").strip()
    kind = params.get("kind", "").strip()
    due = params.get("due", "").strip()
    deadline_filter = params.get("deadline", "").strip()
    assignee = params.get("assignee", "").strip()
    assignee_pk = bounded_pk(assignee)
    selected_assignee = (
        get_user_model().objects.filter(pk=assignee_pk).first() if assignee_pk is not None else None
    )
    if query:
        tasks = tasks.filter(Q(title__icontains=query) | Q(description__icontains=query))
    from .task_query import compile_query

    advanced_query, query_error, query_order, query_fields = (
        params.get("query", "").strip(),
        "",
        [],
        set(),
    )
    if advanced_query:
        try:
            condition, query_order, query_fields = compile_query(advanced_query, user)
            tasks = tasks.filter(condition)
        except ValidationError as exc:
            query_error = " ".join(exc.messages)
            tasks = tasks.none()

    def _filter_status(tasks, status):
        if status in TaskStatus.values:
            tasks = tasks.filter(status=status)
        else:
            status = ""
            # A query that names the status decides it; otherwise the list shows open work.
            if (
                ("status" not in params or filter_values(params, "status"))
                and not board_view
                and "status" not in query_fields
            ):
                tasks = tasks.exclude(status__in=TERMINAL_TASK_STATUSES)
        return tasks

    tasks = filter_options(tasks, params, "status", status, _filter_status, allowed=TaskStatus.values)

    tasks = filter_field(tasks, params, "priority", "priority", default=priority, allowed=WorkPriority.values)

    def _filter_project_id(tasks, project_id):
        if project_id:
            try:
                project_id = str(UUID(project_id))
            except ValueError as exc:
                raise BadRequest(gettext("Invalid project.")) from exc
            tasks = tasks.filter(project_id=project_id)
        return tasks

    tasks = filter_options(tasks, params, "project", project_id, _filter_project_id)

    tasks = filter_field(tasks, params, "domain", "domain", default=domain)
    assignees = [pk for value in filter_values(params, "assignee") if (pk := bounded_pk(value)) is not None]
    if assignees:
        tasks = tasks.filter(assignee_id__in=assignees)
    if legacy_group == "execute":
        tasks = tasks.filter(kind=TaskKind.EXECUTE)
    elif legacy_group == "review":
        tasks = tasks.filter(kind=TaskKind.REVIEW)

    def _filter_kind(tasks, kind):
        if kind in TaskKind.values:
            tasks = tasks.filter(kind=kind)
        elif kind:
            kind = ""
        return tasks

    tasks = filter_options(tasks, params, "kind", kind, _filter_kind, allowed=TaskKind.values)
    today = timezone.localdate()

    def _filter_due(tasks, due):
        if due == "overdue":
            tasks = tasks.exclude(status__in=TERMINAL_TASK_STATUSES).filter(due_date__lt=today)
        elif due == "soon":
            tasks = tasks.exclude(status__in=TERMINAL_TASK_STATUSES).filter(
                due_date__range=(today, today + timedelta(days=14))
            )
        elif due != "":
            due = ""
        return tasks

    tasks = filter_options(tasks, params, "due", due, _filter_due, allowed=("overdue", "soon"))

    def _filter_deadline_filter(tasks, deadline_filter):
        if deadline_filter == "overdue":
            tasks = tasks.exclude(status__in=TERMINAL_TASK_STATUSES).filter(deadline__lt=today)
        elif deadline_filter == "soon":
            tasks = tasks.exclude(status__in=TERMINAL_TASK_STATUSES).filter(
                deadline__range=(today, today + timedelta(days=7))
            )
        elif deadline_filter != "":
            deadline_filter = ""
        return tasks

    tasks = filter_options(
        tasks, params, "deadline", deadline_filter, _filter_deadline_filter, allowed=("overdue", "soon")
    )

    return tasks, {
        "query": query,
        "status": status,
        "priority": priority,
        "project_id": project_id,
        "domain": domain,
        "kind": kind,
        "due": due,
        "deadline_filter": deadline_filter,
        "selected_assignee": selected_assignee,
        "advanced_query": advanced_query,
        "query_error": query_error,
        "query_order": query_order,
        "query_fields": query_fields,
    }
