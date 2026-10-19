from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.list_filters import PAGE_SIZE, choice_filter, list_filter_context, search_filter
from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.management_views.common import global_capabilities_required

from . import flows
from .flow_diagrams import template_graph
from .flow_forms import CalendarDayForm, FlowTemplateForm, StartFlowForm, StepFormSet
from .flow_models import CalendarDay, FlowRun, FlowRunState, FlowTemplate, FlowTemplateStep, ScheduleStatus
from .flow_types import flow_types, get_flow_type
from .models import TaskStatus
from .project_services import WorkCalendar

settings_required = global_capabilities_required(CapabilityCode.SETTINGS_FLOWS_MANAGE, action="update")
settings_read = global_capabilities_required(CapabilityCode.SETTINGS_FLOWS_MANAGE, action="read")


def can_manage_templates(actor):
    return has_action_capability(actor, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id="")


# --- settings ----------------------------------------------------------------------------------


def _kinds():
    """Each kind of record with the engine its new flows start on and its default process."""
    from governance.models import ITProcess

    defaults = {
        process.flow_type: process
        for process in ITProcess.objects.filter(default_for_flow_type=True).exclude(flow_type="")
    }
    return [
        {"label": item.label, "process": defaults.get(code), "legacy": flows.engine(code) == flows.LEGACY}
        for code, item in sorted(flow_types().items())
    ]


@settings_read
def flow_template_list(request):
    templates = FlowTemplate.objects.prefetch_related("steps__predecessors").order_by("flow_type", "name")
    selected = {"flow_type": request.GET.get("flow_type", ""), "active": request.GET.get("active", "")}
    if selected["flow_type"] in flow_types():
        templates = templates.filter(flow_type=selected["flow_type"])
    if selected["active"] in {"0", "1"}:
        templates = templates.filter(active=selected["active"] == "1")
    type_choices = [(code, item.label) for code, item in sorted(flow_types().items())]
    active_choices = [("1", _("Active")), ("0", _("Inactive"))]
    templates = templates.select_related("migrated_to")
    rows = []
    for template in templates:
        definitions = flows.template_definitions(template)
        rows.append(
            {"template": template, "days": flows.longest_path_days(definitions) if definitions else 0}
        )
    return render(
        request,
        "management/flow_template_list.html",
        {
            "rows": rows,
            "can_manage": can_manage_templates(request.user),
            "has_types": bool(flows.legacy_types()),
            "kinds": _kinds(),
            "holidays": CalendarDay.objects.count(),
            **list_filter_context(
                clear_url=reverse("management:flow-template-list"),
                total=len(rows),
                filter_id="flow-template-filters",
                controls=[
                    choice_filter("flow_type", _("Flow type"), selected["flow_type"], type_choices),
                    choice_filter("active", _("Status"), selected["active"], active_choices),
                ],
                active_labels=[
                    dict(type_choices).get(selected["flow_type"]),
                    dict(active_choices).get(selected["active"]),
                ],
            ),
        },
    )


@settings_read
def flow_template_detail(request, pk):
    template = get_object_or_404(
        FlowTemplate.objects.prefetch_related(
            Prefetch(
                "steps",
                queryset=FlowTemplateStep.objects.select_related(
                    "unit", "required_role", "required_capability", "assignee", "task_template"
                ).prefetch_related("predecessors"),
            )
        ),
        pk=pk,
    )
    steps = list(template.steps.all())
    definitions = flows.template_definitions(template)
    calendar = WorkCalendar.institutional()
    today = timezone.localdate()
    dates = flows.plan(definitions, start=today, today=today, calendar=calendar) if definitions else {}
    stats = flows.step_statistics(template)
    from core.module_access import current_availability
    from governance import process_reference
    from governance.process_links import documentation_allowed

    flow_type = get_flow_type(template.flow_type)
    reference_key = flow_type.reference_process_key if flow_type else ""
    reference_url = (
        reverse("management:process-reference-detail", args=[reference_key])
        if (
            reference_key
            and documentation_allowed(request.user, process_reference.get(reference_key))
            and current_availability().route_enabled("management:process-reference-detail")
        )
        else ""
    )
    graph = template_graph(template, definitions)
    return render(
        request,
        "management/flow_template_detail.html",
        {
            "template": template,
            "can_manage": can_manage_templates(request.user) and not template.migrated_to_id,
            "frozen": flows.frozen_message(template) if template.migrated_to_id else "",
            "reference_url": reference_url,
            "template_graph": graph,
            "editor_config": {"graph": graph, "editable": False},
            "steps": [
                {
                    "step": step,
                    "predecessors": [
                        p.title for p in sorted(step.predecessors.all(), key=lambda p: p.position)
                    ],
                    "dates": dates.get(step.code),
                    "stats": stats.get(step.code),
                }
                for step in steps
            ],
            "days": flows.longest_path_days(definitions) if definitions else 0,
            "runs": template.runs.filter(state=FlowRunState.RUNNING).count(),
        },
    )


@settings_required
def flow_template_edit(request, pk=None):
    template = get_object_or_404(FlowTemplate, pk=pk) if pk else FlowTemplate()
    if template.migrated_to_id:
        messages.info(request, flows.frozen_message(template))
        return redirect("management:flow-template-detail", pk=template.pk)
    form = FlowTemplateForm(request.POST or None, instance=template)
    formset = StepFormSet(request.POST or None, instance=template, prefix="steps")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        rows, deleted = [], []
        for step_form in formset.forms:
            if step_form in formset.deleted_forms:
                deleted.append(step_form.instance)
            elif not step_form.instance._state.adding or step_form.has_changed():
                rows.append(
                    {
                        "instance": step_form.save(commit=False),
                        "predecessors": step_form.cleaned_data.get("predecessors", ""),
                    }
                )
        replaced = (
            FlowTemplate.objects.filter(flow_type=form.cleaned_data["flow_type"], is_default=True)
            .exclude(pk=template.pk)
            .values_list("name", flat=True)
            .first()
            if form.cleaned_data["is_default"]
            else None
        )
        try:
            with transaction.atomic():
                saved = flows.save_template(form.save(commit=False), rows, deleted=deleted)
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, _("Flow template saved."))
            for step_form in formset.forms:
                if getattr(step_form, "warning", "") and step_form not in formset.deleted_forms:
                    messages.warning(request, step_form.warning)
            if replaced:
                messages.info(
                    request,
                    _(
                        'This template replaces "{name}" as the default: start alerts and new flows use it now.'
                    ).format(name=replaced),
                )
            return redirect("management:flow-template-detail", pk=saved.pk)
    return render(
        request,
        "management/flow_template_form.html",
        {
            "form": form,
            "formset": formset,
            "title": _("Edit flow template") if pk else _("New flow template"),
            "cancel_url": reverse("management:flow-template-detail", args=[pk])
            if pk
            else reverse("management:flow-template-list"),
        },
    )


@settings_required
@require_POST
def flow_template_duplicate(request, pk):
    template = get_object_or_404(FlowTemplate, pk=pk)
    if template.migrated_to_id:
        messages.info(request, flows.frozen_message(template))
        return redirect("management:flow-template-detail", pk=template.pk)
    copy = flows.duplicate_template(template)
    messages.success(request, _("Template duplicated as inactive; review it before activating."))
    return redirect("management:flow-template-edit", pk=copy.pk)


@settings_required
def flow_calendar(request):
    form = CalendarDayForm(request.POST or None if request.POST.get("operation") == "add" else None)
    if request.method == "POST":
        if request.POST.get("operation") == "remove":
            get_object_or_404(CalendarDay, pk=request.POST.get("day")).delete()
            messages.success(request, _("Calendar day removed."))
            return redirect("management:flow-calendar")
        if form.is_valid():
            form.save()
            messages.success(request, _("Calendar day saved."))
            return redirect("management:flow-calendar")
    year = request.GET.get("year", "")
    days = CalendarDay.objects.all()
    if year.isdigit():
        days = days.filter(date__year=int(year))
    page = Paginator(days, 60).get_page(request.GET.get("page"))
    return render(
        request,
        "management/flow_calendar.html",
        {
            "form": form,
            "page_obj": page,
            **list_filter_context(
                clear_url=reverse("management:flow-calendar"),
                total=page.paginator.count,
                filter_id="flow-calendar-filters",
                controls=[search_filter("year", _("Year"), year, wide=False)],
                active_labels=[year if year.isdigit() else None],
            ),
        },
    )


# --- operation ---------------------------------------------------------------------------------


def _subject(flow_type_code, subject_id):
    flow_type = get_flow_type(flow_type_code)
    if flow_type is None:
        raise Http404
    subject = flow_type.model.objects.filter(pk=subject_id).first()
    if subject is None:
        raise Http404
    return flow_type, subject


def _require_view(user, run, flow_type, subject):
    # The run follows its subject: whoever cannot read the record does not see its flow either.
    if subject is None or not flow_type.can_view(user=user, subject=subject):
        raise PermissionDenied


@login_required
def flow_run_start(request, flow_type, subject_id):
    flow_type, subject = _subject(flow_type, subject_id)
    flows.require_operate(request.user, flow_type, subject)
    running = flows.running_run(flow_type.code, subject.pk)
    if running:
        return redirect(running.url)
    # On the process engine the kind's default process starts: there is no template to choose.
    process = None
    if bpms := flows.engine(flow_type.code) == flows.BPMS:
        from governance.services.bpms_engine import default_process

        process = default_process(flow_type.code)
    default = None if bpms else flows.default_template(flow_type.code)
    form = StartFlowForm(
        request.POST or None,
        flow_type_code=flow_type.code,
        initial={"template": default, "target_date": flow_type.target_date(subject)},
    )
    if bpms:
        del form.fields["template"]
    if request.method == "POST" and form.is_valid():
        try:
            run = flows.start_run(
                actor=request.user,
                flow_type_code=flow_type.code,
                subject=subject,
                template=form.cleaned_data.get("template"),
                target_date=form.cleaned_data["target_date"],
            )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, _("Flow started and its tasks created."))
            return redirect(flows.RunView(run).url)
    return render(
        request,
        "management/flow_run_start.html",
        {
            "form": form,
            "flow_type": flow_type,
            "subject": subject,
            "subject_url": flow_type.url(subject),
            "process": process,
        },
    )


@login_required
def flow_run_detail(request, pk):
    run = get_object_or_404(FlowRun.objects.select_related("template", "owner", "unit"), pk=pk)
    flow_type = run.flow
    subject = flow_type.model.objects.filter(pk=run.subject_id).first() if flow_type else None
    _require_view(request.user, run, flow_type, subject)
    steps = list(
        run.steps.select_related("task", "task__unit", "task__assignee", "task__required_role").order_by(
            "position"
        )
    )
    calendar = WorkCalendar.institutional()
    by_code = {step.code: step for step in steps}
    rows = []
    for step in steps:
        predecessors = [by_code[code] for code in step.predecessor_codes if code in by_code]
        rows.append(
            {
                "step": step,
                "predecessors": predecessors,
                "ready": step.task.status == TaskStatus.TODO
                and all(p.task.status in flows.TERMINAL_TASK_STATUSES for p in predecessors),
                "deviation": calendar.duration(step.baseline_end, step.projected_end) - 1
                if step.projected_end > step.baseline_end
                else 0,
                "overdue": step.task.status not in flows.TERMINAL_TASK_STATUSES
                and step.projected_end < timezone.localdate(),
            }
        )
    can_operate = bool(
        subject and run.state == FlowRunState.RUNNING and flows.can_operate(request.user, flow_type, subject)
    )
    return render(
        request,
        "management/flow_run_detail.html",
        {
            "run": run,
            "rows": rows,
            "subject": subject,
            "subject_url": flow_type.url(subject) if subject else "",
            "can_operate": can_operate,
            "slack": _slack(run, calendar),
            # Who comes back through Flows reads what the record needs next (R4-PROC-03).
            "flow_completed_next": flows.completed_run_next(run, request.user),
        },
    )


def _slack(run, calendar):
    end = run.completed_on or run.projected_end
    if not end or not run.target_date:
        return None
    # Working days after the earlier date up to the later one, as in flows.schedule_status.
    day = timedelta(days=1)
    if end > run.target_date:
        return -calendar.duration(run.target_date + day, end)
    return calendar.duration(end + day, run.target_date)


@login_required
@require_POST
def flow_run_cancel(request, pk):
    run = get_object_or_404(FlowRun, pk=pk)
    try:
        cancelled = flows.request_cancel(request.user, run, request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        if cancelled:
            messages.success(request, _("Flow cancelled; its open tasks were cancelled."))
        else:
            messages.info(request, _("This flow is no longer running."))
    return redirect("management:flow-run-detail", pk=pk)


@login_required
@require_POST
def flow_cancel(request, flow_type, subject_id):
    """Cancels the flow running for a record, of either engine, from the record's flow panel."""
    flow_type, subject = _subject(flow_type, subject_id)
    try:
        cancelled = flows.request_cancel_for_subject(
            request.user, flow_type, subject, request.POST.get("reason", "")
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        if cancelled:
            messages.success(request, _("Flow cancelled; its open tasks were cancelled."))
        else:
            messages.info(request, _("This flow is no longer running."))
    return redirect(flow_type.url(subject))


@login_required
def flow_run_list(request):
    runs = flows.visible_runs(request.user)
    instances = flows.visible_instances(request.user)  # processes run for a record are flows too
    selected = {
        "flow_type": request.GET.get("flow_type", ""),
        "state": request.GET.get("state", FlowRunState.RUNNING),
        "schedule": request.GET.get("schedule", ""),
    }
    if selected["flow_type"] in flow_types():
        runs = runs.filter(flow_type=selected["flow_type"])
        instances = instances.filter(context=selected["flow_type"])
    if selected["state"] in FlowRunState.values:
        runs = runs.filter(state=selected["state"])
        instances = instances.filter(state__in=flows.INSTANCE_STATES[selected["state"]])
    if selected["schedule"] in ScheduleStatus.values:
        runs = runs.filter(schedule_status=selected["schedule"])
        instances = instances.filter(schedule_status=selected["schedule"])
    page = Paginator(flows.listed(runs, instances), PAGE_SIZE).get_page(request.GET.get("page"))
    page.object_list = flows.views(list(page.object_list))
    types = [(code, item.label) for code, item in sorted(flow_types().items())]
    return render(
        request,
        "management/flow_run_list.html",
        {
            "page_obj": page,
            **list_filter_context(
                clear_url=reverse("management:flow-run-list"),
                total=page.paginator.count,
                filter_id="flow-run-filters",
                controls=[
                    choice_filter("flow_type", _("Flow type"), selected["flow_type"], types),
                    choice_filter("state", _("Status"), selected["state"], FlowRunState.choices),
                    choice_filter("schedule", _("Schedule"), selected["schedule"], ScheduleStatus.choices),
                ],
                active_labels=[
                    dict(types).get(selected["flow_type"]),
                    dict(FlowRunState.choices).get(selected["state"]),
                    dict(ScheduleStatus.choices).get(selected["schedule"]),
                ],
            ),
            "overdue_starts": flows.overdue_starts(request.user, limit=20),
            # An empty list explains where flows come from and which templates exist.
            "flow_templates": FlowTemplate.objects.filter(active=True) if not page.paginator.count else (),
        },
    )
