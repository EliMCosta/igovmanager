from __future__ import annotations

from datetime import date
from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, gettext_noop, ngettext, pgettext, pgettext_lazy
from django.views.decorators.http import require_POST
from django.views.decorators.vary import vary_on_headers

from core.audit import audit_request_id, audit_source
from core.list_filters import (
    PAGE_SIZE,
    apply_sort,
    filter_field,
    filter_values,
    status_tabs_context,
)
from core.models import AccessRole, AuditEvent, Capability, CapabilityCode, OrganizationUnit
from core.navigation import navigation_read_required
from core.permissions import (
    action_capability_candidates,
    apply_active_unit_scope,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from core.unit_scope import PERSONAL_TASK_TABS, available_management_units, personal_task_tab
from governance.models import PlanningScope
from work.models import TaskStructure

from . import project_templates
from .adapters import (
    can_plan_source_dates,
    completion_form_offered,
    completion_note_required,
    source_editable_fields,
)
from .flow_types import flow_types
from .forms import (
    AttachmentForm,
    ChecklistItemForm,
    ChecklistNotApplicableForm,
    CommentForm,
    CustomValuesForm,
    ProjectForm,
    ProjectMemberForm,
    ProjectTemplateCostFormSet,
    ProjectTemplateForm,
    ProjectTemplateItemFormSet,
    ProjectTemplateRiskFormSet,
    ProjectTemplateStakeholderFormSet,
    ReasonForm,
    TaskAssignmentForm,
    TaskDatesForm,
    TaskForm,
    TaskPoolPolicyForm,
    TaskTemplateFieldFormSet,
    TaskTemplateForm,
    TimeEntryForm,
    assignee_candidates,
    picker_label,
    selected_pk,
    template_rows,
)
from .models import (
    TERMINAL_PROJECT_STATUSES,
    TERMINAL_TASK_STATUSES,
    Project,
    ProjectApproach,
    ProjectStatus,
    ProjectTemplate,
    ProjectTemplateItem,
    Task,
    TaskAttachment,
    TaskChecklistItem,
    TaskComment,
    TaskFieldDefinition,
    TaskKind,
    TaskOrigin,
    TaskPoolPolicy,
    TaskStatus,
    TaskTemplate,
    WorkPriority,
    leaves_done_share,
    priority_rank,
    status_rank,
)
from .permissions import (
    can_claim_task,
    can_configure_pools,
    can_configure_project,
    can_execute_task,
    can_log_time,
    can_manage_project,
    can_manage_task,
    can_reassign_task,
    can_view_ppm,
    can_view_project_detail,
    can_view_project_summary,
    can_view_task,
    is_project_participant,
    project_queryset_for_user,
    task_pool_policy,
    task_queryset_for_user,
    user_meets_task_requirement,
)
from .project_configuration import (
    plan_action_links,
    planning_contacts,
    planning_issues,
    portfolio_issues,
    portfolio_rows,
    project_product_managers,
    project_team,
)
from .services import (
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    assign_task,
    claim_task,
    configure_pool_policy,
    create_project,
    create_task,
    edit_checklist_item,
    follow_task,
    log_time,
    mitigation_wait,
    move_checklist_item,
    open_project_tasks,
    process_label,
    project_close_issues,
    remove_attachment,
    remove_checklist_item,
    remove_project_member,
    return_task_to_pool,
    running_processes,
    set_checklist_item_not_applicable,
    share_attachment,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_project,
    update_task,
)
from .source_adapters import ProcessTokenAdapter
from .task_filters import bounded_pk
from .task_templates import can_manage_templates, save_template
from .task_workflow import completion_readiness, transition_options


def _page(request: HttpRequest, records, *, per_page: int = PAGE_SIZE):
    return Paginator(records, per_page).get_page(request.GET.get("page"))


TASK_SORT_FIELDS = {"due": "due_date", "priority": "priority_rank", "status": "status_rank"}
PROJECT_SORT_FIELDS = {"code": "code", "unit": "unit__code", "status": "status", "end": "planned_end"}


def _validation_text(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return " ".join(
            str(message) for messages_list in exc.message_dict.values() for message in messages_list
        )
    return " ".join(exc.messages)


def _add_form_error(form, exc: ValidationError) -> None:
    from .scheduling import SchedulePreviewRequired

    if isinstance(exc, SchedulePreviewRequired):
        form.schedule_preview = exc.preview
        return
    if (
        hasattr(exc, "message_dict")
        and set(exc.message_dict) == {"version_links"}
        and "version_links" in form.fields
    ):
        form.add_error("version_links", exc.message_dict["version_links"])
    else:
        form.add_error(None, _validation_text(exc))


def _task_for_user(user, pk) -> Task:
    task = get_object_or_404(
        Task.objects.select_related(
            "project",
            "project__manager",
            "unit",
            "assignee",
            "required_role",
            "required_capability",
        ),
        pk=pk,
    )
    if not can_view_task(user, task):
        raise PermissionDenied
    return task


# Tab labels agree with the plural "projects" noun in gendered languages.
PROJECT_STATUS_TABS = [
    (ProjectStatus.PLANNED, pgettext_lazy("project status tab", "Planned")),
    (ProjectStatus.ACTIVE, pgettext_lazy("project status tab", "Active")),
    (ProjectStatus.PAUSED, pgettext_lazy("project status tab", "Paused")),
    (ProjectStatus.COMPLETED, pgettext_lazy("project status tab", "Completed")),
    (ProjectStatus.CANCELLED, pgettext_lazy("project status tab", "Cancelled")),
]


@navigation_read_required("projects")
def project_list(request: HttpRequest) -> HttpResponse:
    status_tabs = status_tabs_context(
        request.GET,
        parameter="status",
        choices=PROJECT_STATUS_TABS,
        clear_url=reverse("management:project-list"),
        all_label=pgettext("project status tab", "All"),
    )
    selected_status = status_tabs["status_filter_selected"]
    approach = request.GET.get("approach", "")
    approach = approach if approach in ProjectApproach.values else ""
    ppm_visible = can_view_ppm(request.user)
    # The list or Gantt choice is shared with the portfolio and program dashboards for the session.
    selected_view = request.GET.get("view", request.session.get("ppm_view", "list"))
    selected_view = selected_view if ppm_visible and selected_view in {"list", "gantt"} else "list"
    if ppm_visible and request.GET.get("view") in {"list", "gantt"}:
        request.session["ppm_view"] = selected_view
    params = request.GET.copy()
    params.setlist("status", status_tabs["status_filter_values"])
    if "automatic_health" not in params and params.get("health"):
        params.setlist("automatic_health", params.getlist("health"))
    params.setlist("health", params.getlist("report_health"))

    filter_form = None
    filter_invalid = status_tabs["status_filter_invalid"]
    programs = []
    portfolios = []
    gantt_rows = []
    gantt_relations = []
    if ppm_visible:
        from .ppm_forms import FilterForm
        from .ppm_queries import ManagementData

        filter_form = FilterForm(params, actor=request.user)
        filter_invalid = filter_invalid or not filter_form.is_valid()
        project_filters = {"pk__in": []} if filter_invalid else {}
        if not filter_invalid:
            for name, field in (
                ("status", "status"),
                ("unit", "unit"),
                ("manager", "manager"),
                ("start", "planned_end__gte"),
                ("end", "planned_start__lte"),
            ):
                if value := filter_form.cleaned_data.get(name):
                    project_filters[f"{field}__in" if name in {"status", "unit", "manager"} else field] = (
                        value
                    )
        if approach:
            project_filters["approach"] = approach
        data = ManagementData(request.user, project_filters=project_filters, defer_task_facts=True)
        if not filter_invalid and filter_form.cleaned_data.get("automatic_health"):
            data.load_task_facts(data.objects["project"])
        programs = list(data.objects["program"].values())
        portfolios = list(data.objects["portfolio"].values())
        if filter_invalid:
            project_ids = []
        else:
            project_ids = sorted(
                data.filter_ids(filter_form.cleaned_data),
                key=lambda pk: (data.objects["project"][pk].code, str(pk)),
            )
            if request.GET.get("sort", "").removeprefix("-") in PROJECT_SORT_FIELDS:
                project_ids = list(
                    apply_sort(
                        Project.objects.filter(pk__in=project_ids), request, PROJECT_SORT_FIELDS
                    ).values_list("pk", flat=True)
                )
        page = Paginator(project_ids, PAGE_SIZE).get_page(request.GET.get("page"))
        data.load_task_facts(page.object_list)
        projects = [data.objects["project"][pk] for pk in page.object_list]
        page.object_list = projects
        rows = [data.row(project) for project in projects]
        if selected_view == "gantt":
            gantt_rows = data.gantt_rows(
                rows,
                filter_form.cleaned_data.get("start") if not filter_invalid else None,
                filter_form.cleaned_data.get("end") if not filter_invalid else None,
            )
            page_keys = {row["key"] for row in rows}
            gantt_relations = [
                relation
                for relation in [*data.relations, *data.operational]
                if relation["source"] in page_keys or relation["target"] in page_keys
            ]
    else:
        queryset = (
            project_queryset_for_user(request.user)
            .select_related("institutional_objective")
            .prefetch_related(
                Prefetch(
                    "tasks",
                    queryset=Task.objects.only(
                        "pk",
                        "project_id",
                        "parent_id",
                        "structure_type",
                        "status",
                        "due_date",
                        "estimated_hours",
                        "percent_complete",
                    ),
                ),
                "memberships",
            )
        )
        queryset = apply_active_unit_scope(queryset, request.user)
        query = request.GET.get("q", "").strip()
        automatic_health = params.get("automatic_health", "").strip()
        unit_id = request.GET.get("unit", "").strip()
        if query:
            detailed_ids = project_queryset_for_user(request.user, detail=True).values("pk")
            queryset = queryset.filter(
                Q(code__icontains=query)
                | Q(title__icontains=query)
                | Q(pk__in=detailed_ids, description__icontains=query)
            )
        if status_tabs["status_filter_invalid"]:
            queryset = queryset.none()
        elif selected_status:
            queryset = queryset.filter(status__in=status_tabs["status_filter_values"])
        if unit_id:
            try:
                unit_ids = [UUID(value) for value in filter_values(request.GET, "unit")]
            except ValueError:
                filter_invalid = True
                queryset = queryset.none()
            else:
                queryset = queryset.filter(unit_id__in=unit_ids)
        if approach:
            queryset = queryset.filter(approach=approach)
        queryset = apply_sort(queryset, request, PROJECT_SORT_FIELDS)
        projects = list(queryset) if automatic_health else queryset
        health_values = filter_values(
            params, "automatic_health", allowed=("ACTION_REQUIRED", "OVERDUE", "ATTENTION", "ON_TRACK")
        )
        if health_values:
            projects = [
                project
                for project in projects
                if any(
                    project.health in {"OVERDUE", "ATTENTION"}
                    if value == "ACTION_REQUIRED"
                    else project.health == value
                    for value in health_values
                )
            ]
        page = _page(request, projects)

    from .project_queries import project_outcomes

    detail_ids = set(
        project_queryset_for_user(request.user, detail=True)
        .filter(pk__in=[project.pk for project in page])
        .values_list("pk", flat=True)
    )
    summaries = project_outcomes([project for project in page if project.pk in detail_ids], request.user)
    for project in page:
        if ppm_visible:
            metrics = data.project_metrics[project.pk]
            project.list_health = metrics["automatic_health"]
            total, done = metrics["tasks_total"], metrics["tasks_progress"]
        else:
            task_facts = list(project.tasks.all())
            project.list_health = project.health_from_tasks(task_facts)
            parents = {task.parent_id for task in task_facts if task.parent_id}
            leaves = [
                task
                for task in task_facts
                if task.structure_type == TaskStructure.ACTIVITY
                and task.pk not in parents
                and task.status != "CANCELLED"
            ]
            total, done = (
                len(leaves),
                leaves_done_share((t.status, t.estimated_hours, t.percent_complete) for t in leaves),
            )
        project.list_progress = (
            round(done * 100 / total) if total else (100 if project.status == "COMPLETED" else 0)
        )
        project.detail_visible = project.pk in detail_ids
        if project.detail_visible:
            project.outcomes = summaries[project.pk]
    view_query = request.GET.copy()
    view_query.pop("page", None)
    view_query["view"] = "list"
    list_query = view_query.urlencode()
    view_query["view"] = "gantt"
    gantt_query = view_query.urlencode()
    query = request.GET.get("q", "").strip()
    advanced_filters = any(
        request.GET.get(name)
        for name in (
            "portfolio",
            "program",
            "unit",
            "manager",
            "report_health",
            "automatic_health",
            "health",
            "start",
            "end",
            "unassigned",
        )
    )
    context = {
        "page": page,
        "query": query,
        "automatic_health": params.get("automatic_health", "").strip(),
        "selected_health": params.get("automatic_health", "").strip(),
        "selected_unit": request.GET.get("unit", "").strip(),
        "filter_form": filter_form,
        "filter_invalid": filter_invalid,
        "advanced_filters": advanced_filters,
        "project_clear_url": status_tabs["status_filter_clear_url"],
        # The default "ACTIVE" status tab is the plain landing page, not a user-picked filter.
        "has_filters": bool(query or approach) or advanced_filters,
        "selected_approach": approach,
        "approach_choices": ProjectApproach.choices,
        "selected_view": selected_view,
        "list_query": list_query,
        "gantt_query": gantt_query,
        "programs": programs,
        "portfolios": portfolios,
        "gantt_rows": gantt_rows,
        "gantt_relations": gantt_relations,
        "units": OrganizationUnit.objects.filter(active=True),
        "can_create": has_action_capability(request.user, CapabilityCode.PROJECTS_MANAGE, "create"),
        "can_manage_project_templates": project_templates.can_manage_templates(request.user),
        "can_create_program": ppm_visible
        and has_action_capability(request.user, CapabilityCode.PROGRAMS_MANAGE, "create"),
        "can_create_portfolio": ppm_visible
        and has_action_capability(request.user, CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE, "create"),
        "can_view_ppm": ppm_visible,
        **status_tabs,
    }
    return render(request, "management/project_list.html", context, status=400 if filter_invalid else 200)


@login_required
def project_create(request: HttpRequest) -> HttpResponse:
    if not has_action_capability(request.user, CapabilityCode.PROJECTS_MANAGE, "create"):
        raise PermissionDenied
    templates = list(ProjectTemplate.objects.filter(active=True))
    template = next((item for item in templates if str(item.pk) == request.GET.get("template")), None)
    form = ProjectForm(request.POST or None, actor=request.user, template=template)
    if request.method == "POST" and form.is_valid():
        try:
            project = create_project(actor=request.user, template=template, **form.cleaned_data)
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Project created."))
            return redirect("management:project-detail", pk=project.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("New project"),
            "preflight": [
                gettext(
                    "Project manager: define scope, dates and a product or service with an active owner."
                ),
                gettext(
                    "Planning coordinator: link the project to a compatible authorized action. Check the execution window before starting."
                ),
                gettext(
                    "After saving, the project shows portfolio and planning impediments together. Draft preparation may continue while authorization is pending."
                ),
            ],
            "eyebrow": gettext("Portfolio"),
            "description": gettext(
                "Define the scope, the approach, the person responsible and the planned period."
            ),
            "cancel_url": reverse("management:project-list"),
            "task_templates": templates,
            "selected_template": template,
            "template_label": gettext("Project template"),
        },
    )


BASELINE_MISSING = gettext_noop(
    "The project has no schedule baseline yet: a project manager who sees every task registers it so "
    "schedule variance has a reference."
)


@login_required
def project_detail(request: HttpRequest, pk) -> HttpResponse:
    project = get_object_or_404(
        Project.objects.select_related("unit", "manager", "institutional_objective").prefetch_related(
            "memberships__user",
            "memberships__unit",
            "activities__actor",
        ),
        pk=pk,
    )
    if not can_view_project_summary(request.user, project):
        raise PermissionDenied
    detailed = can_view_project_detail(request.user, project)
    from governance.services.risk_planning import coverage_request_panel

    blockers = planning_issues(project, request.user) if detailed else []
    from governance.services import bpm

    from .planning import earlier_start_actions, linked_actions, plan_allowed_start, supported_key_results
    from .project_queries import project_scope_rows, workspace_data

    workspace = workspace_data(project, request.user) if detailed else None
    rows = workspace["tasks"] if workspace else []
    next_delivery = min(
        (
            row
            for row in rows
            if row["structure_role"] == "DELIVERY"
            and row["end"]
            and row["status"] not in TERMINAL_TASK_STATUSES
        ),
        key=lambda row: row["end"],
        default=None,
    )
    today = timezone.localdate().isoformat()
    if next_delivery:
        next_delivery["end_date"] = date.fromisoformat(next_delivery["end"])
    active_sprint = (
        project.sprints.filter(state="ACTIVE").first() if detailed and project.scrum_visible else None
    )
    sprint_progress = None
    attention_rows = rows
    if active_sprint:
        from .scrum_services import sprint_report

        sprint_progress = sprint_report(active_sprint, request.user)
        sprint_deliveries = {
            str(pk)
            for pk in active_sprint.items.filter(allocated=True).values_list("item__delivery_id", flat=True)
        }
        attention_rows = []
        for row in rows:  # workspace rows are ordered parent before child
            if row["id"] in sprint_deliveries or row["parent"] in sprint_deliveries:
                sprint_deliveries.add(row["id"])
                attention_rows.append(row)
    blocked_rows = [
        row
        for row in attention_rows
        if row["status"] not in TERMINAL_TASK_STATUSES
        and (row["status"] == TaskStatus.BLOCKED or row["blocked_by_dependency"])
    ]
    context = {
        "project": project,
        "detailed": detailed,
        "can_save_as_template": detailed and project_templates.can_manage_templates(request.user),
        "bpm_cycles": bpm.visible(request.user).filter(deliveries__project=project) if detailed else [],
        "portfolio_rows": portfolio_rows(project, request.user) if detailed else [],
        "portfolio_issues": portfolio_issues(project, request.user) if detailed else [],
        "planning_issues": blockers,
        "coverage_request": coverage_request_panel(request.user, project=project, blocked=bool(blockers))
        if detailed
        else None,
        "earlier_start_actions": earlier_start_actions(project, request.user) if detailed else [],
        "plan_allowed_start": plan_allowed_start(project) if detailed else None,
        # The overview offers the start where its conditions are listed, as the settings page does.
        "show_activation": detailed
        and project.status in {ProjectStatus.PLANNED, ProjectStatus.PAUSED}
        and can_manage_project(request.user, project, action="execute"),
        "product_managers": project_product_managers(project, request.user) if detailed else [],
        "team_members": project_team(project, request.user) if detailed else [],
        "can_manage": can_manage_project(request.user, project),
        "scope_rows": project_scope_rows(project, rows) if workspace else [],
        "next_delivery": next_delivery,
        "overdue_tasks": sum(
            row["end"]
            and row["end"] < today
            and not row["group"]
            and row["status"] not in TERMINAL_TASK_STATUSES
            for row in rows
            if row["end"]
        ),
        "active_sprint": active_sprint,
        "sprint_progress": sprint_progress,
        "blocked_tasks": len(blocked_rows),
        "first_blocked_task": blocked_rows[0] if blocked_rows else None,
        "plan_key_results": supported_key_results(project, request.user) if detailed else [],
        "plan_actions": linked_actions(project, request.user) if detailed else [],
        # The activation baseline is skipped when the activator cannot see every task.
        "baseline_missing": gettext(BASELINE_MISSING)
        if detailed
        and project.status in {ProjectStatus.ACTIVE, ProjectStatus.PAUSED}
        and can_manage_project(request.user, project)
        and not project.schedule_baselines.exists()
        else "",
    }
    return render(request, "management/project_detail.html", context)


@login_required
def project_edit(request: HttpRequest, pk) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    if not can_configure_project(request.user, project):
        raise PermissionDenied
    can_manage = can_manage_project(request.user, project)
    if request.method == "POST" and not can_manage:
        raise PermissionDenied
    from .forms import ProjectTaskWorkflowForm
    from .planning import earlier_start_actions

    workflow_post = request.method == "POST" and request.POST.get("settings_section") == "task_workflow"
    workflow_form = ProjectTaskWorkflowForm(
        request.POST if workflow_post else None, project=project, auto_id="id_workflow_%s"
    )
    form = ProjectForm(
        request.POST if request.method == "POST" and not workflow_post else None,
        instance=project,
        actor=request.user,
        # The project page's "adjust the planned start" comes with the date the plan allows (R9-PLAN-04).
        initial={"planned_start": request.GET["planned_start"]} if request.GET.get("planned_start") else None,
    )
    active_form = workflow_form if workflow_post else form
    response_status = 200
    if request.method == "POST" and active_form.is_valid():
        try:
            project = update_project(
                actor=request.user,
                project=project,
                preview_token=request.POST.get("preview_token"),
                **active_form.cleaned_data,
            )
        except ValidationError as exc:
            from .project_services import ProjectConflict

            response_status = 409 if isinstance(exc, ProjectConflict) else 200
            _add_form_error(active_form, exc)
        else:
            messages.success(request, gettext("Project updated."))
            return redirect("management:project-edit", pk=project.pk)
    if request.method == "POST":
        # The heading and pending banners show what is stored, not the unsaved form values (R10-PLAN-02).
        project = Project.objects.get(pk=project.pk)
    if getattr(form, "schedule_preview", None):
        # The preview follows the dates it reschedules, before the other panels (R10-PLAN-02).
        general, *others = form.layout_sections
        form.layout_sections = ({**general, "include": "management/_schedule_preview.html"}, *others)
    running = list(running_processes(project))
    from governance.bpms_models import LIVE_STATES, OPEN_STATES, ProcessToken

    live = ProcessToken.objects.filter(
        instance__project=project, instance__state__in=OPEN_STATES, state__in=LIVE_STATES
    )
    # And the steps they planned but haven't reached (keyed by the instance).
    process_tokens = [str(pk) for pk in live.values_list("pk", flat=True)] + [str(i.pk) for i in running]
    return render(
        request,
        "management/project_settings.html",
        {
            "form": form,
            "workflow_form": workflow_form,
            "project": project,
            "tab": "settings",
            "can_manage": can_manage,
            "can_execute_project": can_manage_project(request.user, project, action="execute"),
            "can_assign_members": can_manage_project(request.user, project, action="assign"),
            "can_create_task": project.status not in {"COMPLETED", "CANCELLED"}
            and has_action_capability(
                request.user,
                CapabilityCode.TASKS_MANAGE,
                "create",
                unit_id=str(project.unit_id) if project.unit_id else "",
            ),
            "team_members": project_team(project, request.user),
            # Tasks of running processes are cancelled with them, so they don't block (P1-T6).
            "open_task_count": open_project_tasks(project)
            .filter(Q(source_managed=False) | Q(source_object_id__in=process_tokens))
            .count(),
            "source_task_count": open_project_tasks(project)
            .filter(source_managed=True)
            .exclude(source_object_id__in=process_tokens)
            .count(),
            "running_processes": ", ".join(process_label(instance) for instance in running),
            "member_form": ProjectMemberForm(auto_id="id_project_member_%s"),
            "portfolio_rows": portfolio_rows(project, request.user),
            "portfolio_issues": portfolio_issues(project, request.user),
            "planning_issues": planning_issues(project, request.user),
            "earlier_start_actions": earlier_start_actions(project, request.user),
            "close_issues": project_close_issues(project) if project.status == ProjectStatus.ACTIVE else [],
            "completion_event": project.activities.filter(
                event_type="STATUS_CHANGED", metadata__to=ProjectStatus.COMPLETED
            )
            .select_related("actor")
            .order_by("-created_at")
            .first()
            if project.status == ProjectStatus.COMPLETED
            else None,
            "title": format_lazy(gettext_lazy("Edit {value0}"), value0=f"{project.code}"),
            "eyebrow": gettext("Project"),
            "cancel_url": reverse("management:project-detail", args=[project.pk]),
        },
        status=response_status,
    )


@login_required
@require_POST
def project_request_earlier_start(request: HttpRequest, pk, action_pk) -> HttpResponse:
    from core.forms import person_label

    from .planning import earlier_start_actions, request_earlier_start

    project = get_object_or_404(Project, pk=pk)
    action = next(
        (item for item in earlier_start_actions(project, request.user) if item.pk == action_pk), None
    )
    if action is None:
        raise PermissionDenied
    request_earlier_start(
        actor=request.user, project=project, action=action, reason=request.POST.get("reason", "")
    )
    messages.success(
        request,
        gettext("Earlier start requested from %(person)s.")
        % {"person": person_label(action.plan_revision.plan.cycle.owner)},
    )
    if request.POST.get("return_to") == "detail":
        return redirect("management:project-detail", pk=project.pk)
    return redirect("management:project-edit", pk=project.pk)


@login_required
@require_POST
def project_transition(request: HttpRequest, pk, action: str) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    status_by_action = {
        "activate": ProjectStatus.ACTIVE,
        "pause": ProjectStatus.PAUSED,
        "complete": ProjectStatus.COMPLETED,
        "cancel": ProjectStatus.CANCELLED,
    }
    target = status_by_action.get(action)
    if target is None:
        raise Http404
    try:
        transition_project(
            actor=request.user,
            project=project,
            target_status=target,
            justification=request.POST.get("justification", ""),
            cancel_open_tasks=target == ProjectStatus.CANCELLED
            and request.POST.get("cancel_open_tasks") == "1",
        )
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        messages.success(
            request,
            gettext("Project completed.")
            if target == ProjectStatus.COMPLETED
            else gettext("Status of updated project."),
        )
        if target == ProjectStatus.ACTIVE and not project.schedule_baselines.exists():
            messages.warning(request, gettext(BASELINE_MISSING))
    if request.POST.get("return_to") == "detail":
        return redirect("management:project-detail", pk=project.pk)
    return redirect("management:project-edit", pk=project.pk)


@login_required
@require_POST
def project_member_add(request: HttpRequest, pk) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    form = ProjectMemberForm(request.POST)
    if form.is_valid():
        try:
            add_project_member(actor=request.user, project=project, **form.cleaned_data)
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Participant added."))
    else:
        messages.error(request, gettext("Review the participant's data."))
    return redirect("management:project-edit", pk=project.pk)


@login_required
@require_POST
def project_member_remove(request: HttpRequest, pk, member_pk) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    member = get_object_or_404(project.memberships, pk=member_pk)
    try:
        remove_project_member(actor=request.user, member=member)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        messages.success(request, gettext("Participant removed."))
    return redirect("management:project-edit", pk=project.pk)


@login_required
def task_list(request: HttpRequest) -> HttpResponse:
    # ponytail: remembered per session; move it to the profile if people want it across devices.
    if request.GET.get("view") in {"list", "kanban"}:
        request.session["task_view"] = request.GET["view"]
    board_view = request.GET.get("view", request.session.get("task_view")) == "kanban"
    tasks = Task.objects.filter(structure_type="ACTIVITY")

    tab = personal_task_tab(request.GET)
    if tab == "mine":
        tasks = tasks.filter(assignee=request.user).exclude(origin=TaskOrigin.OPERATION)
    elif tab == "pools":
        tasks = tasks.filter(assignee__isnull=True).exclude(origin=TaskOrigin.OPERATION)
    elif tab == "following":
        tasks = tasks.filter(followers__user=request.user).exclude(origin=TaskOrigin.OPERATION)
    elif tab == "managed":
        tasks = tasks.exclude(origin=TaskOrigin.OPERATION)
    else:
        tasks = tasks.filter(origin=TaskOrigin.OPERATION)

    tasks = apply_active_unit_scope(tasks, request.user)
    # Domain choices and counters cover the whole tab, not the narrowed filter result.
    tab_tasks = tasks

    from work.source_adapters import domain_label

    from .task_filters import filter_tasks

    tasks, selected_filters = filter_tasks(tasks, request.GET, request.user, board_view=board_view)
    query = selected_filters["query"]
    status = selected_filters["status"]
    priority = selected_filters["priority"]
    project_id = selected_filters["project_id"]
    domain = selected_filters["domain"]
    kind = selected_filters["kind"]
    due = selected_filters["due"]
    deadline_filter = selected_filters["deadline_filter"]
    selected_assignee = selected_filters["selected_assignee"]
    advanced_query = selected_filters["advanced_query"]
    query_error = selected_filters["query_error"]
    query_order = selected_filters["query_order"]

    access = {"claimable_only": tab == "pools", "managed_only": tab == "managed"}
    tasks = task_queryset_for_user(request.user, tasks, **access)
    accessible = task_queryset_for_user(request.user, tab_tasks, **access)
    personal_scope = None
    if tab in PERSONAL_TASK_TABS:
        from core.unit_scope import apply_analysis_scope, parse_personal_task_scope

        try:
            personal_scope = parse_personal_task_scope(request.user, request.GET)
        except ValidationError as exc:
            raise BadRequest(gettext("Invalid analysis scope.")) from exc
        tasks = apply_analysis_scope(tasks, personal_scope)
        accessible = apply_analysis_scope(accessible, personal_scope)
    tasks = apply_sort(
        tasks.select_related("project", "assignee", "unit", "required_role", "required_capability").annotate(
            priority_rank=priority_rank(), status_rank=status_rank()
        ),
        request,
        TASK_SORT_FIELDS,
    )
    if query_order:
        tasks = tasks.order_by(*query_order, "pk")
    accessible = accessible.distinct()
    today = timezone.localdate()
    open_tasks = accessible.exclude(status__in=TERMINAL_TASK_STATUSES)
    available_assignees = (
        get_user_model()
        .objects.filter(pk__in=accessible.values("assignee_id"))
        .order_by("first_name", "last_name", "username")
    )
    if selected_assignee:
        selected_assignee = available_assignees.filter(pk=selected_assignee.pk).first()
    personal_units = list(available_management_units(request.user)) if personal_scope else []
    selected_personal_unit = (
        next((unit for unit in personal_units if str(unit.pk) == personal_scope.unit_id), None)
        if personal_scope and personal_scope.unit_id != "all"
        else None
    )
    selected_statuses = filter_values(request.GET, "status", allowed=TaskStatus.values)
    selected_priorities = filter_values(request.GET, "priority", allowed=WorkPriority.values)
    selected_projects = filter_values(request.GET, "project")
    selected_domains = filter_values(request.GET, "domain")
    selected_kinds = filter_values(request.GET, "kind", allowed=TaskKind.values)
    selected_dues = filter_values(request.GET, "due", allowed=("overdue", "soon"))
    selected_deadlines = filter_values(request.GET, "deadline", allowed=("overdue", "soon"))
    selected_assignee_ids = set(filter_values(request.GET, "assignee"))
    selected_assignees = [person for person in available_assignees if str(person.pk) in selected_assignee_ids]
    counters = open_tasks.aggregate(
        open=Count("pk", distinct=True),
        overdue=Count("pk", filter=Q(due_date__lt=today), distinct=True),
        blocked=Count("pk", filter=Q(status=TaskStatus.BLOCKED), distinct=True),
    )
    context = {
        "page": _page(request, tasks.distinct()),
        "selected_tab": tab,
        "personal_scope": personal_scope,
        "personal_units": personal_units,
        "selected_personal_unit": selected_personal_unit,
        "query": query,
        "advanced_query": advanced_query,
        "query_error": query_error,
        "saved_filters": request.user.saved_task_filters.all(),
        "selected_status": status,
        "selected_priority": priority,
        "selected_project": project_id,
        "selected_domain": domain,
        "selected_kind": kind,
        "selected_due": due,
        "selected_deadline": deadline_filter,
        "selected_assignee": selected_assignee,
        "selected_statuses": selected_statuses,
        "selected_priorities": selected_priorities,
        "selected_projects": selected_projects,
        "selected_domains": selected_domains,
        "selected_kinds": selected_kinds,
        "selected_dues": selected_dues,
        "selected_deadlines": selected_deadlines,
        "selected_assignees": selected_assignees,
        "has_active_filters": bool(
            query
            or advanced_query
            or selected_statuses
            or selected_priorities
            or selected_dues
            or selected_deadlines
            or selected_projects
            or selected_domains
            or selected_kinds
            or selected_assignees
            or selected_personal_unit
        ),
        "assignees": available_assignees,
        "statuses": TaskStatus.choices,
        "priorities": WorkPriority.choices,
        "projects": apply_active_unit_scope(
            project_queryset_for_user(request.user, detail=True), request.user
        ),
        "domains": [
            (code, domain_label(code))
            for code in accessible.exclude(domain="")
            .values_list("domain", flat=True)
            .order_by("domain")
            .distinct()
        ],
        "kinds": TaskKind.choices,
        "can_manage_pools": can_configure_pools(request.user),
        "can_manage_task_templates": can_manage_templates(request.user),
        "can_create_task": has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, "create"),
        "can_manage_routines": any(
            has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, action)
            for action in ("create", "update", "execute")
        ),
        "can_export": has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, "export"),
        # Platform tasks belong to who reads jobs, synchronized data or contract imports.
        "show_operation_tab": any(
            has_action_capability(request.user, capability, "read", unit_id="")
            for capability in (
                CapabilityCode.JOBS_VIEW,
                CapabilityCode.SYNCED_DATA_VIEW,
                CapabilityCode.CONTRACT_IMPORT_VIEW,
            )
        ),
        "can_operate_flows": any(
            has_action_capability(request.user, flow_type.operate_capability, "update")
            for flow_type in flow_types().values()
        ),
        "counters": counters,
    }
    context["board_view"] = board_view
    context["task_clear_url"] = (
        f"{reverse('management:task-list')}?{urlencode({'tab': tab, 'view': 'kanban' if board_view else 'list'})}"
    )
    from governance.services.grc_work import waiting_decisions

    # GRC decisions wait in closed pools: every tab points to the lists that gather them.
    context["waiting_decisions"] = waiting_decisions(request.user)
    # The compliance ones due first are named here, so the day's decisions show without leaving Tasks.
    context["urgent_decisions"] = []
    if any(entry["domain"] == "conformidade" for entry in context["waiting_decisions"]):
        from compliance.services.dashboard import decision_sources, tracking_sort_key

        from .decision_links import attach_decision_tasks

        decisions = [
            build(item) for records, _field, build in decision_sources(request.user) for item in records
        ]
        context["related_decision_urls"] = attach_decision_tasks(
            request.user, decisions, context["page"].object_list
        )
        context["urgent_decisions"] = sorted(decisions, key=tracking_sort_key)[:3]
    from core.navigation import can_read_navigation

    context["has_accessible_projects"] = (
        not board_view
        and not context["page"]
        and tab == "mine"
        and can_read_navigation(request.user, "projects")
        and project_queryset_for_user(request.user).exists()
    )
    if tab == "pools":
        context["closed_pool_count"], pools = _closed_pools(request.user)
        context["closed_pools"] = ", ".join(pools)
    if board_view:
        from .board_views import task_columns

        context["columns"] = task_columns(request, tasks)
        for column in context["columns"]:
            for task in column["cards"]:
                task.related_decision_url = context.get("related_decision_urls", {}).get(task.pk, "")
    elif context["page"]:
        from .execution import mark_awaiting_project
        from .permissions import eligible_users

        mark_awaiting_project(context["page"])

        context["bulk_actions"] = TASK_BULK_ACTIONS.items()
        context["bulk_retry"] = request.session.pop("task_bulk_retry", {})
        # Offer people who can work the tasks, not readers who could never start them.
        context["bulk_assignees"] = eligible_users(
            {task.unit_id for task in context["page"] if task.unit_id},
            capability=CapabilityCode.TASKS_MANAGE,
            action="execute",
        )
    from core.module_access import availability_for_request

    context["show_project_column"] = availability_for_request(request).enabled("projects") or (
        not board_view and any(task.project_id for task in context["page"])
    )
    return render(request, "management/task_list.html", context)


def _requirement_label(role, capability) -> str:
    return (role or capability).display_name


def _pool_label(unit, role, capability) -> str:
    """Names a pool the way people refer to it: "unit · requirement"."""
    return f"{unit.code if unit else gettext('All units')} · {_requirement_label(role, capability)}"


def _closed_pools(user) -> tuple[int, list[str]]:
    """Open pool tasks the user qualifies for whose pool no self-claim policy opens: their count and pools."""
    groups = (
        apply_active_unit_scope(
            Task.objects.filter(structure_type="ACTIVITY", assignee__isnull=True),
            user,
        )
        .filter(Q(required_role__isnull=False) | Q(required_capability__isnull=False))
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .exclude(origin=TaskOrigin.OPERATION)
        .exclude(source_key__endswith=":grc-pending")  # decided from the decision lists
        .values("unit_id", "required_role_id", "required_capability_id", "project_id")
        .annotate(total=Count("pk"))
        .order_by()
    )
    count, closed = 0, set()
    for group in groups:
        total = group.pop("total")
        pool = Task(**group)
        if user_meets_task_requirement(user, pool) and not getattr(
            task_pool_policy(pool), "self_claim_enabled", False
        ):
            count += total
            closed.add((group["unit_id"], group["required_role_id"], group["required_capability_id"]))
    units = OrganizationUnit.objects.in_bulk({unit for unit, _, _ in closed} - {None})
    roles = AccessRole.objects.in_bulk({role for _, role, _ in closed} - {None})
    capabilities = Capability.objects.in_bulk({capability for _, _, capability in closed} - {None})
    return count, sorted(
        _pool_label(units.get(unit), roles.get(role), capabilities.get(capability))
        for unit, role, capability in closed
    )


def assignee_options(user, params):
    """The people ``user`` may assign a new task for these choices (unit, required role and capability,
    project); the assignee options page and its API share it. Who may not create tasks is refused."""
    if not has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create"):
        raise PermissionDenied
    projects = project_queryset_for_user(user, participant=True)
    project_id = selected_pk(projects, params.get("project"))
    project = projects.filter(pk=project_id).first()
    raw_unit = (params.get("unit") or "").strip()
    requested_unit = selected_pk(OrganizationUnit.objects.filter(active=True), raw_unit)
    if raw_unit and requested_unit is None:
        return get_user_model().objects.none()
    if requested_unit is not None and not (
        has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create", unit_id=str(requested_unit))
        or (project is not None and project.unit_id == requested_unit)
    ):
        raise PermissionDenied
    if (
        requested_unit is None
        and project is None
        and not has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create", unit_id="")
    ):
        return get_user_model().objects.none()
    return assignee_candidates(
        unit=requested_unit,
        required_role=params.get("required_role"),
        required_capability=params.get("required_capability"),
        project=project,
    )


@login_required
def task_assignee_options(request: HttpRequest) -> HttpResponse:
    """Assignee options for the new-task form after its unit or requirements change."""
    users = assignee_options(request.user, request.GET)
    return render(
        request,
        "management/_assignee_options.html",
        {
            "empty_label": TaskForm.base_fields["assignee"].empty_label,
            "options": [(str(user.pk), picker_label(user)) for user in users],
            "selected": request.GET.get("assignee", ""),
        },
    )


@login_required
def task_create(request: HttpRequest, project_pk=None) -> HttpResponse:
    project = None
    if project_pk:
        project = get_object_or_404(Project, pk=project_pk)
        if not (
            is_project_participant(request.user, project)
            and has_action_capability(
                request.user,
                CapabilityCode.TASKS_MANAGE,
                "create",
                unit_id=str(project.unit_id) if project.unit_id else "",
            )
        ):
            raise PermissionDenied
    elif not has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, "create"):
        raise PermissionDenied
    parent = None
    if project and request.GET.get("parent"):
        try:
            parent_pk = UUID(request.GET["parent"])
        except ValueError as exc:
            raise Http404 from exc
        parent = get_object_or_404(
            task_queryset_for_user(request.user),
            pk=parent_pk,
            project=project,
            structure_type="PACKAGE",
        )
    task_templates = list(TaskTemplate.objects.filter(active=True))
    template = next((item for item in task_templates if str(item.pk) == request.GET.get("template")), None)
    form = TaskForm(
        request.POST or None,
        actor=request.user,
        project=project,
        template=template,
        initial={"parent": parent} if parent else None,
    )
    if not project or parent:
        form.fields["structure_type"].choices = [("ACTIVITY", gettext("Task"))]
        form.fields["structure_type"].initial = "ACTIVITY"
    if parent:
        form.fields["parent"].initial = parent
        form.fields["parent"].disabled = True
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data.copy()
        if project:
            data["project"] = project
        try:
            task = create_task(
                actor=request.user,
                preview_token=request.POST.get("preview_token"),
                template=template,
                **data,
            )
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Task created."))
            return redirect("management:task-detail", pk=task.pk)
    cancel_url = (
        reverse("management:project-detail", args=[project.pk])
        if project
        else reverse("management:task-list")
    )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("New project item") if project and not project.is_agile else gettext("New task"),
            "eyebrow": gettext("Management"),
            "description": (
                gettext("Create a task now; add an owner, hierarchy and dates when needed.")
                if project and project.is_agile
                else gettext("Register a delivery, a work package, a task or a milestone.")
                if project
                else gettext("The task may be personal, distributed or intended for a task pool.")
            ),
            "cancel_url": cancel_url,
            "task_templates": task_templates,
            "selected_template": template,
        },
    )


def task_provenance(user, task):
    """Where the task came from, linked when the reader may open it: its process instance, routine
    occurrence or improvement cycle."""
    from django.utils.formats import date_format

    if task.source_type == ProcessTokenAdapter.source_type:
        from governance.bpms_models import ProcessToken
        from governance.models import ITProcess
        from governance.services.bpmn_ids import display_code
        from governance.services.bpms_engine import can_start_manually

        if task.source_snapshot.get("planned"):  # its token not there yet
            from governance.bpms_models import ProcessInstance

            instance = (
                ProcessInstance.objects.select_related("process", "project")
                .filter(pk=task.source_object_id)
                .first()
            )
        else:
            tokens = ProcessToken.objects.select_related("instance__process", "instance__project")
            instance = getattr(tokens.filter(pk=task.source_object_id).first(), "instance", None)
        if instance is None:
            return None
        process, case = instance.process, instance.title
        label = gettext("Process %(process)s · step %(step)s") % {
            "process": process.name,
            "step": display_code(process, task.source_key.rsplit(":", 1)[-1]),
        }
        # The instance page answers 404 to whoever neither reads the process nor, for a project instance, sees
        # the project, as a performer may not.
        process_readable = scope_queryset(ITProcess.objects.all(), user).filter(pk=process.pk).exists()
        readable = process_readable or bool(
            instance.project_id and can_view_project_detail(user, instance.project)
        )
        return {
            "label": f"{label} · {case}" if case else label,
            "url": task.source_url if readable else "",
            "process_name": process.name,
            "process_url": reverse("management:process-detail", args=[process.pk])
            if process_readable
            else "",
            "instance_title": case
            if process_readable and can_start_manually(user, process)
            else str(instance.pk)[:8],
            "step_code": display_code(process, task.source_key.rsplit(":", 1)[-1]),
        }
    if occurrence := getattr(task, "routine_occurrence", None):
        from .routines import visible_routines

        return {
            "label": gettext("Routine %(routine)s · occurrence of %(date)s")
            % {
                "routine": occurrence.routine.title,
                "date": date_format(occurrence.nominal_date, "SHORT_DATE_FORMAT"),
            },
            "url": reverse("management:routine-detail", args=[occurrence.routine_id])
            if visible_routines(user).filter(pk=occurrence.routine_id).exists()
            else "",
        }
    from governance.services import bpm

    cycle = bpm.visible(user).filter(deliveries__task=task).first()
    if cycle is None:
        return None
    return {
        "label": gettext("Improvement cycle %(cycle)s") % {"cycle": cycle.title},
        "url": reverse("management:bpm-cycle", args=[cycle.pk]),
    }


def process_step_context(task):
    """What a process step asks of whoever completes it: its decision field, and the steps whose performers
    may not complete it; None for other tasks."""
    if task.source_type != ProcessTokenAdapter.source_type:
        return None
    token, node = ProcessTokenAdapter._step(task)
    apart = [token.instance.element_name(ident) for ident in node.get("separate_from") or []] if token else []
    return {
        "decision": node.get("decision"),
        "apart": ", ".join(apart),
        "name": token.instance.process.name if token else "",
    }


@login_required
@vary_on_headers("X-Project-Dialog")
def task_detail(request: HttpRequest, pk) -> HttpResponse:
    from .custom_fields import definitions, missing_required
    from .project_queries import task_structure_label

    task = _task_for_user(request.user, pk)
    task = (
        Task.objects.select_related(
            "project",
            "project__manager",
            "unit",
            "assignee",
            "required_role",
            "required_capability",
            "template",
        )
        .prefetch_related(
            "checklist__completed_by",
            "followers__user",
            "comments__author",
            "comments__attachments",
            "attachments__uploaded_by",
            "activities__actor",
        )
        .get(pk=task.pk)
    )
    structure_label = task_structure_label(
        task,
        activity_ids=set(
            Task.objects.filter(pk=task.parent_id, structure_type="ACTIVITY").values_list("pk", flat=True)
        ),
    )
    from work.execution import mark_awaiting_project, planning_link_required, task_planning_context

    from .flows import completed_flow_next, next_flow_steps, renewal_task_context
    from .project_services import pending_dependencies

    checklist_items = list(task.checklist.all())
    checklist_added = request.session.get("task_checklist_added")
    if checklist_added and checklist_added["task"] == str(task.pk):
        checklist_added = request.session.pop("task_checklist_added")["item"]
    else:
        checklist_added = None
    completion = (
        next(
            (
                event
                for event in reversed(list(task.activities.all()))
                if event.event_type == "STATUS_CHANGED" and event.metadata.get("to") == TaskStatus.DONE
            ),
            None,
        )
        if task.status == TaskStatus.DONE
        else None
    )
    mark_awaiting_project([task])
    link_required = planning_link_required(task)
    contacts = planning_contacts(request.user, {task.unit_id}) if link_required else None
    flow_next_steps = [step for step in next_flow_steps(task) if can_view_task(request.user, step.task)]
    try:
        field_definitions = definitions(task.project, task.template, active=False)
        missing_fields, field_error = missing_required(task), ""
    except ValidationError as exc:  # its project and template define one key
        field_definitions, missing_fields, field_error = [], [], " ".join(exc.messages)
    provenance = task_provenance(request.user, task)
    process_step, decision = process_step_context(task), None
    if process_step:
        decision = process_step["decision"]
    # A process task's source is its instance, which its origin links only for whoever may open it.
    source_url = (
        (provenance or {}).get("url")
        if task.source_type == ProcessTokenAdapter.source_type
        else task.source_url
    )
    context = {
        "task": task,
        "provenance": provenance,
        "renewal_context": renewal_task_context(task, request.user),
        "source_url": source_url,
        "planning_context": task_planning_context(request.user, task),
        "planning_link_required": link_required,
        "planning_contacts": contacts,
        # A cycle manager links the task from here; anyone else is told whom to ask.
        "planning_link_actions": plan_action_links(request.user, {task.unit_id}, task)
        if link_required and contacts is None
        else None,
        "task_structure_label": structure_label,
        "task_completion": completion,
        "first_pending_checklist": next(
            (item for item in checklist_items if not item.completed and not item.not_applicable), None
        ),
        "checklist_done": sum(item.completed for item in checklist_items),
        "checklist_added": checklist_added,
        "checklist_applicable": sum(not item.not_applicable for item in checklist_items),
        "checklist_total": len(checklist_items),
        "checklist_pending": sum(not item.completed and not item.not_applicable for item in checklist_items),
        "completion_gate": completion_readiness(request.user, task)
        if not task.is_terminal and can_execute_task(request.user, task)
        else None,
        "can_manage": can_manage_task(request.user, task),
        "can_assign": can_reassign_task(request.user, task),
        "can_cancel": can_manage_task(request.user, task, action="delete"),
        "can_claim": (can_claim := can_claim_task(request.user, task)),
        # An eligible person who still cannot claim needs to know the pool is closed.
        "pool_closed": (
            pool_closed := not can_claim
            and not task.assignee_id
            and task.status not in TERMINAL_TASK_STATUSES
            and bool(task.required_role_id or task.required_capability_id)
            and user_meets_task_requirement(request.user, task)
            and not getattr(task_pool_policy(task), "self_claim_enabled", False)
        ),
        "pool_label": pool_closed and _pool_label(task.unit, task.required_role, task.required_capability),
        "can_execute": can_execute_task(request.user, task),
        # Starting or finishing would be refused: the reason stands in for the buttons.
        "mitigation_wait": None if task.is_terminal else mitigation_wait(task),
        "completion_note_required": completion_note_required(task),
        "completion_form_offered": completion_form_offered(task),
        "flow_next_steps": flow_next_steps,
        "flow_completed_next": None if flow_next_steps else completed_flow_next(task, request.user),
        "is_following": task.followers.filter(user=request.user).exists(),
        "assignment_form": TaskAssignmentForm(initial={"assignee": task.assignee}, task=task),
        # Only a project task's page lists its moves (_task_transitions.html).
        "transitions": transition_options(request.user, task) if task.project_id else [],
        "pending_predecessors": [
            dep.predecessor
            for dep in pending_dependencies(task)
            if can_view_task(request.user, dep.predecessor)
        ]
        if task.project_id and not task.is_terminal and task.project.status not in TERMINAL_PROJECT_STATUSES
        else [],
        "reason_form": ReasonForm(),
        "checklist_form": ChecklistItemForm(),
        "time_entries": list(task.time_entries.select_related("user")[:20]),
        "logged_hours": task.time_entries.aggregate(total=Sum("hours"))["total"],
        "custom_fields": [
            (item.label, ", ".join(value) if isinstance(value, list) else value, item.key == decision)
            for item in field_definitions
            if (value := task.custom_values.get(item.key)) not in (None, "", []) or item.key == decision
        ],
        "process_step": process_step,
        "missing_fields": missing_fields,
        "field_error": field_error,
        "can_fill_fields": any(item.active for item in field_definitions)
        and can_fill_custom_values(request.user, task),
        # Work driven by its source is done there: hours, checklist and attachments stay off here.
        "can_log_time": not task.completion_managed_by_source and can_log_time(request.user, task),
        "time_entry_form": TimeEntryForm(initial={"spent_on": timezone.localdate()}),
        "comment_form": CommentForm(),
        "attachment_form": AttachmentForm(),
        "can_edit_content": not task.is_terminal
        and has_action_capability(
            request.user,
            CapabilityCode.TASKS_MANAGE,
            "update",
            unit_id=str(task.unit_id or ""),
        )
        and (task.assignee_id == request.user.pk or can_manage_task(request.user, task)),
        "can_create_content": not task.is_terminal
        and not task.completion_managed_by_source
        and has_action_capability(
            request.user,
            CapabilityCode.TASKS_MANAGE,
            "create",
            unit_id=str(task.unit_id or ""),
        )
        and (task.assignee_id == request.user.pk or can_manage_task(request.user, task, action="create")),
        # Checking off and commenting are part of executing the task (work.services._require_task_worker).
        "can_work_checklist": not task.is_terminal and can_execute_task(request.user, task),
        "can_comment": can_execute_task(request.user, task)
        or has_action_capability(
            request.user,
            CapabilityCode.TASKS_MANAGE,
            "create",
            unit_id=str(task.unit_id or ""),
        ),
        # A source task: only to plan the dates its source leaves to the project's manager.
        "can_edit_task": not (task.project_id and task.project.status in TERMINAL_PROJECT_STATUSES)
        and (
            can_plan_source_dates(request.user, task)
            if task.source_managed
            else (not task.is_terminal or task.structure_type == TaskStructure.PACKAGE)
            and (
                has_action_capability(
                    request.user,
                    CapabilityCode.TASKS_MANAGE,
                    "update",
                    unit_id=str(task.unit_id or ""),
                )
                and (
                    task.project_id is None
                    and task.created_by_id == request.user.pk
                    and task.assignee_id == request.user.pk
                )
                or can_manage_task(request.user, task)
            )
        ),
    }
    project_start = next(
        (
            option
            for option in context["transitions"]
            if option["target_status"] == TaskStatus.IN_PROGRESS and option["allowed"]
        ),
        None,
    )
    project_done = next(
        (
            option
            for option in context["transitions"]
            if option["target_status"] == TaskStatus.DONE and option["allowed"]
        ),
        None,
    )
    gate = context["completion_gate"]
    context["project_start"] = project_start
    context["project_done"] = project_done if not gate or gate["allowed"] else None
    context["checklist_blocks_completion"] = bool(
        gate and gate["reason"] == gettext("Complete all items in the checklist.")
    )
    context["project_transitions_secondary"] = (
        [
            option
            for option in context["transitions"]
            if option is not project_start
            and option is not context["project_done"]
            and not (option["target_status"] == TaskStatus.DONE and gate and not gate["allowed"])
        ]
        if context["can_manage"] or context["can_execute"] or context["can_cancel"]
        else []
    )
    context["start_label"] = (
        gettext("Start work")
        if not task.source_managed and task.status == TaskStatus.TODO
        else gettext("Start/resume")
    )
    if task.is_terminal:
        next_label = task.get_status_display()
    elif task.completion_managed_by_source:
        next_label = gettext("Open at source")
    elif context["can_claim"]:
        next_label = gettext("Claim task")
    elif task.status == TaskStatus.TODO and (project_start or not task.project_id):
        next_label = context["start_label"]
    elif gate and not gate["allowed"]:
        next_label = gettext("Review the completion requirements")
    else:
        next_label = gettext("Complete task")
    context["task_next_action"] = {
        "action": next_label,
        "action_url": source_url if task.completion_managed_by_source else "",
        "can_act": task.is_terminal or context["can_execute"] or context["can_claim"],
        "responsible": (task.assignee.get_full_name() or task.assignee.username)
        if task.assignee_id and not task.is_terminal
        else "",
        "deadline": task.deadline if not task.is_terminal else None,
    }
    for attachment in task.attachments.all():
        attachment.can_remove = bool(
            not task.is_terminal
            and has_action_capability(
                request.user,
                CapabilityCode.TASKS_MANAGE,
                "delete",
                unit_id=str(task.unit_id or ""),
            )
            and (attachment.uploaded_by_id == request.user.pk or context["can_cancel"])
        )
    context["task_level_attachments"] = [
        attachment
        for attachment in task.attachments.all()
        if attachment.comment_id is None and attachment.available
    ]
    context["has_sidebar_actions"] = bool(
        (task.project_id and context["project_transitions_secondary"])
        or (
            not task.project_id
            and context["can_execute"]
            and not task.is_terminal
            and (
                task.status == TaskStatus.IN_PROGRESS
                or task.status != TaskStatus.BLOCKED
                or bool(task.required_role_id or task.required_capability_id)
            )
        )
        or (context["can_assign"] and not task.is_terminal)
        or (
            not task.project_id and context["can_cancel"] and not task.is_terminal and not task.source_managed
        )
        or (not task.project_id and context["can_manage"] and task.is_terminal and not task.source_managed)
    )
    # Reading the source is enough, including after completion. Only the target needs
    # attachment permission: the copy leaves the source and its evidence untouched.
    context["share_target_tasks"] = (
        [
            candidate
            for candidate in task_queryset_for_user(request.user)
            .exclude(pk=task.pk)
            .exclude(status__in=TERMINAL_TASK_STATUSES)
            .order_by("-updated_at")[:100]
            if can_manage_task(request.user, candidate, action="create")
        ][:20]
        if any(attachment.available for attachment in task.attachments.all())
        else []
    )
    for comment in task.comments.all():
        comment.can_attach = bool(
            not task.is_terminal
            and not task.completion_managed_by_source
            and has_action_capability(
                request.user,
                CapabilityCode.TASKS_MANAGE,
                "create",
                unit_id=str(task.unit_id or ""),
            )
            and (
                comment.author_id == request.user.pk
                or task.assignee_id == request.user.pk
                or can_manage_task(request.user, task, action="create")
            )
        )
        for attachment in comment.attachments.all():
            attachment.can_remove = bool(
                not task.is_terminal
                and has_action_capability(
                    request.user,
                    CapabilityCode.TASKS_MANAGE,
                    "delete",
                    unit_id=str(task.unit_id or ""),
                )
                and (attachment.uploaded_by_id == request.user.pk or context["can_cancel"])
            )
    if request.headers.get("X-Project-Dialog") == "1":
        context["task_dialog_base"] = "management/_task_dialog_base.html"
    return render(request, "management/task_detail.html", context)


@login_required
@vary_on_headers("X-Project-Dialog")
def task_edit(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    self_owned = bool(
        task.project_id is None
        and task.created_by_id == request.user.pk
        and task.assignee_id == request.user.pk
    )
    # A source task: only the fields its source leaves to the project's manager (a process step's dates).
    planned_here = source_editable_fields(task) if can_plan_source_dates(request.user, task) else set()
    if task.source_managed:
        if not planned_here:
            raise PermissionDenied
    elif not has_action_capability(
        request.user,
        CapabilityCode.TASKS_MANAGE,
        "update",
        unit_id=str(task.unit_id or ""),
    ) or (not self_owned and not can_manage_task(request.user, task)):
        raise PermissionDenied
    if task.source_managed:
        form = TaskDatesForm(request.POST or None, instance=task)
    else:
        form = TaskForm(request.POST or None, instance=task, actor=request.user)
        for field in ("assignee", "required_role", "required_capability"):
            form.fields[field].disabled = True
    if request.method == "POST" and form.is_valid():
        data = {
            key: value
            for key, value in form.cleaned_data.items()
            if key not in {"assignee", "required_role", "required_capability"} and key in form.changed_data
        }
        if any(name in form.changed_data for name in form.custom_field_names):
            data["custom_values"] = form.cleaned_data["custom_values"]
        if task.source_managed and not data and not request.POST.get("preview_token"):
            messages.success(request, gettext("Task updated."))
            return redirect("management:task-detail", pk=task.pk)
        try:
            task = update_task(
                actor=request.user, task=task, preview_token=request.POST.get("preview_token"), **data
            )
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Task updated."))
            return redirect("management:task-detail", pk=task.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "task_dialog_base": (
                "management/_task_dialog_base.html"
                if request.headers.get("X-Project-Dialog") == "1"
                else "management/base.html"
            ),
            "title": gettext_lazy("Edit task"),
            "eyebrow": gettext("Management"),
            "cancel_url": reverse("management:task-detail", args=[task.pk]),
        },
    )


def can_fill_custom_values(user, task) -> bool:
    """Whoever carries out or manages an open task fills its custom fields, even when a module owns it."""
    return not task.is_terminal and (can_execute_task(user, task) or can_manage_task(user, task))


@login_required
def task_fields_edit(request: HttpRequest, pk) -> HttpResponse:
    from .custom_fields import definitions

    task = _task_for_user(request.user, pk)
    if not can_fill_custom_values(request.user, task):
        raise PermissionDenied
    try:
        every = definitions(task.project, task.template)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:task-detail", pk=task.pk)
    form = CustomValuesForm(request.POST or None, definitions=every, stored=task.custom_values)
    if request.method == "POST" and form.is_valid():
        try:
            update_task(actor=request.user, task=task, custom_values=form.cleaned_data["custom_values"])
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Custom fields saved."))
            return redirect("management:task-detail", pk=task.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Custom fields"),
            "eyebrow": task.title_text,
            "cancel_url": reverse("management:task-detail", args=[task.pk]),
        },
    )


@login_required
@require_POST
def task_transition(request: HttpRequest, pk, action: str) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    evidence = request.FILES.get("evidence") if action == "done" else None
    attachment = None
    try:
        with transaction.atomic():
            # The evidence goes in first: a finished task's attachments are immutable.
            if evidence:
                attachment = add_attachment(actor=request.user, task=task, upload=evidence)
            changed = transition_task(
                actor=request.user,
                task=task,
                action="" if action == "transition" else action,
                target_status=request.POST.get("target_status") or None,
                justification=request.POST.get("justification", ""),
            )
    except Exception as exc:
        if attachment:
            # The rollback drops the row, whatever refused the finish; delete the stored file too.
            attachment.file.storage.delete(attachment.file.name)
        if not isinstance(exc, ValidationError):
            raise
        messages.error(request, _validation_text(exc))
    else:
        # One message: a success beside warnings reads as if the warnings had blocked it (PLAN2-06).
        if warnings := getattr(changed, "transition_warnings", []):
            label = (
                ngettext("Completed with a warning:", "Completed with warnings:", len(warnings))
                if changed.status == TaskStatus.DONE
                else gettext("Task status updated, with warnings:")
            )
            messages.warning(request, " ".join([label, *warnings]))
        elif changed.status == TaskStatus.IN_PROGRESS and changed.status != task.status:
            messages.success(request, gettext("Work started."))
        else:
            messages.success(request, gettext("Task status updated."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_claim(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    try:
        claim_task(actor=request.user, task=task)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        messages.success(request, gettext("Task claimed."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_assign(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = TaskAssignmentForm(request.POST, task=task)
    if form.is_valid():
        try:
            assign_task(
                actor=request.user,
                task=task,
                assignee=form.cleaned_data["assignee"],
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Responsible updated."))
    else:
        messages.error(request, gettext("Select a valid owner and state the reason."))
    return redirect("management:task-detail", pk=task.pk)


TASK_BULK_ACTIONS = {
    "claim": gettext_lazy("Claim"),
    "assign": gettext_lazy("Assign to"),
    "complete": pgettext_lazy("action", "Complete"),
    "cancel": gettext_lazy("Cancel"),
}


@login_required
@require_POST
def task_bulk(request: HttpRequest) -> HttpResponse:
    from core.bulk import report_bulk, return_url, run_bulk, selected_ids

    from .permissions import task_assignee_queryset

    target = return_url(request, "management:task-list")
    action = request.POST.get("action", "")
    if action not in TASK_BULK_ACTIONS:
        raise BadRequest(gettext("Invalid bulk action."))
    ids = selected_ids(request)
    if not ids:
        messages.error(request, gettext("Select at least one task."))
        return redirect(target)
    reason = request.POST.get("justification", "").strip()
    assignee_id = request.POST.get("assignee", "").strip()

    def retry(message):
        messages.error(request, message)
        # The list restores the selection, action, person and reason so only the missing part is added.
        request.session["task_bulk_retry"] = {
            "ids": [str(pk) for pk in ids],
            "action": action,
            "assignee": assignee_id,
            "justification": reason,
        }
        return redirect(target)

    if action in {"assign", "cancel"} and len(reason) < 3:
        return retry(gettext("State the reason for this bulk action."))
    assignee = None
    if action == "assign":
        assignee_pk = bounded_pk(assignee_id)
        assignee = (
            get_user_model().objects.filter(pk=assignee_pk, is_active=True).first()
            if assignee_pk is not None
            else None
        )
        if assignee is None:
            return retry(gettext("Select the person responsible."))
    tasks = {
        task.pk: task
        for task in Task.objects.select_related("project", "required_role", "required_capability").filter(
            pk__in=ids
        )
    }
    # Rows the viewer may not see are refused without revealing their titles.
    visible = [tasks[pk] for pk in ids if pk in tasks and can_view_task(request.user, tasks[pk])]
    hidden = len(ids) - len(visible)

    def apply(task):
        if action == "claim":
            claim_task(actor=request.user, task=task)
        elif action == "assign":
            if not can_reassign_task(request.user, task):
                raise PermissionDenied(gettext("You can't assign this task."))
            if not task_assignee_queryset(task).filter(pk=assignee.pk).exists():
                raise ValidationError(gettext("This person can't be assigned to this task."))
            assign_task(actor=request.user, task=task, assignee=assignee, reason=reason)
        else:
            transition_task(
                actor=request.user,
                task=task,
                target_status=TaskStatus.DONE if action == "complete" else TaskStatus.CANCELLED,
                justification=reason,
            )

    outcome = run_bulk(visible, apply)
    report_bulk(request, outcome, label=lambda task: task.display_title)
    if hidden:
        messages.error(
            request,
            ngettext(
                "%(count)s selected task is no longer available to you.",
                "%(count)s selected tasks are no longer available to you.",
                hidden,
            )
            % {"count": hidden},
        )
    return redirect(target)


@login_required
@require_POST
def task_log_time(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = TimeEntryForm(request.POST)
    if form.is_valid():
        try:
            log_time(actor=request.user, task=task, **form.cleaned_data)
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, _validation_text(exc) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, gettext("Time logged."))
    else:
        messages.error(request, gettext("Review the date and hours."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_return(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = ReasonForm(request.POST)
    if form.is_valid():
        try:
            return_task_to_pool(
                actor=request.user,
                task=task,
                justification=form.cleaned_data["justification"],
            )
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Task returned to the pool."))
    else:
        messages.error(request, gettext("Please state the justification for the return."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_follow(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    enabled = request.POST.get("enabled", "1") == "1"
    follow_task(actor=request.user, task=task, enabled=enabled)
    messages.success(request, gettext("Monitoring updated."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_comment(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = CommentForm(request.POST)
    if form.is_valid():
        try:
            comment = add_comment(actor=request.user, task=task, body=form.cleaned_data["body"])
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Comment added."))
            if comment.unnotified_mentions:
                messages.warning(
                    request,
                    gettext("Not notified (unknown user or no access to this task): %(names)s")
                    % {"names": ", ".join(f"@{name}" for name in comment.unnotified_mentions)},
                )
    else:
        messages.error(request, gettext("Write a comment."))
    if request.headers.get("X-Project-Dialog") == "1":
        return redirect("management:task-detail", pk=task.pk)
    return redirect(f"{reverse('management:task-detail', args=[task.pk])}#content")


@login_required
@require_POST
def task_checklist_add(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = ChecklistItemForm(request.POST)
    if form.is_valid():
        try:
            item = add_checklist_item(actor=request.user, task=task, title=form.cleaned_data["title"])
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            request.session["task_checklist_added"] = {"task": str(task.pk), "item": str(item.pk)}
            return redirect(
                reverse("management:task-detail", args=[task.pk], fragment=f"checklist-{item.pk}")
            )
    else:
        messages.error(request, gettext("Enter a valid title for the item."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_checklist_toggle(request: HttpRequest, pk, item_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    item = get_object_or_404(TaskChecklistItem, pk=item_pk, task=task)
    try:
        toggle_checklist_item(actor=request.user, item=item)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    return redirect(reverse("management:task-detail", args=[task.pk], fragment=f"checklist-{item.pk}"))


@login_required
@require_POST
def task_checklist_edit(request: HttpRequest, pk, item_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    item = get_object_or_404(TaskChecklistItem, pk=item_pk, task=task)
    form = ChecklistItemForm(request.POST)
    if form.is_valid():
        try:
            edit_checklist_item(actor=request.user, item=item, title=form.cleaned_data["title"])
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Item updated."))
    else:
        messages.error(request, gettext("Enter a valid title for the item."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_checklist_remove(request: HttpRequest, pk, item_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    item = get_object_or_404(TaskChecklistItem, pk=item_pk, task=task)
    try:
        remove_checklist_item(actor=request.user, item=item)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        messages.success(request, gettext("Item removed."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_checklist_move(request: HttpRequest, pk, item_pk, direction) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    item = get_object_or_404(TaskChecklistItem, pk=item_pk, task=task)
    try:
        move_checklist_item(actor=request.user, item=item, direction=direction)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_checklist_not_applicable(request: HttpRequest, pk, item_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    item = get_object_or_404(TaskChecklistItem, pk=item_pk, task=task)
    if request.POST.get("restore") == "1":
        try:
            set_checklist_item_not_applicable(actor=request.user, item=item, not_applicable=False)
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        return redirect("management:task-detail", pk=task.pk)
    form = ChecklistNotApplicableForm(request.POST)
    if form.is_valid():
        try:
            set_checklist_item_not_applicable(
                actor=request.user,
                item=item,
                not_applicable=True,
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
    else:
        messages.error(request, gettext("Explain why the item does not apply."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
@require_POST
def task_attachment_add(request: HttpRequest, pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    form = AttachmentForm(request.POST, request.FILES)
    if form.is_valid():
        comment = None
        if request.POST.get("comment"):
            try:
                comment_id = UUID(request.POST["comment"])
            except ValueError as exc:
                raise BadRequest(gettext("Invalid comment.")) from exc
            comment = get_object_or_404(
                TaskComment,
                pk=comment_id,
                task=task,
            )
        try:
            add_attachment(
                actor=request.user,
                task=task,
                upload=form.cleaned_data["file"],
                comment=comment,
            )
        except ValidationError as exc:
            messages.error(request, _validation_text(exc))
        else:
            messages.success(request, gettext("Attachment added."))
    else:
        messages.error(request, gettext("Select a valid file."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
def task_attachment_download(request: HttpRequest, pk, attachment_pk) -> HttpResponse:
    # Reading task evidence follows the task's object and unit access rules.
    # Export is a separate capability for exporting task collections.
    task = _task_for_user(request.user, pk)
    attachment = get_object_or_404(TaskAttachment, pk=attachment_pk, task=task, removed_at__isnull=True)
    if not attachment.file:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="work.taskattachment",
        object_id=str(attachment.pk),
        actor=request.user,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        metadata={"task_id": str(task.pk), "sha256": attachment.sha256},
    )
    from core.media_response import serve_private_file

    return serve_private_file(
        request,
        attachment.file,
        filename=attachment.original_name,
        content_type="application/octet-stream",
    )


@login_required
@require_POST
def task_attachment_share(request: HttpRequest, pk, attachment_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    attachment = get_object_or_404(TaskAttachment, pk=attachment_pk, task=task, removed_at__isnull=True)
    try:
        target_id = UUID(request.POST.get("target_task", ""))
    except ValueError as exc:
        raise BadRequest(gettext("Invalid target task.")) from exc
    # An unknown or unreadable target is answered the same way, without revealing it exists.
    target = task_queryset_for_user(request.user).filter(pk=target_id).first()
    if target is None:
        raise PermissionDenied(gettext("You do not have access to the target task."))
    try:
        share_attachment(actor=request.user, attachment=attachment, target_task=target)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
        return redirect("management:task-detail", pk=task.pk)
    messages.success(request, gettext("Evidence shared with the selected task."))
    return redirect("management:task-detail", pk=target.pk)


@login_required
@require_POST
def task_attachment_remove(request: HttpRequest, pk, attachment_pk) -> HttpResponse:
    task = _task_for_user(request.user, pk)
    attachment = get_object_or_404(TaskAttachment, pk=attachment_pk, task=task)
    try:
        remove_attachment(actor=request.user, attachment=attachment)
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        messages.success(request, gettext("Annex withdrawn."))
    return redirect("management:task-detail", pk=task.pk)


@login_required
def pool_policy_list(request: HttpRequest) -> HttpResponse:
    if not can_configure_pools(request.user):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()
    claim = request.GET.get("claim", "").strip()
    policies = TaskPoolPolicy.objects.select_related(
        "unit", "required_role", "required_capability", "configured_by"
    )
    allowed_ids = [
        policy.pk
        for policy in policies
        if can_configure_pools(request.user, str(policy.unit_id) if policy.unit_id else "")
    ]
    policies = apply_active_unit_scope(policies.filter(pk__in=allowed_ids), request.user)
    if query:
        policies = policies.filter(
            Q(unit__code__icontains=query)
            | Q(required_role__name__icontains=query)
            | Q(required_capability__name__icontains=query)
        )
    claim_values = filter_values(request.GET, "claim", allowed=("open", "closed"))
    if claim_values:
        policies = policies.filter(self_claim_enabled__in=[value == "open" for value in claim_values])
    claim = claim_values[-1] if claim_values else ""
    return render(
        request,
        "management/pool_policy_list.html",
        {
            "page": _page(request, policies),
            "query": query,
            "selected_claim": claim,
            "unconfigured_pools": _unconfigured_pools(request.user),
        },
    )


def _unconfigured_pools(user) -> list[dict]:
    """Open unassigned module tasks, by unit and requirement, whose pool no policy has opened yet."""
    policies = {
        (unit, role, capability): (pk, open_)
        for pk, unit, role, capability, open_ in TaskPoolPolicy.objects.values_list(
            "pk", "unit_id", "required_role_id", "required_capability_id", "self_claim_enabled"
        )
    }

    def pool_key(group):
        return group["unit_id"], group["required_role_id"], group["required_capability_id"]

    tasks = Task.objects.filter(source_managed=True, origin=TaskOrigin.MODULE, assignee__isnull=True)
    groups = (
        apply_active_unit_scope(tasks, user)
        .filter(Q(required_role__isnull=False) | Q(required_capability__isnull=False))
        .exclude(status__in=TERMINAL_TASK_STATUSES)
        .values("unit_id", "unit__code", "required_role_id", "required_capability_id")
        .annotate(total=Count("pk"))
        .order_by("required_capability_id", "required_role_id", "unit__code")
    )
    # A policy that keeps self-claim off leaves the pool closed: its row stays, to be edited.
    groups = [
        group
        for group in groups
        if not policies.get(pool_key(group), (None, False))[1]
        and can_configure_pools(user, str(group["unit_id"] or ""))
    ]
    roles = AccessRole.objects.in_bulk({group["required_role_id"] for group in groups} - {None})
    capabilities = Capability.objects.in_bulk({group["required_capability_id"] for group in groups} - {None})
    pools = []
    for group in groups:
        prefill = {"unit": group["unit_id"] or ""}
        role = roles.get(group["required_role_id"])
        capability = capabilities.get(group["required_capability_id"])
        if role:
            prefill["required_role"] = role.pk
        else:
            prefill["required_capability"] = capability.pk
        policy = policies.get(pool_key(group))
        pools.append(
            {
                "requirement": _requirement_label(role, capability),
                "unit": group["unit__code"],
                "total": group["total"],
                "create_url": f"{reverse('management:pool-policy-create')}?{urlencode(prefill)}",
                "edit_url": reverse("management:pool-policy-edit", args=[policy[0]]) if policy else "",
            }
        )
    return pools


@login_required
def pool_policy_edit(request: HttpRequest, pk=None) -> HttpResponse:
    policy = get_object_or_404(TaskPoolPolicy, pk=pk) if pk else None
    if not can_configure_pools(
        request.user, (str(policy.unit_id) if policy.unit_id else "") if policy else None
    ):
        raise PermissionDenied
    # The waiting-pools notice links here with the unit and requirement to cover: it exists to open the pool.
    initial = (
        {}
        if policy
        else {
            field: request.GET[field]
            for field in ("unit", "required_role", "required_capability")
            if request.GET.get(field)
        }
    )
    if initial:
        initial["self_claim_enabled"] = True
    form = TaskPoolPolicyForm(request.POST or None, instance=policy, actor=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            policy = configure_pool_policy(actor=request.user, **form.cleaned_data)
        except (ValidationError, PermissionDenied) as exc:
            _add_form_error(form, exc if isinstance(exc, ValidationError) else ValidationError(str(exc)))
        else:
            messages.success(request, gettext("Task pool policy saved."))
            return redirect("management:pool-policy-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Task pool policy"),
            "eyebrow": gettext("Tasks"),
            "cancel_url": reverse("management:pool-policy-list"),
        },
    )


@login_required
def task_template_list(request: HttpRequest) -> HttpResponse:
    if not can_manage_templates(request.user):
        raise PermissionDenied
    active = request.GET.get("active", "")

    def count(model):
        # One subquery each: joining both relations would multiply fields by tasks.
        rows = model.objects.filter(template=OuterRef("pk")).order_by().values("template")
        return Coalesce(Subquery(rows.annotate(n=Count("pk")).values("n")), 0)

    templates = TaskTemplate.objects.annotate(
        field_count=count(TaskFieldDefinition), task_count=count(Task)
    ).order_by("name", "pk")

    templates = filter_field(
        templates, request.GET, "active", "active", default=active, allowed=("0", "1"), true_value="1"
    )
    return render(
        request,
        "management/task_template_list.html",
        {"page": _page(request, templates), "selected_active": active},
    )


@login_required
def task_template_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if not can_manage_templates(request.user):
        raise PermissionDenied
    template = get_object_or_404(TaskTemplate, pk=pk) if pk else TaskTemplate()
    form = TaskTemplateForm(request.POST or None, instance=template)
    formset = TaskTemplateFieldFormSet(request.POST or None, instance=template, prefix="fields")
    # Both validated, so every error shows at once.
    if request.method == "POST" and all([form.is_valid(), formset.is_valid()]):
        fields = [
            item.save(commit=False) for item in formset.forms if item.has_changed() and item.cleaned_data
        ]
        try:
            template = save_template(actor=request.user, template=form.save(commit=False), fields=fields)
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Task template saved."))
            return redirect("management:task-template-list")
    return render(
        request,
        "management/task_template_form.html",
        {
            "form": form,
            "formset": formset,
            "title": gettext("Edit task template") if pk else gettext("New task template"),
            "cancel_url": reverse("management:task-template-list"),
        },
    )


@login_required
def project_template_list(request: HttpRequest) -> HttpResponse:
    if not project_templates.can_manage_templates(request.user):
        raise PermissionDenied
    active = request.GET.get("active", "")

    def count(model, field="template"):
        # One subquery each: joining both relations would multiply items by projects.
        rows = model.objects.filter(**{field: OuterRef("pk")}).order_by().values(field)
        return Coalesce(Subquery(rows.annotate(n=Count("pk")).values("n")), 0)

    templates = ProjectTemplate.objects.annotate(
        item_count=count(ProjectTemplateItem), project_count=count(Project)
    ).order_by("name", "pk")

    templates = filter_field(
        templates, request.GET, "active", "active", default=active, allowed=("0", "1"), true_value="1"
    )
    return render(
        request,
        "management/project_template_list.html",
        {"page": _page(request, templates), "selected_active": active},
    )


@login_required
def project_template_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if not project_templates.can_manage_templates(request.user):
        raise PermissionDenied
    template = get_object_or_404(ProjectTemplate, pk=pk) if pk else ProjectTemplate()
    data = request.POST or None
    form = ProjectTemplateForm(data, instance=template)
    initial = {} if template._state.adding else project_templates.rows_of(template)
    formsets = {
        name: formset(data, prefix=name, initial=initial.get(name))
        for name, formset in (
            ("items", ProjectTemplateItemFormSet),
            ("stakeholders", ProjectTemplateStakeholderFormSet),
            ("risks", ProjectTemplateRiskFormSet),
            ("costs", ProjectTemplateCostFormSet),
        )
    }
    # All validated, so every error shows at once.
    if request.method == "POST" and all([form.is_valid(), *(item.is_valid() for item in formsets.values())]):
        try:
            template = project_templates.save_template(
                actor=request.user,
                template=form.save(commit=False),
                **{name: template_rows(formset) for name, formset in formsets.items()},
            )
        except ValidationError as exc:
            _add_form_error(form, exc)
        else:
            messages.success(request, gettext("Project template saved."))
            return redirect("management:project-template-list")
    return render(
        request,
        "management/project_template_form.html",
        {
            "form": form,
            "formsets": formsets,
            # A list: in templates, formsets.items would be the "items" formset.
            "formset_list": list(formsets.items()),
            "title": gettext("Edit project template") if pk else gettext("New project template"),
            "cancel_url": reverse("management:project-template-list"),
        },
    )


@login_required
@require_POST
def project_save_as_template(request: HttpRequest, pk) -> HttpResponse:
    project = get_object_or_404(Project, pk=pk)
    try:
        template = project_templates.template_from_project(actor=request.user, project=project)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:project-detail", pk=project.pk)
    messages.success(
        request, gettext("Template created from the project. Review it and activate it to offer it.")
    )
    return redirect("management:project-template-edit", pk=template.pk)


@login_required
def planning_action_projects(request, pk):
    from governance.services.planning_workspace import cycle_url, managers
    from work.planning import action_for_user, eligible_projects, link_project, project_references
    from work.project_configuration import planning_contacts

    action = action_for_user(request.user, pk)
    cycle = action.plan_revision.plan.cycle
    editable = managers(request.user, cycle) and action.plan_revision.state in {
        "DRAFT",
        "RETURNED",
        "APPROVED",
    }

    kind = request.POST.get("kind", "projects")
    removing_project = (
        request.method == "POST" and kind == "projects" and request.POST.get("operation") == "remove"
    )

    class LinkForm(forms.Form):
        project = forms.ModelChoiceField(
            label=gettext("Project"),
            queryset=project_references(action, request.user)
            if removing_project
            else eligible_projects(action, request.user),
            widget=forms.Select(attrs={"class": "ui-select"}),
        )

    from core.module_access import current_availability
    from work.execution import (
        drifted_task_ids,
        eligible_targets,
        execution_summary,
        link_execution,
        linked_targets,
        offered_rows,
        window_reason,
    )
    from work.execution_forms import ActivityChoiceField, ActivitySelect, activity_origin

    class ExecutionForm(forms.Form):
        target = forms.ModelChoiceField(queryset=None, widget=forms.Select(attrs={"class": "ui-select"}))

    form = LinkForm(request.POST if request.method == "POST" and kind == "projects" else None)
    if request.method == "POST" and kind == "projects" and form.is_valid():
        try:
            link_project(
                actor=request.user,
                action=action,
                project=form.cleaned_data["project"],
                remove=removing_project,
            )
        except ValidationError as exc:
            form.add_error(None, _validation_text(exc))
        else:
            messages.success(request, gettext("Execution links updated."))
            return redirect("management:planning-action-projects", pk=action.pk)
    if removing_project:
        form.fields["project"].queryset = eligible_projects(action, request.user)
    execution_forms = {}
    available_targets = {}
    for execution_kind, label in (("tasks", gettext("Activity")), ("routines", gettext("Routine"))):
        item_form = ExecutionForm(
            request.POST if request.method == "POST" and kind == execution_kind else None,
            auto_id=f"id_{execution_kind}_%s",
            # The planning gate's "Link to a plan action" arrives with its task chosen.
            initial={"target": request.GET.get("task")} if execution_kind == "tasks" else None,
        )
        if execution_kind == "tasks":
            # Swapped before validation: an invalid form re-renders the bound field it validated.
            item_form.fields["target"] = ActivityChoiceField(
                queryset=None, widget=ActivitySelect(attrs={"class": "ui-select"})
            )
        available_targets[execution_kind] = eligible_targets(request.user, action, execution_kind)
        if request.method == "POST" and kind == execution_kind and request.POST.get("operation") == "remove":
            item_form.fields["target"].queryset = linked_targets(request.user, action, execution_kind)
        else:
            item_form.fields["target"].queryset = available_targets[execution_kind]
        item_form.fields["target"].label = label
        item_form.fields["target"].widget.attrs["data-searchable"] = "true"
        execution_forms[execution_kind] = item_form
    if request.method == "POST" and kind in execution_forms and execution_forms[kind].is_valid():
        try:
            link_execution(
                actor=request.user,
                action=action,
                target=execution_forms[kind].cleaned_data["target"],
                kind=kind,
                remove=request.POST.get("operation") == "remove",
            )
        except ValidationError as exc:
            execution_forms[kind].add_error(None, _validation_text(exc))
        else:
            target = execution_forms[kind].cleaned_data["target"]
            back = getattr(target, "source_url", "") if request.POST.get("operation") != "remove" else ""
            # A module's activity (a change...) linked from its planning gate: the way back (R4-XCUT-08).
            messages.success(
                request,
                format_html(
                    gettext('Execution links updated. <a href="{url}">Back to {record}</a>'),
                    url=back,
                    record=target.title,
                )
                if back.startswith("/") and not back.startswith("//")
                else gettext("Execution links updated."),
            )
            # Linking ahead of time is legitimate: the page it returns to says that starting must wait.
            return redirect("management:planning-action-projects", pk=action.pk)
    # The pickers (and reuse buttons) offer only what a link would add; posting also accepts tasks
    # already linked, so picking one again re-confirms its scope.
    for execution_kind, item_form in execution_forms.items():
        item_form.fields["target"].queryset = available_targets[execution_kind].exclude(
            planning_action_links__action=action
        )
        if execution_kind == "tasks":
            field = item_form.fields["target"]
            field.queryset = field.queryset.select_related("assignee")
            item_form.activity_origins = sorted(
                {activity_origin(task) for task in field.queryset}, key=lambda item: item[1]
            )
    # "Reuse link" offers only what this action does not execute yet.
    predecessors = (
        project_references(action.predecessor_action, request.user).exclude(
            planning_action_links__action=action
        )
        if action.predecessor_action_id
        else []
    )
    project_create_capabilities = action_capability_candidates(
        CapabilityCode.PROJECTS_MANAGE,
        "create",
    )
    execution = execution_summary(request.user, action)
    # Only rows the link would accept (open, in scope) can be re-confirmed; the rest keep "Unlink".
    drifted = drifted_task_ids(action, available_targets["tasks"].values("pk")) if editable else set()
    for item in execution["tasks"]:
        item["status_label"] = TaskStatus(item["status"]).label
        item["drifted"] = item["id"] in drifted
    predecessor_execution = None
    if action.predecessor_action_id:
        try:
            predecessor_execution = execution_summary(request.user, action.predecessor_action)
        except (PermissionDenied, Http404):
            pass
    if predecessor_execution:
        for execution_kind in ("tasks", "routines"):
            predecessor_execution[execution_kind] = offered_rows(
                predecessor_execution[execution_kind],
                execution_forms[execution_kind].fields["target"].queryset,
            )
    return render(
        request,
        "management/planning_action_projects.html",
        {
            "action": action,
            "projects": project_references(action, request.user),
            "predecessor_projects": predecessors,
            "execution": execution,
            "execution_activities": [item for item in execution["tasks"] if item["kind"] == "EXECUTION"],
            "execution_context": [item for item in execution["tasks"] if item["kind"] == "CONTEXT"],
            "show_projects": current_availability().enabled("projects"),
            "show_tasks": current_availability().enabled("tasks"),
            "task_form": execution_forms["tasks"],
            "routine_form": execution_forms["routines"],
            "predecessor_execution": predecessor_execution,
            "form": form,
            "editable": editable,
            "execution_window_notice": window_reason(action),
            # Who links instead, for a reader of a linkable revision (the action owner among them).
            "link_contacts": None
            if editable or action.plan_revision.state not in {"DRAFT", "RETURNED", "APPROVED"}
            else planning_contacts(request.user, set(), [cycle]),
            "can_create": editable
            and (
                globally_scoped(request.user, project_create_capabilities)
                or bool(permitted_unit_ids(request.user, project_create_capabilities))
            ),
            "navigation_cycle": cycle,
            "navigation_plan": action.plan_revision.plan,
            "cancel_url": cycle_url(cycle, "plan", revision=action.plan_revision, section="actions"),
        },
    )


@login_required
def planning_action_project_create(request, pk):
    from work.planning import action_for_user, create_linked_project

    action = action_for_user(request.user, pk, edit=True)
    cycle = action.plan_revision.plan.cycle
    project_create_capabilities = action_capability_candidates(
        CapabilityCode.PROJECTS_MANAGE,
        "create",
    )
    global_creation = globally_scoped(request.user, project_create_capabilities)
    unit_ids = permitted_unit_ids(request.user, project_create_capabilities)
    if not global_creation and not unit_ids:
        raise PermissionDenied(gettext("You do not have permission to create projects."))
    initial = {
        "title": action.title,
        "description": action.description,
        "manager": action.owner_id,
        "planned_start": action.planned_start,
        "planned_end": action.planned_end,
        "products": action.products.values_list("pk", flat=True),
        "services": action.services.values_list("pk", flat=True),
    }
    strategic_objective = action.strategic_objective
    oei_ids = (
        list(
            strategic_objective.institutional_alignments.values_list(
                "institutional_objective_version__objective_id", flat=True
            )
        )
        if strategic_objective
        else []
    )
    if len(oei_ids) == 1:
        initial["institutional_objective"] = oei_ids[0]
    form = ProjectForm(request.POST or None, initial=initial, actor=request.user)
    if cycle.scope != PlanningScope.INSTITUTIONAL:
        form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
            pk__in=cycle.covered_units.values("pk")
        )
        form.fields["unit"].required = True
    if not global_creation:
        form.fields["unit"].queryset = form.fields["unit"].queryset.filter(pk__in=unit_ids)
        form.fields["unit"].required = True
    form.fields["institutional_objective"].queryset = scope_queryset(
        form.fields["institutional_objective"].queryset, request.user, field="document__unit_id"
    )
    if not initial["products"] and not initial["services"]:
        # Nothing to preselect from the action: starting the project needs one all the same (R10-PLAN-03).
        form.fields["version_links"].help_text = gettext(
            "Required to start the project: the plan action links no product or service, so select at least one."
        )
    if not form.is_bound:
        from core.permissions import active_unit_scope_id

        units = form.fields["unit"].queryset
        scope_id = active_unit_scope_id(request.user)
        selected_unit = units.filter(pk=scope_id).first() if scope_id else None
        candidates = list(units[:2])
        if selected_unit or form.fields["unit"].required and len(candidates) == 1:
            form.initial["unit"] = (selected_unit or candidates[0]).pk
        form.initial["products"] = list(
            form.catalog_item_fields["products"]
            .queryset.filter(pk__in=initial["products"])
            .values_list("pk", flat=True)
        )
        if (
            initial.get("institutional_objective")
            and not form.fields["institutional_objective"]
            .queryset.filter(pk=initial["institutional_objective"])
            .exists()
        ):
            form.initial.pop("institutional_objective", None)
    if request.method == "POST" and form.is_valid():
        try:
            project = create_linked_project(actor=request.user, action=action, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, _validation_text(exc))
        else:
            return redirect("management:project-detail", pk=project.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Create project for {value0}").format(value0=action.code),
            "description": gettext(
                "Data filled out from the action of the plan. Review those responsible, the period and the products. When saving, the project will be created and linked to the action."
            ),
            "submit_label": gettext("Create and bind project"),
            "cancel_url": reverse("management:planning-action-projects", args=[action.pk]),
            "action": action,
            "navigation_cycle": cycle,
            "navigation_plan": action.plan_revision.plan,
        },
    )


@login_required
@require_POST
def task_filter_save(request: HttpRequest) -> HttpResponse:
    from core.bulk import return_url

    from .models import SavedTaskFilter

    name, query = request.POST.get("name", "").strip()[:120], request.POST.get("query", "").strip()
    saved = SavedTaskFilter.objects.filter(owner=request.user, name=name).first() or SavedTaskFilter(
        owner=request.user, name=name
    )
    saved.query = query
    try:
        saved.full_clean()
    except ValidationError as exc:
        messages.error(request, _validation_text(exc))
    else:
        saved.save()
        messages.success(request, gettext("Filter saved."))
    if request.POST.get("next"):
        return redirect(return_url(request, "management:task-list"))
    return redirect(f"{reverse('management:task-list')}?{urlencode({'query': query})}")


@login_required
@require_POST
def task_filter_delete(request: HttpRequest, pk) -> HttpResponse:
    from core.bulk import return_url

    from .models import SavedTaskFilter

    get_object_or_404(SavedTaskFilter, pk=pk, owner=request.user).delete()
    messages.success(request, gettext("Filter removed."))
    return redirect(return_url(request, "management:task-list"))
