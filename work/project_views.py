import hashlib
import json
from datetime import date
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.list_filters import PAGE_SIZE
from core.models import CapabilityCode
from core.module_access import availability_for_request
from core.permissions import has_action_capability
from core.unit_scope import active_unit_scope

from .gantt_services import editor_data
from .models import (
    KeyResult,
    OKRCycle,
    OKRObjective,
    ProjectChange,
    Task,
    TaskDependency,
    TaskStatus,
    WorkPriority,
)
from .permissions import can_manage_project, can_view_task, project_queryset_for_user, task_queryset_for_user
from .planning import supported_key_results
from .project_configuration import OKR_RESOURCES, portfolio_rows, project_product_managers, project_team
from .project_forms import BaselineForm, DependencyForm, ScheduleForm, record_form
from .project_queries import (
    checkin_results,
    cost_totals,
    hydrate_workspace_rows,
    project_scope_rows,
    workspace_data,
    workspace_outline,
)
from .project_services import (
    RESOURCE_MODELS,
    ProjectConflict,
    apply_schedule,
    baseline_visible,
    can_decide_change,
    can_request_change,
    carry_objective,
    create_baseline,
    decide_change,
    move_card,
    remove_resource,
    require_detail,
    resource_queryset,
    save_dependency,
    save_resource,
    simulate_schedule,
    transition_cycle,
)
from .scheduling import critical_task_ids

RESOURCE_LABELS = {
    "calendar": gettext_lazy("Project calendar"),
    "cycles": gettext_lazy("OKR Cycles"),
    "objectives": gettext_lazy("Objectives"),
    "key-results": gettext_lazy("Key results"),
    "check-ins": "Check-ins",
    "contributions": gettext_lazy("Contributions"),
    "charter": gettext_lazy("Term of opening and closing"),
    "stakeholders": gettext_lazy("Parties concerned"),
    "costs": gettext_lazy("Costs per delivery or work package"),
    "risks": gettext_lazy("Project risks"),
    "changes": gettext_lazy("Requests for change"),
}


def project_for_request(request, pk):
    project = get_object_or_404(project_queryset_for_user(request.user, detail=True), pk=pk)
    require_detail(request.user, project)
    return project


def workspace_url(project, tab=None):
    if tab in {"gantt", "kanban"} and not getattr(project, f"{tab}_enabled"):
        tab = None
    return reverse("management:project-workspace", args=[project.pk, tab or project.default_work_view])


@login_required
def workspace(request, pk, tab):
    if tab not in {
        "work",
        "kanban",
        "gantt",
        "okrs",
        "team",
        "history",
        "management",
        "backlog",
        "sprints",
    }:
        raise Http404
    project = project_for_request(request, pk)
    from .project_configuration import require_project_view

    require_project_view(project, tab)
    if tab in {"backlog", "sprints"}:
        from .scrum_views import workspace as scrum_workspace

        return scrum_workspace(request, project, tab)
    task_links_enabled = availability_for_request(request).enabled("tasks")
    if tab == "okrs" and not project.okr_visible:
        raise Http404
    unit_scope = active_unit_scope(request.user)
    from .project_services import connected_projects
    from .workspace_facts import WorkspaceFacts

    facts = WorkspaceFacts(connected_projects(project)) if tab == "gantt" else None
    editor = editor_data(actor=request.user, project=project, facts=facts) if tab == "gantt" else None
    # The editor already builds the unscoped workspace. Copy its rows before
    # adding display-only fields and filtering the table; keep the editor's
    # complete graph untouched. Selected unit scopes retain their own query.
    data = (
        {**editor, "tasks": [dict(row) for row in editor["tasks"]]}
        if editor is not None and unit_scope is None
        else workspace_data(project, request.user, unit_scope=unit_scope, facts=facts)
        if tab in {"gantt", "management"}
        else workspace_outline(project, request.user, unit_scope=unit_scope)
    )
    rows = data["tasks"]
    # On the whole schedule, before filters hide links of the chain. A unit scope already
    # dropped part of the chain, so no highlight is better than a wrong one.
    critical = (
        critical_task_ids(project, rows, data["dependencies"])
        if tab == "gantt" and unit_scope is None
        else set()
    )
    for row in rows:
        row["critical"] = row["id"] in critical
    by_id = {row["id"]: row for row in rows}
    for row in rows:
        ancestors = []
        parent = by_id.get(row["parent"])
        while parent:
            ancestors.append(parent["id"])
            parent = by_id.get(parent["parent"])
        row["ancestors"] = " ".join(ancestors)
    for key, field in [
        ("assignee", "assignee"),
        ("unit", "unit"),
        ("priority", "priority"),
    ]:
        value = request.GET.get(key, "")
        if value:
            rows = [row for row in rows if str(row[field]) == value]
    if delivery := request.GET.get("delivery"):
        rows = [row for row in rows if row["id"] == delivery or delivery in row["ancestors"].split()]
    if request.GET.get("due"):
        try:
            due = date.fromisoformat(request.GET["due"])
        except ValueError:
            due = None
        if due:
            rows = [row for row in rows if row["end"] and date.fromisoformat(row["end"]) <= due]
    if request.GET.get("q"):
        rows = [row for row in rows if request.GET["q"].casefold() in row["title"].casefold()]
    for key, path in [
        ("cycle", "okr_contributions__key_result__objective__cycle_id"),
        ("objective", "okr_contributions__key_result__objective_id"),
        ("key_result", "okr_contributions__key_result_id"),
    ]:
        value = request.GET.get(key)
        if value:
            try:
                UUID(value)
                ids = {
                    str(i)
                    for i in Task.objects.filter(project=project, **{path: value}).values_list(
                        "pk", flat=True
                    )
                }
            except ValueError:
                ids = set()
            rows = [row for row in rows if row["id"] in ids]
    if request.GET.get("cancelled") != "1":
        rows = [row for row in rows if row["status"] != TaskStatus.CANCELLED]
    today = timezone.localdate()
    for row in rows:
        row["end_date"] = date.fromisoformat(row["end"]) if row["end"] else None
        row["overdue"] = bool(
            row["end_date"]
            and row["end_date"] < today
            and row["status"] not in {TaskStatus.DONE, TaskStatus.CANCELLED}
        )
    summary_rows = rows
    page = None
    column_pages = {}
    if tab == "work":
        page = Paginator([row for row in rows if row["type"] != "PACKAGE"], PAGE_SIZE).get_page(
            request.GET.get("page")
        )
        rows = hydrate_workspace_rows(project, request.user, data["tasks"], list(page))
        page.object_list = rows
    elif tab == "kanban":
        selected = []
        for status, _ in TaskStatus.choices:
            cards = sorted(
                (row for row in rows if row["status"] == status and not row["group"]),
                key=lambda row: (row["board_position"], row["id"]),
            )
            column = Paginator(cards, PAGE_SIZE).get_page(request.GET.get("page_" + status))
            column_pages[status] = column
            selected.extend(column)
        rows = hydrate_workspace_rows(project, request.user, data["tasks"], selected)
    elif tab not in {"gantt", "management"}:
        rows = []
    for row in rows:
        row["priority_label"] = WorkPriority(row["priority"]).label
        row["assignee_initials"] = "".join(word[0] for word in row["assignee_name"].split()[:2]).upper()
        row["url"] = reverse("management:task-detail", args=[row["id"]])
    scheduled_rows = [row for row in rows if row["start"] and row["end"]]
    scheduled_ids = {row["id"] for row in scheduled_rows}
    visible_ids = {row["id"] for row in rows}
    dependencies = [dep for dep in data["dependencies"] if dep["successor"] in visible_ids]
    dependencies_by_successor = {}
    for dep in dependencies:
        if dep["predecessor"] in scheduled_ids:
            dependencies_by_successor.setdefault(dep["successor"], []).append(dep["predecessor"])
    gantt = [
        {
            "id": row["id"],
            "name": ("◆ " if row["type"] == "MILESTONE" else "") + row["title"],
            "start": row["start"],
            "end": row["end"],
            "progress": row["progress"],
            "status_label": row["status_label"],
            "assignee_name": row["assignee_name"],
            "priority_label": row["priority_label"],
            "type": row["type"],
            "structure_type": row["structure_type"],
            "structure_role": row["structure_role"],
            "ancestors": row["ancestors"],
            "parent": row["parent"],
            "group": row["group"],
            "overdue": row["overdue"],
            "critical": row["critical"],
            "blocked_by_dependency": row["blocked_by_dependency"],
            "blocked_start": row["blocked_start"],
            "blocked_finish": row["blocked_finish"],
            "url": row["url"] if task_links_enabled else "",
            "dependencies": dependencies_by_successor.get(row["id"], []),
            "custom_class": f"project-status-{row['status'].lower()}",
        }
        for row in (scheduled_rows if tab == "gantt" else [])
    ]
    cycles = project.okr_cycles.prefetch_related("objectives__key_results__checkins")
    if tab == "okrs":
        for cycle in cycles:
            for objective in cycle.objectives.all():
                results = list(objective.key_results.all())
                progress = []
                for result in results:
                    result.ui_summary = result.summary_for(request.user)
                    progress.append(result.ui_summary["progress"])
                objective.ui_progress = (
                    round(sum(value or 0 for value in progress) / len(progress), 2) if progress else None
                )
                objective.ui_measurement_coverage = (
                    round(sum(value is not None for value in progress) * 100 / len(progress))
                    if progress
                    else 0
                )
    context = {
        "project": project,
        "tab": tab,
        "portfolio_rows": portfolio_rows(project, request.user) if tab == "team" else [],
        "product_managers": project_product_managers(project, request.user) if tab == "team" else [],
        "team_members": project_team(project, request.user) if tab == "team" else [],
        "can_manage": can_manage_project(request.user, project),
        "can_assign_members": can_manage_project(request.user, project, action="assign"),
        "can_create_task": project.status not in {"COMPLETED", "CANCELLED"}
        and has_action_capability(
            request.user, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(project.unit_id or "")
        ),
        "rows": rows,
        "page": page,
        "has_workspace_filters": any(
            request.GET.get(name)
            for name in (
                "q",
                "assignee",
                "unit",
                "priority",
                "delivery",
                "due",
                "cycle",
                "objective",
                "key_result",
                "cancelled",
            )
        ),
        "history_page": Paginator(
            project.activities.select_related("actor").order_by("-created_at", "-pk"), PAGE_SIZE
        ).get_page(request.GET.get("page"))
        if tab == "history"
        else None,
        "scope_rows": project_scope_rows(project, rows) if tab == "management" else [],
        "execution_rows": [
            {
                **row,
                "ancestors": " ".join(
                    ancestor for ancestor in row["ancestors"].split() if by_id[ancestor]["type"] != "PACKAGE"
                ),
                "depth": sum(by_id[ancestor]["type"] != "PACKAGE" for ancestor in row["ancestors"].split()),
            }
            for row in (rows if tab == "work" else [])
            if row["type"] != "PACKAGE"
        ],
        "scheduled_rows": scheduled_rows,
        "unscheduled_rows": [row for row in rows if not row["start"] or not row["end"]],
        "workspace_summary": {
            "total": sum(not row["group"] for row in summary_rows),
            "done": sum(not row["group"] and row["status"] == TaskStatus.DONE for row in summary_rows),
            "overdue": sum(not row["group"] and row["overdue"] for row in summary_rows),
            "blocked": sum(
                not row["group"]
                and row["status"] not in {TaskStatus.DONE, TaskStatus.CANCELLED}
                and (row["status"] == TaskStatus.BLOCKED or row["blocked_by_dependency"])
                for row in summary_rows
            ),
        },
        "status_choices": [
            (value, label)
            for value, label in TaskStatus.choices
            if value != TaskStatus.CANCELLED or request.GET.get("cancelled") == "1"
        ],
        "outcomes": data["outcomes"],
        "dependencies": dependencies,
        "board_version": hashlib.sha256(
            json.dumps(data["tasks"], sort_keys=True, default=str).encode()
        ).hexdigest()
        if tab == "kanban"
        else "",
        "columns": [
            (value, label, column_pages[value])
            for value, label in (TaskStatus.choices if tab == "kanban" else [])
            if value != TaskStatus.CANCELLED or request.GET.get("cancelled") == "1"
        ],
        "gantt_data": gantt,
        "gantt_editor_data": editor,
        "calendar_data": [
            {"date": c.date.isoformat(), "label": c.label, "working": c.working}
            for c in project.calendar_exceptions.all()
        ],
        "members": project.memberships.select_related("user", "unit"),
        "priorities": WorkPriority.choices,
        "deliveries": [row for row in data["tasks"] if row["group"]],
        "cycles": cycles,
        "objectives": OKRObjective.objects.filter(cycle__project=project),
        "key_results": KeyResult.objects.filter(objective__cycle__project=project),
        "plan_key_results": supported_key_results(project, request.user) if tab == "okrs" else [],
        "resources": [
            (kind, label)
            for kind, label in RESOURCE_LABELS.items()
            if kind in {"charter", "stakeholders", "costs", "risks", "changes"}
        ],
        "cost_totals": cost_totals(project) if tab == "management" else {},
    }
    if tab == "kanban":
        detailed = {row["id"]: row for row in rows}
        for status, column in column_pages.items():
            column.object_list = [detailed[row["id"]] for row in column.object_list]
            params = request.GET.copy()
            params["page_" + status] = column.number + 1
            column.more_url = "?" + params.urlencode()
            params["page_" + status] = max(1, column.number - 1)
            column.previous_url = "?" + params.urlencode()
            column.next_task = (
                column.paginator.object_list[column.end_index()]["id"] if column.has_next() else ""
            )
    baseline_id = request.GET.get("baseline")
    # Historical snapshots can include task titles that are now restricted.
    if tab == "gantt" and all(can_view_task(request.user, t) for t in project.tasks.all()):
        baselines = project.schedule_baselines.filter(
            pk__in=[
                item.pk for item in project.schedule_baselines.all() if baseline_visible(request.user, item)
            ]
        )
        context["baselines"] = baselines
        try:
            baseline = baselines.filter(pk=UUID(baseline_id)).first() if baseline_id else baselines.first()
        except ValueError:
            baseline = None
        if baseline:
            current = {row["id"]: row for row in data["tasks"]}
            comparison = []
            previous_ids = set()
            for old in baseline.snapshot["tasks"]:
                previous_ids.add(old["id"])
                new = current.get(old["id"])
                comparison.append(
                    {
                        "title": old["title"],
                        "before": old["end"],
                        "after": new["end"] if new else None,
                        "deviation": (date.fromisoformat(new["end"]) - date.fromisoformat(old["end"])).days
                        if new and new["end"] and old["end"]
                        else None,
                        "structural_change": not new
                        or new["parent"] != old["parent"]
                        or new["type"] != old["type"],
                    }
                )
            comparison.extend(
                {
                    "title": row["title"],
                    "before": None,
                    "after": row["end"],
                    "deviation": None,
                    "structural_change": True,
                }
                for row in data["tasks"]
                if row["id"] not in previous_ids
            )
            context.update(baseline=baseline, comparison=comparison)
    return render(request, "management/project_workspace.html", context)


def cost_delivery(request, project):
    value = request.GET.get("delivery")
    if not value:
        return None
    try:
        delivery_id = UUID(value)
    except ValueError as exc:
        raise Http404(gettext("Invalid work package.")) from exc
    return get_object_or_404(
        task_queryset_for_user(request.user), pk=delivery_id, project=project, structure_type="PACKAGE"
    )


@login_required
def resource_list(request, pk, kind):
    if kind not in RESOURCE_MODELS:
        raise Http404
    project = project_for_request(request, pk)
    delivery = cost_delivery(request, project) if kind == "costs" else None
    queryset = resource_queryset(kind, project)
    if kind == "costs":
        queryset = queryset.filter(delivery__in=task_queryset_for_user(request.user)).select_related(
            "delivery"
        )
        if delivery:
            queryset = queryset.filter(delivery=delivery)
    records = list(queryset)
    if kind == "contributions":
        records = [obj for obj in records if can_view_task(request.user, obj.task)]
    if kind == "check-ins":
        records = [
            obj
            for obj in records
            if not obj.attachment_id or can_view_task(request.user, obj.attachment.task)
        ]
    from .project_services import RESOURCE_FIELDS

    rows = []
    for obj in records:
        values = []
        for name in RESOURCE_FIELDS[kind]:
            value = getattr(obj, name)
            if name in {"indicator", "institutional_risk"} and value:
                from .project_services import can_reference

                if not can_reference(request.user, value):
                    value = gettext("Restricted reference")
            field = obj._meta.get_field(name)
            if field.choices:
                value = getattr(obj, f"get_{name}_display")()
            if name == "risk_owner":
                value = obj.owner
            values.append((field.verbose_name, value))
            if name == "impact":
                values.append((gettext("Exposure (probability × impact)"), obj.exposure))
        if kind == "changes":
            obj.can_decide = obj.state == "PENDING" and can_decide_change(request.user, obj)
        rows.append((obj, values))
    return render(
        request,
        "management/project_records.html",
        {
            "project": project,
            "kind": kind,
            "title": RESOURCE_LABELS[kind],
            "records": rows,
            "delivery": delivery,
            "can_manage": can_manage_project(request.user, project)
            and (kind not in OKR_RESOURCES or project.okr_enabled),
            "can_add": (
                checkin_results(project, request.user).exists()
                if kind == "check-ins"
                else can_request_change(request.user, project)
                if kind == "changes"
                else can_manage_project(request.user, project)
            )
            and not (kind == "charter" and records)
            and (kind not in OKR_RESOURCES or project.okr_enabled),
            "tab": "okrs"
            if kind in {"cycles", "objectives", "key-results", "check-ins", "contributions"}
            else "management",
        },
    )


@login_required
def resource_edit(request, pk, kind, record_pk=None):
    if kind not in RESOURCE_MODELS or (kind == "check-ins" and record_pk is not None):
        raise Http404
    project = project_for_request(request, pk)
    if kind == "changes":
        if record_pk is not None or not can_request_change(request.user, project):
            raise PermissionDenied
    elif kind != "check-ins" and not can_manage_project(request.user, project):
        raise PermissionDenied
    if kind in OKR_RESOURCES and not project.okr_enabled:
        raise PermissionDenied(gettext("Enable OKRs in project settings to edit these records."))
    instance = get_object_or_404(resource_queryset(kind, project), pk=record_pk) if record_pk else None
    form = record_form(
        kind,
        actor=request.user,
        project=project,
        data=request.POST if request.method == "POST" else None,
        instance=instance,
    )
    delivery = cost_delivery(request, project) if kind == "costs" else None
    if delivery and instance is None and request.method == "GET":
        form.initial["delivery"] = delivery
    if request.method == "POST" and form.is_valid():
        try:
            values = dict(form.cleaned_data)
            reason = values.pop("adjustment_reason", "")
            save_resource(
                actor=request.user,
                project=project,
                kind=kind,
                values=values,
                instance=instance,
                justification=reason,
                preview_token=request.POST.get("preview_token"),
            )
        except ValidationError as exc:
            from .views import _add_form_error

            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Record saved."))
            if kind == "costs":
                url = reverse("management:project-records", args=[pk, kind])
                return redirect(f"{url}?delivery={values['delivery'].pk}")
            return redirect("management:project-records", pk=pk, kind=kind)
    return render(
        request,
        "management/form.html",
        {
            "title": RESOURCE_LABELS[kind],
            "description": (
                gettext(
                    "Register here risks of project execution. Risks of products and services should be registered in MANAGEMENT > Risks."
                )
            )
            if kind == "risks"
            else "",
            "form": form,
            "cancel_url": reverse("management:project-records", args=[pk, kind]),
        },
    )


@login_required
def schedule_edit(request, pk):
    project = project_for_request(request, pk)
    form = ScheduleForm(request.POST or None, actor=request.user, project=project)
    result, error, code = None, "", 200
    if request.method == "POST" and request.POST.get("token"):
        try:
            apply_schedule(actor=request.user, project=project, token=request.POST["token"])
        except ValidationError as exc:
            form = ScheduleForm(actor=request.user, project=project)
            error = "; ".join(exc.messages)
            code = 409 if isinstance(exc, ProjectConflict) else 400
        else:
            messages.success(request, gettext("Time frame up."))
            return redirect(workspace_url(project, "gantt"))
    elif request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        limits = {}
        if values["project_start"] or values["project_end"]:
            limits[str(project.pk)] = {
                "start": values["project_start"] or project.planned_start,
                "end": values["project_end"] or project.planned_end,
            }
        for name, value in values.items():
            if name.startswith("connected_") and value:
                project_id = (
                    name[len("connected_") : -len("_start")]
                    if name.endswith("_start")
                    else name[len("connected_") : -len("_end")]
                )
                from .models import Project

                linked = Project.objects.get(pk=project_id)
                limits[project_id] = {
                    "start": values.get(f"connected_{project_id}_start") or linked.planned_start,
                    "end": values.get(f"connected_{project_id}_end") or linked.planned_end,
                }
        try:
            result = simulate_schedule(
                actor=request.user,
                project=project,
                changes={str(values["task"].pk): {"start": values["start"], "end": values["end"]}},
                project_dates=limits,
            )
        except ValidationError as exc:
            from .views import _add_form_error

            _add_form_error(form, exc)
    return render(
        request,
        "management/project_schedule.html",
        {"project": project, "form": form, "simulation": result, "error": error},
        status=code,
    )


@login_required
def dependency_edit(request, pk, dependency_pk=None):
    project = project_for_request(request, pk)
    instance = (
        get_object_or_404(TaskDependency, pk=dependency_pk, successor__project=project)
        if dependency_pk
        else None
    )
    initial = (
        {
            "predecessor": instance.predecessor_id,
            "successor": instance.successor_id,
            "lag": instance.lag,
            "dependency_type": instance.dependency_type,
        }
        if instance
        else None
    )
    form = DependencyForm(request.POST or None, actor=request.user, project=project, initial=initial)
    if not instance:
        form.fields.pop("remove")
    if request.method == "POST" and form.is_valid():
        try:
            dependency = save_dependency(
                actor=request.user,
                instance=instance,
                preview_token=request.POST.get("preview_token"),
                **form.cleaned_data,
            )
            for warning in getattr(dependency, "transition_warnings", []):
                messages.warning(request, warning)
        except ValidationError as exc:
            from .views import _add_form_error

            _add_form_error(form, exc)
        else:
            return redirect(workspace_url(project, "gantt"))
    return render(
        request,
        "management/form.html",
        {
            "title": gettext_lazy("Dependence"),
            "form": form,
            "cancel_url": workspace_url(project, "gantt"),
        },
    )


@login_required
def baseline_create(request, pk):
    project = project_for_request(request, pk)
    form = BaselineForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            create_baseline(actor=request.user, project=project, **form.cleaned_data)
        except ValidationError as exc:
            from .views import _add_form_error

            _add_form_error(form, exc)
        else:
            return redirect(workspace_url(project, "gantt"))
    return render(
        request,
        "management/form.html",
        {
            "title": gettext_lazy("Register schedule baseline"),
            "form": form,
            "cancel_url": workspace_url(project, "gantt"),
        },
    )


@login_required
@require_POST
def card_move(request, pk, task_pk):
    project = project_for_request(request, pk)
    from .project_configuration import require_project_view

    require_project_view(project, "kanban")
    task = get_object_or_404(Task, project=project, pk=task_pk)
    json_response = request.headers.get("Accept") == "application/json"
    try:
        changed = move_card(
            actor=request.user,
            task=task,
            version=request.POST.get("version", ""),
            action=request.POST.get("action", ""),
            target_status=request.POST.get("target_status") or None,
            justification=request.POST.get("justification", ""),
            before=request.POST.get("before") or None,
        )
        for warning in getattr(changed, "transition_warnings", []):
            messages.warning(request, warning)
    except PermissionDenied as exc:
        if json_response:
            return JsonResponse({"error": str(exc)}, status=403)
        messages.error(request, str(exc))
    except ValidationError as exc:
        if json_response:
            return JsonResponse(
                {"error": "; ".join(exc.messages)},
                status=409 if isinstance(exc, ProjectConflict) else 400,
            )
        messages.error(request, "; ".join(exc.messages))
    query = request.GET.urlencode()
    url = workspace_url(project, "kanban") + (f"?{query}" if query else "")
    if json_response:
        return JsonResponse({"url": url})
    return redirect(url)


@login_required
@require_POST
def record_action(request, pk, kind, record_pk):
    project = project_for_request(request, pk)
    try:
        if kind in {"calendar", "contributions"}:
            obj = get_object_or_404(resource_queryset(kind, project), pk=record_pk)
            remove_resource(
                actor=request.user,
                project=project,
                kind=kind,
                instance=obj,
                justification=request.POST.get("justification", ""),
                preview_token=request.POST.get("preview_token"),
            )
        elif kind == "cycles":
            cycle = get_object_or_404(OKRCycle, pk=record_pk, project=project)
            transition_cycle(
                actor=request.user,
                cycle=cycle,
                action=request.POST.get("action"),
                justification=request.POST.get("justification", ""),
            )
        elif kind == "objectives":
            obj = get_object_or_404(OKRObjective, pk=record_pk, cycle__project=project)
            cycle = get_object_or_404(OKRCycle, pk=request.POST.get("target_cycle"), project=project)
            carry_objective(actor=request.user, objective=obj, target_cycle=cycle)
        elif kind == "changes":
            obj = get_object_or_404(ProjectChange, pk=record_pk, project=project)
            if request.POST.get("action") not in {"approve", "reject"}:
                raise ValidationError(gettext("Invalid decision."))
            decide_change(
                actor=request.user,
                change=obj,
                approve=request.POST["action"] == "approve",
                justification=request.POST.get("justification", ""),
                preview_token=request.POST.get("preview_token"),
            )
        else:
            raise Http404
    except PermissionDenied as exc:
        # E.g. an approver who can't see a connected project's schedule: explain on the list.
        messages.error(request, str(exc) or gettext("You're not allowed to take this action."))
        return redirect("management:project-records", pk=pk, kind=kind)
    except ValidationError as exc:
        from .scheduling import SchedulePreviewRequired

        if isinstance(exc, SchedulePreviewRequired):
            return render(
                request,
                "management/schedule_confirmation.html",
                {
                    "preview": exc.preview,
                    "submitted": [
                        (k, v)
                        for k, v in request.POST.items()
                        if k not in {"csrfmiddlewaretoken", "preview_token"}
                    ],
                    "cancel_url": reverse("management:project-records", args=[pk, kind]),
                },
            )
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:project-records", pk=pk, kind=kind)
