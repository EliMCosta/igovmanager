import hashlib
import json
from datetime import date
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from core.list_filters import PAGE_SIZE, filter_values
from core.localization import display_value
from core.models import CapabilityCode
from core.module_access import availability_for_request
from core.permissions import has_action_capability
from core.unit_scope import active_unit_scope

from .evm import earned_value
from .gantt_services import editor_data
from .models import (
    ProjectChange,
    Task,
    TaskDependency,
    TaskStatus,
    WorkPriority,
)
from .permissions import (
    can_manage_project,
    can_view_project_changes,
    can_view_project_detail,
    can_view_task,
    can_view_tasks,
    is_project_participant,
    project_queryset_for_user,
    task_queryset_for_user,
)
from .project_configuration import portfolio_rows, project_product_managers, project_team
from .project_forms import BaselineForm, DependencyForm, ScheduleForm, record_form
from .project_queries import (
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
    can_decide_change,
    can_request_change,
    create_baseline,
    decide_change,
    move_card,
    remove_resource,
    require_detail,
    require_manager,
    resource_queryset,
    save_dependency,
    save_resource,
    simulate_schedule,
    visible_baselines,
)
from .resources import resource_load
from .scheduling import annotate_float

RESOURCE_LABELS = {
    "calendar": gettext_lazy("Calendar exceptions"),
    "charter": gettext_lazy("Project charter and closure"),
    "stakeholders": gettext_lazy("Stakeholders"),
    "fields": gettext_lazy("Custom task fields"),
    "costs": gettext_lazy("Costs per delivery or work package"),
    "risks": gettext_lazy("Project risks"),
    "changes": gettext_lazy("Change requests"),
}


def project_for_request(request, pk, *, change_records=False):
    project = get_object_or_404(project_queryset_for_user(request.user, detail=not change_records), pk=pk)
    if change_records:
        if not can_view_project_changes(request.user, project):
            raise Http404
    else:
        require_detail(request.user, project)
    return project


def workspace_url(project, tab=None):
    if tab in {"gantt", "kanban"} and not getattr(project, f"{tab}_enabled"):
        tab = None
    return reverse("management:project-workspace", args=[project.pk, tab or project.default_work_view])


def _forecast_rows(project):
    """Gantt rows, read only, for the steps the project's running process instances that plan no tasks have
    not reached: a separate series, not tasks."""
    from governance.services.bpms_plan import forecast

    label = gettext("Forecast")
    return [
        {
            "id": f"forecast:{instance.pk}:{ident}",
            "title": f"{label} · {instance.element_name(ident)} · {instance.process.code}",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "progress": 0,
            "status": TaskStatus.TODO,
            "status_label": label,
            "assignee_name": "",
            "priority_label": "",
            "type": "ACTIVITY",
            "structure_type": "ACTIVITY",
            "structure_role": "",
            "structure_label": label,
            "ancestors": "",
            "parent": None,
            "depth": 0,
            "group": False,
            "overdue": False,
            "critical": False,
            "total_float": None,
            "blocked_by_dependency": False,
            "blocked_start": False,
            "blocked_finish": False,
            "schedule_warnings": [],
            "url": "",
            "forecast": True,
        }
        for instance, ident, start, end in forecast(project)
    ]


@login_required
def workspace(request, pk, tab):
    if tab == "changes":
        # Keep already-delivered notification links usable; the target enforces access.
        return redirect("management:project-records", pk=pk, kind="changes")
    if tab not in {
        "work",
        "kanban",
        "gantt",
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
    if tab == "gantt" and unit_scope is None:
        if editor is None:
            annotate_float(project, rows, data["dependencies"])
    else:
        for row in rows:
            row["total_float"], row["critical"] = None, False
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
        values = filter_values(request.GET, key)
        if values:
            rows = [row for row in rows if str(row[field]) in values]
    if deliveries := filter_values(request.GET, "delivery"):
        rows = [
            row
            for row in rows
            if any(row["id"] == delivery or delivery in row["ancestors"].split() for delivery in deliveries)
        ]
    if request.GET.get("due"):
        try:
            due = date.fromisoformat(request.GET["due"])
        except ValueError:
            due = None
        if due:
            rows = [row for row in rows if row["end"] and date.fromisoformat(row["end"]) <= due]
    if request.GET.get("q"):
        rows = [row for row in rows if request.GET["q"].casefold() in row["title"].casefold()]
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
    parent_ids = {row["parent"] for row in rows}
    scheduled_rows = [row for row in rows if row["start"] and row["end"]]
    filtered = any(request.GET.get(name) for name in ("q", "assignee", "unit", "priority", "delivery", "due"))
    # ponytail: hidden under any filter rather than filtered with the tasks; filter them by delivery if asked.
    forecast = _forecast_rows(project) if tab == "gantt" and not filtered and unit_scope is None else []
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
            "name": ("◆ " if row["type"] == "MILESTONE" else "")
            + (f"⚙ {gettext('Process step')} · " if row.get("process_step") else "")
            + row["title"],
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
            "total_float": row["total_float"],
            "deadline": row.get("deadline"),
            "percent_complete": row.get("percent_complete"),
            "blocked_by_dependency": row["blocked_by_dependency"],
            "blocked_start": row["blocked_start"],
            "blocked_finish": row["blocked_finish"],
            "url": row["url"] if task_links_enabled else "",
            "dependencies": dependencies_by_successor.get(row["id"], []),
            "custom_class": f"project-status-{row['status'].lower()}"
            + (" project-forecast" if row.get("forecast") else ""),
        }
        for row in (scheduled_rows + forecast if tab == "gantt" else [])
    ]
    members = list(project.memberships.select_related("user", "unit"))
    member_units = sorted(
        {member.unit.pk: member.unit for member in members if member.unit_id}.values(),
        key=lambda unit: (unit.code, str(unit.pk)),
    )
    context = {
        "project": project,
        "tab": tab,
        "portfolio_rows": portfolio_rows(project, request.user) if tab == "team" else [],
        "product_managers": project_product_managers(project, request.user) if tab == "team" else [],
        "team_members": project_team(project, request.user) if tab == "team" else [],
        "resource_load": resource_load(project, request.user) if tab == "team" else None,
        "can_manage": can_manage_project(request.user, project),
        "can_assign_members": can_manage_project(request.user, project, action="assign"),
        "can_create_task": project.status not in {"COMPLETED", "CANCELLED"}
        and is_project_participant(request.user, project)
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
        "scheduled_rows": scheduled_rows + forecast,
        # A package without work has nothing to schedule; its children carry the dates.
        "unscheduled_rows": [
            row
            for row in rows
            if (not row["start"] or not row["end"]) and (row["type"] != "PACKAGE" or row["id"] in parent_ids)
        ],
        "workspace_summary": {
            "total": sum(not row["group"] for row in summary_rows),
            "done": sum(not row["group"] and row["status"] == TaskStatus.DONE for row in summary_rows),
            "overdue": sum(not row["group"] and row["overdue"] for row in summary_rows),
            "blocked": sum(not row["group"] and row["status"] == TaskStatus.BLOCKED for row in summary_rows),
            "pending_dependency": sum(
                not row["group"]
                and row["status"] not in {TaskStatus.DONE, TaskStatus.CANCELLED, TaskStatus.BLOCKED}
                and row["blocked_by_dependency"]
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
            (value, label, column_pages[value], (project.kanban_wip_limits or {}).get(value))
            for value, label in (TaskStatus.choices if tab == "kanban" else [])
            if value != TaskStatus.CANCELLED or request.GET.get("cancelled") == "1"
        ],
        "gantt_data": gantt,
        "gantt_editor_data": editor,
        "calendar_data": [
            {"date": c.date.isoformat(), "label": c.label, "working": c.working}
            for c in project.calendar_exceptions.all()
        ]
        if tab == "gantt"
        else [],
        "members": members,
        "member_units": member_units,
        "priorities": WorkPriority.choices,
        "deliveries": [row for row in data["tasks"] if row["group"]],
        "resources": [
            (kind, label)
            for kind, label in RESOURCE_LABELS.items()
            if kind in {"charter", "stakeholders", "costs", "risks", "changes", "fields"}
        ],
        "cost_totals": cost_totals(project, request.user) if tab == "management" else {},
        "earned_value": earned_value(project, request.user, data["tasks"]) if tab == "management" else None,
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
    if tab == "gantt" and can_view_tasks(request.user, project.tasks.all()):
        baselines = visible_baselines(request.user, project.schedule_baselines.all())
        context["baselines"] = baselines
        try:
            selected_id = UUID(baseline_id) if baseline_id else None
        except ValueError:
            baseline = None
        else:
            baseline = (
                next((item for item in baselines if item.pk == selected_id), None)
                if selected_id
                else (baselines[0] if baselines else None)
            )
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
    project = project_for_request(request, pk, change_records=kind == "changes")
    delivery = cost_delivery(request, project) if kind == "costs" else None
    queryset = resource_queryset(kind, project)
    if kind == "costs":
        queryset = queryset.filter(
            Q(delivery__isnull=True) | Q(delivery__in=task_queryset_for_user(request.user))
        ).select_related("delivery")
        if delivery:
            queryset = queryset.filter(delivery=delivery)
    elif kind == "risks":
        queryset = queryset.select_related("project__manager", "institutional_risk")
    elif kind == "changes":
        queryset = queryset.filter(
            Q(cost__isnull=True)
            | Q(cost__delivery__isnull=True)
            | Q(cost__delivery__in=task_queryset_for_user(request.user))
        ).select_related("cost")
    records = list(queryset)
    from .project_services import RESOURCE_FIELDS

    rows = []
    for obj in records:
        values = []
        for name in RESOURCE_FIELDS[kind]:
            value = getattr(obj, name)
            if name == "institutional_risk" and value:
                from .project_services import can_reference

                if not can_reference(request.user, value):
                    value = gettext("Restricted reference")
            field = obj._meta.get_field(name)
            value = display_value(field, value)
            if kind == "changes" and obj.state == "PENDING" and value not in (None, ""):
                # The decider weighs the proposal against what is in force today.
                current = {
                    "planned_start": project.planned_start,
                    "planned_end": project.planned_end,
                    "proposed_estimated": obj.cost.estimated if obj.cost_id else None,
                }.get(name)
                if current is not None:
                    value = f"{display_value(field, current)} → {value}"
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
            "change_records_only": not can_view_project_detail(request.user, project),
            "title": RESOURCE_LABELS[kind],
            "records": rows,
            "delivery": delivery,
            "can_manage": can_manage_project(request.user, project),
            "can_add": (
                can_request_change(request.user, project)
                if kind == "changes"
                else can_manage_project(request.user, project)
            )
            and not (kind == "charter" and records),
            "tab": "settings" if kind == "calendar" else "management",
        },
    )


@login_required
def resource_edit(request, pk, kind, record_pk=None):
    if kind not in RESOURCE_MODELS:
        raise Http404
    project = project_for_request(request, pk)
    if kind == "changes":
        if record_pk is not None or not can_request_change(request.user, project):
            raise PermissionDenied
    elif not can_manage_project(request.user, project):
        raise PermissionDenied
    queryset = resource_queryset(kind, project)
    if kind == "costs":
        queryset = queryset.filter(
            Q(delivery__isnull=True) | Q(delivery__in=task_queryset_for_user(request.user))
        )
    instance = get_object_or_404(queryset, pk=record_pk) if record_pk else None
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
            save_resource(
                actor=request.user,
                project=project,
                kind=kind,
                values=values,
                instance=instance,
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
    require_manager(request.user, project)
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
            messages.success(request, gettext("Schedule updated."))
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
    require_manager(request.user, project)
    instance = (
        get_object_or_404(
            TaskDependency.objects.select_related("predecessor", "successor"),
            pk=dependency_pk,
            successor__project=project,
        )
        if dependency_pk
        else None
    )
    if instance is not None and not (
        can_view_task(request.user, instance.predecessor) and can_view_task(request.user, instance.successor)
    ):
        raise Http404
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
            messages.success(
                request,
                gettext("Dependency removed.")
                if form.cleaned_data.get("remove")
                else gettext("Dependency saved."),
            )
            return redirect(workspace_url(project, "gantt"))
    return render(
        request,
        "management/form.html",
        {
            "title": gettext_lazy("Dependency"),
            "form": form,
            "cancel_url": workspace_url(project, "gantt"),
        },
    )


@login_required
def baseline_create(request, pk):
    project = project_for_request(request, pk)
    require_manager(request.user, project)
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
def msproject_export(request, pk):
    from .msproject import export_project

    project = project_for_request(request, pk)
    response = HttpResponse(
        export_project(actor=request.user, project=project), content_type="application/xml"
    )
    response["Content-Disposition"] = content_disposition_header(True, f"{project.code}.xml")
    return response


@login_required
def msproject_import(request, pk):
    from .msproject import import_project
    from .project_forms import MSProjectImportForm

    project = project_for_request(request, pk)
    if not can_manage_project(request.user, project):
        raise PermissionDenied
    form = MSProjectImportForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            from .msproject import MAX_IMPORT_BYTES

            result = import_project(
                actor=request.user,
                project=project,
                content=form.cleaned_data["file"].read(MAX_IMPORT_BYTES + 1),
            )
        except ValidationError as exc:
            from .views import _add_form_error

            _add_form_error(form, exc)
        else:
            messages.success(
                request,
                gettext(
                    "%(tasks)s tasks and %(dependencies)s dependencies imported. Review the recalculated schedule and apply it."
                )
                % result,
            )
            if result["progress_ignored"]:
                messages.warning(
                    request,
                    ngettext(
                        "Progress reported in the file was not imported for %(count)s task; update it as work starts.",
                        "Progress reported in the file was not imported for %(count)s tasks; update it as work starts.",
                        len(result["progress_ignored"]),
                    )
                    % {"count": len(result["progress_ignored"])},
                )
            url = workspace_url(project, "gantt")
            return redirect(f"{url}?recalculate=1" if url.endswith("/gantt/") else url)
    return render(
        request,
        "management/form.html",
        {
            "title": gettext_lazy("Import Microsoft Project schedule"),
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
        label = gettext("%(task)s moved to %(status)s.") % {
            "task": changed.display_title,
            "status": changed.get_status_display(),
        }
        if not json_response:
            messages.success(request, label)
        for warning in getattr(changed, "transition_warnings", []):
            messages.warning(request, warning)
    except PermissionDenied as exc:
        if json_response:
            return JsonResponse({"message": str(exc)}, status=403)
        messages.error(request, str(exc))
    except ValidationError as exc:
        if json_response:
            return JsonResponse(
                {"message": "; ".join(exc.messages)},
                status=409 if isinstance(exc, ProjectConflict) else 400,
            )
        messages.error(request, "; ".join(exc.messages))
    query = request.GET.urlencode()
    url = workspace_url(project, "kanban") + (f"?{query}" if query else "")
    if json_response:
        return JsonResponse({"url": url, "message": label})
    return redirect(url)


@login_required
@require_POST
def record_action(request, pk, kind, record_pk):
    project = project_for_request(request, pk, change_records=kind == "changes")
    try:
        if kind == "calendar":
            obj = get_object_or_404(resource_queryset(kind, project), pk=record_pk)
            remove_resource(
                actor=request.user,
                project=project,
                kind=kind,
                instance=obj,
                justification=request.POST.get("justification", ""),
                preview_token=request.POST.get("preview_token"),
            )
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
    else:
        messages.success(
            request,
            gettext("Removed.")
            if kind == "calendar"
            else gettext("Change approved and applied.")
            if request.POST["action"] == "approve"
            else gettext("Change rejected."),
        )
    return redirect("management:project-records", pk=pk, kind=kind)
