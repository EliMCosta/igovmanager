"""Task board presentation and versioned transitions."""

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.module_access import require_modules
from core.permissions import apply_active_unit_scope

from .gantt_services import capabilities
from .models import TERMINAL_TASK_STATUSES, Task, TaskStatus, priority_rank
from .permissions import can_view_task, task_queryset_for_user
from .project_services import ProjectConflict, lock_graph
from .services import transition_task
from .workspace_facts import WorkspaceFacts

ACTION_LABELS = {
    "start": gettext_lazy("Start / resume"),
    "wait": gettext_lazy("Wait"),
    "block": gettext_lazy("Block"),
    "done": gettext_lazy("Finish"),
    "cancel": gettext_lazy("Cancel"),
    "reopen": gettext_lazy("Reopen"),
}

# Terminal cards older than this clutter the board; "View all" links to the full list instead.
RECENT_TERMINAL_WINDOW = timedelta(days=14)


def _view_all_url(request, status):
    query = request.GET.copy()
    for key in list(query):
        if key == "view" or key.startswith("page"):
            query.pop(key)
    query["status"] = status
    return f"{reverse('management:task-list')}?{query.urlencode()}"


def task_columns(request, tasks):
    # board_position is only meaningful within one project's board (see move_card);
    # a multi-project or unfiltered board keeps the priority/due-date rank order.
    single_project = bool(request.GET.get("project", "").strip())
    tasks = (
        tasks.distinct()
        .select_related("project", "assignee", "unit", "required_role", "required_capability")
        .annotate(priority_rank=priority_rank())
    )
    tasks = (
        tasks.order_by("board_position", "pk")
        if single_project
        else tasks.order_by("priority_rank", F("due_date").asc(nulls_last=True), "pk")
    )
    columns = []
    recent_cutoff = timezone.now() - RECENT_TERMINAL_WINDOW
    for status, label in TaskStatus.choices:
        column_tasks = tasks.filter(status=status)
        view_all_url = ""
        if status in TERMINAL_TASK_STATUSES:
            view_all_url = _view_all_url(request, status)
            # Recently closed, not recently edited; legacy rows without closed_at fall back to updated_at.
            column_tasks = column_tasks.filter(
                Q(closed_at__gte=recent_cutoff) | Q(closed_at__isnull=True, updated_at__gte=recent_cutoff)
            )
        total = column_tasks.count()
        parameter = f"page_{status.lower()}"
        try:
            page = max(1, int(request.GET.get(parameter, 1)))
        except ValueError:
            page = 1
        limit = min(page * 20, total)
        cards = list(column_tasks[:limit])
        query = request.GET.copy()
        query[parameter] = str(page + 1)
        columns.append(
            {
                "id": status,
                "label": label,
                "cards": cards,
                "total": total,
                "more_url": f"?{query.urlencode()}" if limit < total else "",
                "view_all_url": view_all_url,
            }
        )
    # Load hierarchy, dependencies and workflow policies once for every card on the page.
    cards = [task for column in columns for task in column["cards"]]
    ids = [task.pk for task in cards]
    grouped = set(Task.objects.filter(parent_id__in=ids).values_list("parent_id", flat=True))
    projects = {task.project_id: task.project for task in cards if task.project_id}
    facts = WorkspaceFacts(projects.values(), task_ids=ids) if projects else None
    for task in cards:
        if task.project_id:
            task.project = projects[task.project_id]
        task_capabilities = capabilities(request.user, task, grouped, facts=facts)
        task.transitions = task_capabilities["transitions"]
        task.board_actions = [(a, ACTION_LABELS[a]) for a in task_capabilities["actions"]]
    return columns


@transaction.atomic
def move_task(*, actor, task, version, action="", target_status=None, justification=""):
    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    if not can_view_task(actor, task):
        raise PermissionDenied
    try:
        expected = parse_datetime(version)
    except (TypeError, ValueError):
        expected = None
    if expected is None or expected != task.updated_at:
        raise ProjectConflict(gettext("The card has changed; the board needs to be refreshed."))
    return transition_task(
        actor=actor, task=task, action=action, target_status=target_status, justification=justification
    )


@login_required
@require_POST
def task_move(request, pk):
    require_modules(request, "tasks")
    task = get_object_or_404(
        task_queryset_for_user(
            request.user,
            apply_active_unit_scope(Task.objects.filter(structure_type="ACTIVITY"), request.user),
        ),
        pk=pk,
    )
    status, warnings = 200, []
    try:
        changed = move_task(
            actor=request.user,
            task=task,
            version=request.POST.get("version"),
            action=request.POST.get("action", ""),
            target_status=request.POST.get("target_status") or None,
            justification=request.POST.get("justification", ""),
        )
        warnings = getattr(changed, "transition_warnings", [])
        updated = (
            gettext("Task status updated, with warnings:") if warnings else gettext("Task status updated.")
        )
        message = " ".join([updated, *warnings])
    except ValidationError as exc:
        status = 409 if isinstance(exc, ProjectConflict) else 400
        message = " ".join(exc.messages)
    except PermissionDenied:
        status, message = 403, gettext("You're not allowed to move.")
    if request.headers.get("X-Board-Request") == "1":
        return JsonResponse({"message": message}, status=status)
    (messages.error if status != 200 else messages.warning if warnings else messages.success)(
        request, message
    )
    query = request.GET.copy()
    query["view"] = "kanban"
    return redirect(f"{reverse('management:task-list')}?{query.urlencode()}")
