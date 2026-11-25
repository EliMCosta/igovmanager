from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, ValidationError
from django.core.paginator import Paginator
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST

from core.list_filters import (
    PAGE_SIZE,
    choice_filter,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.models import CapabilityCode
from governance.management_views.common import global_capabilities_required

from . import flows
from .flow_forms import CalendarDayForm, StartFlowForm
from .flow_models import CalendarDay, FlowRunState, ScheduleStatus
from .flow_types import flow_types, get_flow_type

settings_required = global_capabilities_required(CapabilityCode.SETTINGS_FLOWS_MANAGE, action="update")


# --- settings ----------------------------------------------------------------------------------


@settings_required
@require_http_methods(["GET", "POST"])
def flow_calendar(request):
    form = CalendarDayForm(request.POST or None if request.POST.get("operation") == "add" else None)
    if request.method == "POST":
        if request.POST.get("operation") == "remove":
            try:
                day_id = UUID(request.POST.get("day") or "")
            except (ValueError, TypeError) as exc:
                raise BadRequest(_("Invalid calendar day.")) from exc
            get_object_or_404(CalendarDay, pk=day_id).delete()
            messages.success(request, _("Calendar day removed."))
            return redirect("management:flow-calendar")
        if form.is_valid():
            form.save()
            messages.success(request, _("Calendar day saved."))
            return redirect("management:flow-calendar")
    year = request.GET.get("year", "")
    year = year if year.isascii() and year.isdigit() and len(year) == 4 and int(year) >= 1 else ""
    days = CalendarDay.objects.all()
    if year:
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
                active_labels=[year or None],
            ),
        },
    )


# --- operation ---------------------------------------------------------------------------------


def _subject(flow_type_code, subject_id):
    flow_type = get_flow_type(flow_type_code)
    if flow_type is None:
        raise Http404
    try:
        subject = flow_type.model.objects.filter(pk=subject_id).first()
    except (ValueError, ValidationError) as exc:
        raise Http404 from exc
    if subject is None:
        raise Http404
    return flow_type, subject


@login_required
@require_http_methods(["GET", "POST"])
def flow_run_start(request, flow_type, subject_id):
    flow_type, subject = _subject(flow_type, subject_id)
    flows.require_operate(request.user, flow_type, subject)
    running = flows.running_run(flow_type.code, subject.pk)
    if running:
        return redirect(running.url)
    from governance.services.bpms_engine import default_process

    # The kind's default process starts: there is nothing to choose but the target date.
    process = default_process(flow_type.code)
    form = StartFlowForm(request.POST or None, initial={"target_date": flow_type.target_date(subject)})
    if request.method == "POST" and form.is_valid():
        try:
            run = flows.start_run(
                actor=request.user,
                flow_type_code=flow_type.code,
                subject=subject,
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
@require_POST
def flow_cancel(request, flow_type, subject_id):
    """Cancels the flow running for a record, from the record's flow panel."""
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


def filter_flow_runs(user, params):
    """The record flow runs ``user`` sees, filtered as the Flows page filters them (unknown values are
    dropped); the page and its API share it. Returns the ordered queryset and the selected values."""
    instances = flows.visible_instances(user)
    selected = {
        "flow_type": params.get("flow_type", ""),
        "state": params.get("state", FlowRunState.RUNNING),
        "schedule": params.get("schedule", ""),
    }
    if filter_values(params, "flow_type", allowed=flow_types()):
        instances = instances.filter(context__in=filter_values(params, "flow_type", allowed=flow_types()))
    if filter_values(params, "state", FlowRunState.RUNNING, allowed=FlowRunState.values):
        instances = instances.filter(
            state__in=set().union(
                *(
                    flows.INSTANCE_STATES[value]
                    for value in filter_values(
                        params, "state", FlowRunState.RUNNING, allowed=FlowRunState.values
                    )
                )
            )
        )
    if filter_values(params, "schedule", allowed=ScheduleStatus.values):
        instances = instances.filter(
            schedule_status__in=filter_values(params, "schedule", allowed=ScheduleStatus.values)
        )
    # Without a projection yet, last on both databases (PostgreSQL would put nulls first descending only).
    instances = instances.select_related("process", "deployment", "unit").order_by(
        F("projected_end").asc(nulls_last=True), "pk"
    )
    return instances, selected


@login_required
@require_http_methods(["GET", "HEAD"])
def flow_run_list(request):
    instances, selected = filter_flow_runs(request.user, request.GET)
    page = Paginator(instances, PAGE_SIZE).get_page(request.GET.get("page"))
    page.object_list = flows.views(page.object_list)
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
        },
    )
