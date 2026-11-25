from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.module_access import availability_for_request, require_modules
from core.permissions import read_capability_snapshot
from work.scrum_models import BacklogState

from .models import BacklogItem, Sprint
from .permissions import can_manage_project, can_manage_task, task_queryset_for_user
from .project_services import ProjectConflict
from .project_views import project_for_request
from .scrum_api import ScrumActionSerializer
from .scrum_forms import BacklogForm, SprintForm
from .scrum_services import (
    project_visible_tasks,
    require_delivery_access,
    save_scrum,
    scrum_action,
    sprint_report,
    velocity,
)


def burndown_chart(report, width=560, height=200, pad=28):
    """SVG polyline points for the ideal and actual burndown (one axis: story points)."""
    days = report["burndown"]
    if len(days) < 2 or not report["committed"]:
        return None
    top = report["committed"]

    def x(index):
        return round(pad + index * (width - 2 * pad) / (len(days) - 1), 1)

    def y(value):
        return round(height - pad - value * (height - 2 * pad) / top, 1)

    return {
        "width": width,
        "height": height,
        "baseline": height - pad,
        "top": pad,
        "left": pad,
        "right": width - pad,
        "ideal": " ".join(f"{x(i)},{y(day['ideal'])}" for i, day in enumerate(days)),
        "actual": " ".join(
            f"{x(i)},{y(day['remaining'])}" for i, day in enumerate(days) if day["remaining"] is not None
        ),
        "points": [
            {"x": x(i), "y": y(day["remaining"]), **day}
            for i, day in enumerate(days)
            if day["remaining"] is not None
        ],
    }


def context_for(request, project, tab):
    from .scrum_services import owns_product

    can_manage = can_manage_project(request.user, project)
    open_scrum = project.scrum_enabled and project.status not in {"COMPLETED", "CANCELLED"}
    return {
        "tasks_enabled": availability_for_request(request).enabled("tasks"),
        "project": project,
        "tab": tab,
        "can_manage": can_manage,
        "scrum_editable": open_scrum and can_manage,
        # Product owners prioritise and accept Backlog items; Sprints stay with project management.
        "backlog_editable": open_scrum and (can_manage or owns_product(request.user, project)),
    }


def workspace(request, project, tab):
    if not project.scrum_visible:
        raise Http404
    context = context_for(request, project, tab)
    visible_ids, _ = project_visible_tasks(project, request.user, with_activities=False)
    items = [
        item
        for item in project.backlog_items.select_related("delivery")
        .prefetch_related("sprint_entries__sprint")
        .order_by("position", "created_at", "pk")
        if item.delivery_id in visible_ids
    ]
    for item in items:
        item.allocation = next((e for e in item.sprint_entries.all() if e.allocated), None)
    context["items"] = items
    if tab == "sprints":
        sprints = list(project.sprints.prefetch_related("items__item__delivery"))
        active = [sprint for sprint in sprints if sprint.state == "ACTIVE"]
        for sprint in active:
            sprint.progress = sprint_report(sprint, request.user, visible_ids=visible_ids)
        closed_for_velocity = sorted(
            (sprint for sprint in sprints if sprint.state == "CLOSED"),
            key=lambda sprint: sprint.end_date,
            reverse=True,
        )[:6][::-1]
        history = velocity(project, request.user, sprints=closed_for_velocity, visible_ids=visible_ids)
        context.update(
            active_sprints=active,
            planned_sprints=sorted(
                (sprint for sprint in sprints if sprint.state == "PLANNED"),
                key=lambda sprint: sprint.start_date,
            ),
            closed_sprints=[sprint for sprint in sprints if sprint.state not in {"ACTIVE", "PLANNED"}],
            velocity=history,
        )
    context["board_view"] = tab == "backlog" and request.GET.get("view") == "kanban"
    if context["board_view"]:
        visible = items
        columns = [
            {
                "id": "",
                "label": gettext("Backlog available"),
                "cards": [item for item in visible if item.state == "PENDING" and not item.allocation],
            }
        ]
        sprints = sorted(
            project.sprints.filter(state__in=["ACTIVE", "PLANNED"]),
            key=lambda sprint: (sprint.state != "ACTIVE", sprint.start_date, str(sprint.pk)),
        )
        for sprint in sprints:
            cards = sorted(
                [item for item in visible if item.allocation and item.allocation.sprint_id == sprint.pk],
                key=lambda item: (item.allocation.position, item.allocation.created_at, str(item.pk)),
            )
            columns.append({"id": str(sprint.pk), "label": sprint.title, "sprint": sprint, "cards": cards})
        context["columns"] = columns
    return render(request, "management/project_scrum.html", context)


@login_required
def edit(request, pk, kind, record_pk=None):
    if kind not in {"backlog", "sprints"}:
        raise Http404
    project = project_for_request(request, pk)
    context = context_for(request, project, kind)
    if not (context["scrum_editable"] or (kind == "backlog" and record_pk and context["backlog_editable"])):
        raise PermissionDenied
    model, form_class = (BacklogItem, BacklogForm) if kind == "backlog" else (Sprint, SprintForm)
    obj = get_object_or_404(model, project=project, pk=record_pk) if record_pk else model(project=project)
    if record_pk and kind == "backlog":
        require_delivery_access(request.user, obj)
    form = (
        BacklogForm(
            request.POST or None,
            instance=obj,
            actor=request.user,
            existing=not record_pk and request.GET.get("existing") == "1",
        )
        if kind == "backlog"
        else form_class(request.POST or None, instance=obj)
    )
    if request.method == "POST" and form.is_valid():
        try:
            save_scrum(actor=request.user, project=project, kind=kind, values=form.cleaned_data, pk=record_pk)
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, gettext("Scrum record saved."))
            return redirect("management:project-workspace", pk=pk, tab=kind)
    context.update(form=form)
    return render(request, "management/project_scrum_form.html", context)


@login_required
def detail(request, pk, kind, record_pk):
    project = project_for_request(request, pk)
    if not project.scrum_visible:
        raise Http404
    context = context_for(request, project, kind)
    if kind == "sprints":
        obj = get_object_or_404(
            Sprint.objects.prefetch_related("items__item__delivery"), project=project, pk=record_pk
        )
        visible_ids, activities_by_ancestor = project_visible_tasks(project, request.user)
        entries = [entry for entry in obj.items.all() if entry.item.delivery_id in visible_ids]
        for entry in entries:
            entry.visible_tasks = (
                list(activities_by_ancestor.get(entry.item.delivery_id, ())) if entry.allocated else []
            )
        context.update(
            sprint=obj,
            active_sprint=Sprint.objects.filter(project=project, state="ACTIVE").exclude(pk=obj.pk).first(),
            entries=entries,
            available_items=[
                item
                for item in project.backlog_items.filter(state="PENDING")
                .exclude(sprint_entries__allocated=True)
                .select_related("delivery")
                if item.delivery_id in visible_ids
            ],
            done_count=sum(e.item.state == BacklogState.DONE for e in entries if e.allocated),
            pending_count=sum(e.item.state != BacklogState.DONE for e in entries if e.allocated),
            report=(report := sprint_report(obj, request.user, visible_ids=visible_ids)),
            burndown=burndown_chart(report),
        )
    elif kind == "backlog":
        obj = get_object_or_404(BacklogItem.objects.select_related("delivery"), project=project, pk=record_pk)
        require_delivery_access(request.user, obj)
        parents = dict(project.tasks.values_list("pk", "parent_id"))
        from .scrum_services import descendant_ids

        descendants = descendant_ids(parents, obj.delivery_id)
        all_visible = list(task_queryset_for_user(request.user, project.tasks.select_related("parent")))
        visible_ids = {t.pk for t in all_visible}
        visible_tasks = [t for t in all_visible if t.pk in descendants and t.structure_type == "ACTIVITY"]
        excluded = {obj.delivery_id, *descendants}
        available_tasks = []
        destination_parents = []
        with read_capability_snapshot(request.user):
            for task in all_visible:
                if task.source_managed or not can_manage_task(request.user, task):
                    continue
                if task.structure_type == "ACTIVITY" and task.pk not in descendants:
                    task.current_parent_title = (
                        task.parent.title
                        if task.parent and task.parent_id in visible_ids
                        else gettext("Restricted group")
                        if task.parent
                        else gettext("Project root")
                    )
                    available_tasks.append(task)
                if task.pk not in excluded and task.structure_type != "MILESTONE":
                    destination_parents.append(task)
        context.update(
            item=obj,
            destination_parents=destination_parents,
            visible_tasks=visible_tasks,
            available_tasks=available_tasks,
        )
    else:
        raise Http404
    return render(request, "management/project_scrum_detail.html", context)


@login_required
@require_POST
def action(request, pk):
    project = project_for_request(request, pk)
    payload = ScrumActionSerializer(data=request.POST)
    status = 400
    if payload.is_valid():
        if payload.validated_data["operation"] in {"link_task", "unlink_task"}:
            require_modules(request, "tasks")
        try:
            scrum_action(actor=request.user, project=project, **payload.validated_data)
        except PermissionDenied:
            if request.headers.get("X-Board-Request") == "1":
                return JsonResponse({"message": gettext_lazy("You're not allowed to move.")}, status=403)
            raise
        except ValidationError as exc:
            error = " ".join(exc.messages)
            status = 409 if isinstance(exc, ProjectConflict) else 400
        else:
            if request.headers.get("X-Board-Request") == "1":
                return JsonResponse({"message": gettext_lazy("Busy delivery.")})
            messages.success(request, gettext("Scrum action registered."))
            if payload.validated_data["operation"] == "move":
                return redirect(
                    reverse("management:project-workspace", args=[pk, "backlog"]) + "?view=kanban"
                )
            if payload.validated_data.get("sprint"):
                return redirect(
                    "management:project-scrum-detail",
                    pk=pk,
                    kind="sprints",
                    record_pk=payload.validated_data["sprint"],
                )
            return redirect("management:project-workspace", pk=pk, tab="backlog")
    else:
        error = " ".join(str(e) for errors in payload.errors.values() for e in errors)
    if request.headers.get("X-Board-Request") == "1":
        return JsonResponse({"message": error}, status=status)
    sprint = payload.validated_data.get("sprint") if payload.is_valid() else None
    if sprint:
        # Keep the manager on the Sprint the action came from.
        messages.error(request, error)
        return redirect("management:project-scrum-detail", pk=pk, kind="sprints", record_pk=sprint)
    context = context_for(request, project, "backlog")
    context.update(error=error, return_url=reverse("management:project-workspace", args=[pk, "backlog"]))
    return render(request, "management/project_scrum_form.html", context, status=status)
