"""Task board presentation and versioned transitions."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, F, IntegerField, Value, When
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.module_access import require_modules
from core.permissions import apply_active_unit_scope

from .gantt_services import capabilities
from .models import Task, TaskStatus
from .permissions import task_queryset_for_user
from .project_services import ProjectConflict, lock_graph
from .services import transition_task

ACTION_LABELS = {
    "start": gettext_lazy("Start / resume"),
    "wait": gettext_lazy("Wait"),
    "block": gettext_lazy("Block"),
    "done": gettext_lazy("Finish"),
    "cancel": gettext_lazy("Cancel"),
    "reopen": gettext_lazy("Reopen"),
}


def task_columns(request, tasks):
    tasks = (
        tasks.distinct()
        .select_related("project", "assignee", "unit", "required_role", "required_capability")
        .annotate(
            priority_order=Case(
                When(priority="URGENT", then=Value(0)),
                When(priority="HIGH", then=Value(1)),
                When(priority="NORMAL", then=Value(2)),
                default=Value(3),
                output_field=IntegerField(),
            )
        )
        .order_by("priority_order", F("due_date").asc(nulls_last=True), "pk")
    )
    columns = []
    for status, label in TaskStatus.choices:
        column_tasks = tasks.filter(status=status)
        total = column_tasks.count()
        parameter = f"page_{status.lower()}"
        try:
            page = max(1, int(request.GET.get(parameter, 1)))
        except ValueError:
            page = 1
        limit = min(page * 20, total)
        cards = list(column_tasks[:limit])
        grouped = set(
            Task.objects.filter(parent_id__in=[t.pk for t in cards]).values_list("parent_id", flat=True)
        )
        for task in cards:
            task_capabilities = capabilities(request.user, task, grouped)
            task.transitions = task_capabilities["transitions"]
            task.board_actions = [
                (a, ACTION_LABELS[a]) for a in task_capabilities["actions"]
            ]
        query = request.GET.copy()
        query[parameter] = str(page + 1)
        columns.append(
            {
                "id": status,
                "label": label,
                "cards": cards,
                "total": total,
                "more_url": f"?{query.urlencode()}" if limit < total else "",
            }
        )
    return columns


@transaction.atomic
def move_task(*, actor, task, version, action="", target_status=None, justification=""):
    lock_graph()
    task = Task.objects.select_for_update().get(pk=task.pk)
    if not task_queryset_for_user(actor).filter(pk=task.pk).exists():
        raise PermissionDenied
    try:
        expected = parse_datetime(version)
    except (TypeError, ValueError):
        expected = None
    if expected is None or expected != task.updated_at:
        raise ProjectConflict(gettext("The card has changed; the frame needs to be updated."))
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
    status = 200
    try:
        changed = move_task(
            actor=request.user,
            task=task,
            version=request.POST.get("version"),
            action=request.POST.get("action", ""),
            target_status=request.POST.get("target_status") or None,
            justification=request.POST.get("justification", ""),
        )
        message = " ".join([gettext("Task status updated."), *getattr(changed, "transition_warnings", [])])
    except ValidationError as exc:
        status = 409 if isinstance(exc, ProjectConflict) else 400
        message = " ".join(exc.messages)
    except PermissionDenied:
        status, message = 403, gettext("You're not allowed to move.")
    if request.headers.get("X-Board-Request") == "1":
        return JsonResponse({"message": message}, status=status)
    (messages.success if status == 200 else messages.error)(request, message)
    query = request.GET.copy()
    query["view"] = "kanban"
    return redirect(f"{reverse('management:task-list')}?{query.urlencode()}")
