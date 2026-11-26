from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext
from django.views.decorators.http import require_POST

from core.list_filters import PAGE_SIZE
from core.permissions import has_action_capability
from work.models import ProjectStatus

from .models import PROJECT_TRANSITIONS
from .permissions import project_queryset_for_user
from .ppm_forms import FilterForm, GroupForm, PortfolioForm, ReportForm
from .ppm_queries import dashboard_data, record_url, report_data
from .ppm_services import (
    CAPABILITIES,
    add_relation,
    associate,
    can_manage,
    dissociate,
    graph_key,
    kind_of,
    parent_memberships,
    publish_report,
    relation_rows,
    remove_relation,
    require_manage,
    resolve,
    save_group,
    suggested_group_dates,
    transition_group,
)


@login_required
def dashboard(request, kind=None, pk=None, *, action_form=None, status=200):
    if kind is None:
        query = request.GET.copy()
        if "health" in query and "report_health" not in query:
            report_health = query.getlist("health")
            query.pop("health", None)
            query.setlist("report_health", report_health)
        supported = {
            "q",
            "portfolio",
            "program",
            "unit",
            "manager",
            "status",
            "report_health",
            "automatic_health",
            "start",
            "end",
            "unassigned",
            "view",
            "page",
        }
        for parameter in set(query) - supported:
            query.pop(parameter, None)
        destination = reverse("management:project-list")
        return redirect(f"{destination}?{query.urlencode()}" if query else destination)
    if not any(has_action_capability(request.user, cap, "read") for cap in CAPABILITIES.values()):
        raise PermissionDenied
    subject = resolve(request.user, kind, pk) if kind else None
    selected_view = request.GET.get("view", request.session.get("ppm_view", "list"))
    selected_view = selected_view if selected_view in {"list", "gantt"} else "list"
    if request.method == "GET" and request.GET.get("view") in {"list", "gantt"}:
        request.session["ppm_view"] = selected_view
    try:
        # A project is already selected; collection filters must not hide its summary.
        filters = request.GET.copy()
        if kind == "project":
            for key in set(filters) - {"view", "reports"}:
                filters.pop(key)
        data, form, page, groups, payload = dashboard_data(request.user, filters, subject)
    except ValidationError:
        form = FilterForm(request.GET, actor=request.user)
        form.is_valid()
        return render(
            request,
            "management/ppm_dashboard.html",
            {
                "filter_form": form,
                "invalid_filters": True,
                "dashboard_url": record_url(subject) if subject else reverse("management:ppm-dashboard"),
                "view": selected_view,
                "subject": subject,
                "single_project": kind == "project",
                "kind": kind,
                "project": subject
                if kind == "project"
                and project_queryset_for_user(request.user, detail=True).filter(pk=subject.pk).exists()
                else None,
                "tab": "executive" if kind == "project" else "",
            },
            status=400,
        )
    context = {
        "filter_form": form,
        "data": payload,
        "page": page,
        "groups": groups,
        "subject": subject,
        "single_project": kind == "project",
        "project": subject if kind == "project" and subject.pk in data.detail_ids else None,
        "tab": "executive" if kind == "project" else "",
        "kind": kind,
        "view": selected_view,
        "posted_action": request.POST if request.method == "POST" else {},
        "advanced_filters": any(form.cleaned_data.get(name) for name in form.fields if name != "q"),
        "has_own_projects": any(
            obj.manager_id == request.user.pk for obj in data.objects["project"].values()
        ),
        "programs": list(data.objects["program"].values()),
        "portfolios": list(data.objects["portfolio"].values()),
        "can_create_program": has_action_capability(request.user, CAPABILITIES["program"], "create"),
        "can_create_portfolio": has_action_capability(request.user, CAPABILITIES["portfolio"], "create"),
    }
    context["dashboard_url"] = record_url(subject)
    context["action_query"] = request.GET.urlencode()
    context["standalone_rows"] = [row for row in payload["rows"] if row["kind"] == "project"]
    query = request.GET.copy()
    for view in ("list", "gantt"):
        query["view"] = view
        context[f"{view}_query"] = query.urlencode()
    context["page_links"] = [
        (n, page_query(request.GET, "page", n))
        for n in page.paginator.get_elided_page_range(page.number)
        if isinstance(n, int)
    ]
    context["group_links"] = [
        (n, page_query(request.GET, "groups", n))
        for n in groups.paginator.get_elided_page_range(groups.number)
        if isinstance(n, int)
    ]
    if subject:
        context.update(
            subject_row={
                "key": graph_key(subject),
                "manager": subject.manager.get_full_name() or subject.manager.username,
                "status_label": subject.get_status_display(),
                "planned_start": subject.planned_start,
                "planned_end": subject.planned_end,
                # As on the project page and API: a project's description only for its detail viewers.
                "description": subject.description
                if kind != "project" or subject.pk in data.detail_ids
                else "",
            },
            can_manage=can_manage(request.user, subject),
            report_form=action_form if action_form is not None else ReportForm(auto_id="report_%s"),
            sections=data.detail_sections(data.project_ids(subject)),
            group_transitions=_group_transitions(subject) if kind in {"program", "portfolio"} else [],
        )
        if kind == "portfolio" and subject.planning_plan_id:
            from governance.services.planning_access import scoped_planning_cycles

            if scoped_planning_cycles(request.user).filter(pk=subject.planning_plan.cycle_id).exists():
                context["planning_plan"] = subject.planning_plan
        reports_page = Paginator(subject.executive_reports.select_related("created_by"), PAGE_SIZE).get_page(
            request.GET.get("reports")
        )
        context["reports"] = [report_data(report) for report in reports_page]
        context["report_links"] = [
            (n, page_query(request.GET, "reports", n))
            for n in reports_page.paginator.get_elided_page_range(reports_page.number)
            if isinstance(n, int)
        ]
        context["report_page"] = reports_page
        context["parent_links"] = [
            (record_url(link.parent), str(link.parent)) for link in data.memberships if link.child == subject
        ]
        if kind == "project":
            context["parent_links"].extend(
                (
                    record_url(data.objects["portfolio"][portfolio_id]),
                    str(data.objects["portfolio"][portfolio_id]),
                )
                for portfolio_id, projects in data.planning_projects.items()
                if subject.pk in projects
                and not any(
                    link.portfolio_id == portfolio_id and link.project_id == subject.pk
                    for link in data.memberships
                )
            )
        context["memberships"] = [link for link in data.memberships if link.parent == subject]
        existing_children = {graph_key(link.child) for link in context["memberships"]}
        if kind == "portfolio":
            existing_children.update(
                f"project:{project_id}" for project_id in data.planning_projects[subject.pk]
            )
        context["association_choices"] = [
            (graph_key(obj), str(obj))
            for choice in (
                ("project",) if kind == "program" else ("project", "program") if kind == "portfolio" else ()
            )
            for obj in data.objects[choice].values()
            if graph_key(obj) not in existing_children
        ]
        context["relation_choices"] = [
            (graph_key(obj), str(obj))
            for choice in ("project", "program")
            for obj in data.objects[choice].values()
            if obj != subject
        ]
        context["project_url"] = (
            reverse("management:project-detail", args=[pk]) if kind == "project" else None
        )
        if kind == "project":
            context["program_context_query"] = f"?context={graph_key(subject)}"
        if kind == "project" or kind == "program":
            context["creation_context_query"] = f"?context={graph_key(subject)}"
        elif kind == "portfolio" and context["can_manage"]:
            context["program_context_query"] = f"?context={graph_key(subject)}"
    return render(request, "management/ppm_dashboard.html", context, status=status)


def page_query(params, field, value):
    query = params.copy()
    query[field] = value
    return query.urlencode()


def _group_transitions(group):
    """Available lifecycle actions for a program/portfolio, mirroring project settings."""
    labels = {
        "ACTIVE": gettext("Reopen")
        if group.status == "COMPLETED"
        else gettext("Resume")
        if group.status == ProjectStatus.PAUSED
        else gettext("Start"),
        "PAUSED": gettext("Pause"),
        "COMPLETED": pgettext("action", "Complete"),
        "CANCELLED": gettext("Cancel"),
    }
    reason_required = {"CANCELLED", "PAUSED"}
    if group.status == "COMPLETED":
        reason_required.add("ACTIVE")
    return [
        {"target": target, "label": labels[target], "reason_required": target in reason_required}
        for target in ("ACTIVE", "PAUSED", "COMPLETED", "CANCELLED")
        if target in PROJECT_TRANSITIONS.get(group.status, set())
    ]


@login_required
def group_edit(request, kind, pk=None):
    if kind not in {"program", "portfolio"}:
        raise Http404
    instance = resolve(request.user, kind, pk) if pk else None
    planning_plan = None
    initial = {}
    if request.GET.get("plan"):
        from core.module_access import require_modules

        from .planning import portfolio_plan_for_user, portfolio_unit_id

        require_modules(request, "planning", "planning-cycles")
        if kind != "portfolio" or pk or request.GET.get("context"):
            raise Http404
        planning_plan = portfolio_plan_for_user(request.user, request.GET["plan"])
        existing = getattr(planning_plan, "management_portfolio", None)
        if existing:
            return redirect("management:planning-portfolio", pk=planning_plan.pk)
        if not all(
            has_action_capability(
                request.user,
                CAPABILITIES["portfolio"],
                action,
                unit_id=str(portfolio_unit_id(planning_plan) or ""),
            )
            for action in ("create", "read", "update")
        ):
            raise PermissionDenied(
                gettext(
                    "The creation and association requires permission to create, consult and manage portfolios across the entire scope of the IT tactical plan."
                )
            )
        revision = planning_plan.current_revision or planning_plan.revisions.order_by("-revision").first()
        initial = {
            "title": planning_plan.title,
            "description": gettext("Execution portfolio of {value0}.").format(value0=f"{planning_plan}"),
            "objective": gettext("Gather projects that run {value0}.").format(
                value0=f"{planning_plan.title}"
            ),
            "unit": portfolio_unit_id(planning_plan),
        }
        if revision:
            initial.update(planned_start=revision.start_date, planned_end=revision.end_date)
    if (
        instance
        and not can_manage(request.user, instance)
        or not instance
        and not has_action_capability(request.user, CAPABILITIES[kind], "create")
    ):
        raise PermissionDenied
    try:
        origin = (
            choice(request.user, request.GET["context"])
            if not instance and request.GET.get("context")
            else None
        )
    except ValidationError as exc:
        raise Http404 from exc
    if origin is not None and (kind_of(origin), kind) not in {
        ("project", "program"),
        ("project", "portfolio"),
        ("program", "portfolio"),
        ("portfolio", "program"),
    }:
        raise Http404
    form = (GroupForm if kind == "program" else PortfolioForm)(
        request.POST or None, instance=instance, actor=request.user, context=origin, initial=initial
    )
    if planning_plan:
        form.initial["unit"] = initial["unit"]
        form.fields["unit"].disabled = True
    if request.method == "POST" and form.is_valid():
        try:
            values = dict(form.cleaned_data)
            link_context = values.pop("link_context", False)
            obj = save_group(
                actor=request.user,
                kind=kind,
                values=values,
                instance=instance,
                context=origin if link_context else None,
                planning_plan=planning_plan,
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(
                request,
                gettext("Record updated.")
                if instance
                else gettext("Program created.")
                if kind == "program"
                else gettext("Portfolio created."),
            )
            return redirect(record_url(obj))
    return render(
        request,
        "management/ppm_group_form.html",
        {
            "form": form,
            "date_suggestion": suggested_group_dates(request.user, instance) if instance else None,
            "description": gettext(
                "Review the suggested data. When saving, the portfolio will be created and associated with {value0}."
            ).format(value0=f"{planning_plan}")
            if planning_plan
            else gettext(
                "Responsible and completed period for review. Link with {value0} will be done if the option below is checked."
            ).format(value0=f"{origin}")
            if origin
            else gettext("Enter name, target and period. The code can be generated automatically."),
            "title": (gettext("Edit program") if pk else gettext("New program"))
            if kind == "program"
            else (gettext("Edit portfolio") if pk else gettext("New portfolio")),
            "cancel_url": reverse("management:planning-portfolio", args=[planning_plan.pk])
            if planning_plan
            else record_url(instance)
            if instance
            else reverse("management:ppm-dashboard"),
            "submit_label": gettext("Create and associate portfolio") if planning_plan else gettext("Save"),
        },
    )


@login_required
def planning_portfolio(request, pk):
    from governance.services.planning_workspace import cycle_url

    from .planning import link_plan_portfolio, portfolio_plan_for_user, portfolio_unit_id
    from .ppm_services import visible

    plan = portfolio_plan_for_user(request.user, pk)
    existing = getattr(plan, "management_portfolio", None)
    if existing:
        resolve(request.user, "portfolio", existing.pk)
        return redirect(record_url(existing))
    candidates = visible(request.user, "portfolio").filter(
        planning_plan=None, unit_id=portfolio_unit_id(plan)
    )
    candidates = candidates.filter(pk__in=[obj.pk for obj in candidates if can_manage(request.user, obj)])
    form = forms.Form(request.POST if request.method == "POST" else None)
    form.fields["portfolio"] = forms.ModelChoiceField(
        label=gettext("Existing portfolio"),
        queryset=candidates,
        help_text=gettext("By saving, this portfolio will be associated with the IT tactical plan."),
    )
    matches = list(candidates.filter(title=plan.title)[:2])
    if len(matches) == 1:
        form.initial["portfolio"] = matches[0].pk
    if request.method == "POST" and form.is_valid():
        try:
            portfolio = link_plan_portfolio(
                actor=request.user, plan=plan, portfolio=form.cleaned_data["portfolio"]
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, gettext("IT tactical plan associated with the portfolio."))
            return redirect(record_url(portfolio))
    return render(
        request,
        "management/planning_portfolio_form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Portfolio of {value0}"), value0=f"{plan.code}"),
            "plan": plan,
            "description": gettext(
                "Associate an existing portfolio or create the tactical IT plan portfolio with the plan data."
            ),
            "submit_label": gettext("Associate with the IT tactical plan"),
            "has_portfolios": candidates.exists(),
            "can_create_portfolio": all(
                has_action_capability(
                    request.user,
                    CAPABILITIES["portfolio"],
                    action,
                    unit_id=str(portfolio_unit_id(plan) or ""),
                )
                for action in ("create", "read", "update")
            ),
            "cancel_url": cycle_url(plan.cycle, plan=plan),
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
        },
    )


def choice(actor, value):
    try:
        kind, pk = value.split(":", 1)
    except ValueError as exc:
        raise ValidationError(gettext("Select a record.")) from exc
    return resolve(actor, kind, pk)


@login_required
@require_POST
def action(request, kind, pk, operation):
    subject = resolve(request.user, kind, pk)
    form = None
    try:
        if operation == "report":
            form = ReportForm(request.POST, auto_id="report_%s")
            if not form.is_valid():
                raise ValidationError(form.errors)
            publish_report(actor=request.user, subject=subject, **form.cleaned_data)
        elif operation == "associate":
            require_manage(request.user, subject)
            associate(
                actor=request.user, parent=subject, child=choice(request.user, request.POST.get("child", ""))
            )
        elif operation == "dissociate":
            require_manage(request.user, subject)
            try:
                membership = get_object_or_404(parent_memberships(subject), pk=request.POST.get("membership"))
            except (ValidationError, ValueError) as exc:
                raise Http404 from exc
            dissociate(actor=request.user, membership=membership)
        elif operation == "relation":
            require_manage(request.user, subject)
            add_relation(
                actor=request.user,
                source=subject,
                target=choice(request.user, request.POST.get("target", "")),
                kind=request.POST.get("relation_kind"),
                justification=request.POST.get("justification", ""),
            )
        elif operation == "remove-relation":
            require_manage(request.user, subject)
            if kind == "portfolio":
                raise Http404
            try:
                relation = get_object_or_404(
                    relation_rows().filter(
                        Q(**{f"source_{kind}": subject}) | Q(**{f"target_{kind}": subject})
                    ),
                    pk=request.POST.get("relation"),
                )
            except (ValidationError, ValueError) as exc:
                raise Http404 from exc
            remove_relation(actor=request.user, relation=relation)
        elif operation == "transition":
            if kind == "project":
                # Projects transition through their own dedicated view/service
                # (management:project-transition / transition_project), which enforces
                # richer, project-specific rules; this generic action is for groups only.
                raise Http404
            transition_group(
                actor=request.user,
                group=subject,
                target_status=request.POST.get("target", ""),
                justification=request.POST.get("reason", ""),
            )
        else:
            raise Http404
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return dashboard(request, kind, pk, action_form=form, status=400)
    else:
        messages.success(request, gettext("Record updated."))
    anchors = {
        "report": "ppm-reports",
        "associate": "ppm-associations",
        "dissociate": "ppm-associations",
        "relation": "ppm-relations",
        "remove-relation": "ppm-relations",
        "transition": "ppm-status",
    }
    query = f"?{request.GET.urlencode()}" if request.GET else ""
    return redirect(f"{record_url(subject)}{query}#{anchors[operation]}")
