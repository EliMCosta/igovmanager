from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from core.list_filters import (
    PAGE_SIZE,
    choice_filter,
    filter_field,
    list_filter_context,
    search_filter,
)
from core.localization import organization_settings
from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from governance.forms import StyledModelForm

from . import routines
from .forms import add_preset_fields, pop_custom_values
from .models import Routine, RoutineSchedule, TaskTemplate
from .permissions import eligible_users, task_queryset_for_user


class RoutineForm(StyledModelForm):
    class Meta:
        model = Routine
        fields = [
            "title",
            "description",
            "unit",
            "owner",
            "assignee",
            "required_role",
            "required_capability",
            "priority",
            "estimated_hours",
            "time_zone",
            "services",
            "processes",
        ]
        # Both fields read "Responsible" in Portuguese; name what each one answers for.
        labels = {
            "owner": gettext_lazy("Routine owner"),
            "assignee": gettext_lazy("Assignee of generated tasks"),
        }

    def __init__(self, *args, actor=None, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The template picker (GET ?template=) decides; without it the routine keeps its own.
        self.template = template
        if template and self.instance._state.adding and not self.is_bound:
            defaults = template.task_defaults()
            for name in ("description", "priority", "estimated_hours"):  # those a routine keeps
                self.initial.setdefault(name, defaults[name])
        stored = self.instance.custom_values if template and template.pk == self.instance.template_id else {}
        self.custom_field_names = add_preset_fields(self, template, stored)
        if actor is None:
            return
        action = "update" if self.instance.pk else "create"
        unit_caps = action_capability_candidates(CapabilityCode.TASKS_MANAGE, action)
        units_qs = self.fields["unit"].queryset.filter(active=True)
        if not globally_scoped(actor, unit_caps):
            allowed_units = set(permitted_unit_ids(actor, unit_caps))
            if self.instance.pk and self.instance.unit_id:
                allowed_units.add(str(self.instance.unit_id))
            units_qs = units_qs.filter(pk__in=allowed_units)
        self.fields["unit"].queryset = units_qs
        from core.module_access import current_availability

        availability = current_availability()
        existing = bool(self.instance.pk and not self.instance._state.adding)
        for name in ("services", "processes"):
            if not availability.enabled(name) and (not existing or not getattr(self.instance, name).exists()):
                self.fields.pop(name, None)
            else:
                self.fields[name].queryset = scope_queryset(self.fields[name].queryset, actor)
        # The owner must create tasks in the unit (routines.save); the generated tasks need
        # an assignee who can work them.
        units = self.fields["unit"].queryset.values("pk")
        for name, action in (("owner", "create"), ("assignee", "execute")):
            self.fields[name].queryset = eligible_users(
                units,
                capability=CapabilityCode.TASKS_MANAGE,
                action=action,
                include=[getattr(self.instance, f"{name}_id")],
            )
        if self.instance.pk and self.instance.state != "DRAFT":
            self.fields["unit"].disabled = True
            self.fields["time_zone"].disabled = True

    def clean(self):
        cleaned = super().clean()
        cleaned["custom_values"] = pop_custom_values(cleaned, self.custom_field_names)
        cleaned["template"] = self.template
        # Not model fields of the form: set so the instance validates the presets being saved.
        self.instance.template, self.instance.custom_values = self.template, cleaned["custom_values"]
        return cleaned


class ScheduleForm(StyledModelForm):
    weekdays = forms.TypedMultipleChoiceField(
        label=gettext_lazy("Weekdays"),
        required=False,
        coerce=int,
        choices=list(
            enumerate(
                [
                    gettext_lazy("Monday"),
                    gettext_lazy("Tuesday"),
                    gettext_lazy("Wednesday"),
                    gettext_lazy("Thursday"),
                    gettext_lazy("Friday"),
                    gettext_lazy("Saturday"),
                    gettext_lazy("Sunday"),
                ]
            )
        ),
        widget=forms.CheckboxSelectMultiple,
        help_text=gettext_lazy(
            "A weekly routine with no day ticked repeats on the weekday of its start date."
        ),
    )

    class Meta:
        model = RoutineSchedule
        fields = [
            "effective_from",
            "start_date",
            "end_date",
            "frequency",
            "interval",
            "weekdays",
            "due_after_days",
        ]
        widgets = {
            key: forms.DateInput(attrs={"type": "date"})
            for key in ("effective_from", "start_date", "end_date")
        }

    def clean(self):
        data = super().clean()
        # A weekly routine with no day ticked repeats on the weekday of its start date.
        if data.get("frequency") == "WEEKLY" and not data.get("weekdays") and data.get("start_date"):
            data["weekdays"] = [data["start_date"].weekday()]
        return data


@login_required
def routine_list(request):
    rows = routines.visible_routines(request.user)
    if request.GET.get("q"):
        rows = rows.filter(title__icontains=request.GET["q"])
    states = Routine._meta.get_field("state").choices
    selected_state = request.GET.get("state", "")

    rows = filter_field(rows, request.GET, "state", "state", default=selected_state)
    query = request.GET.get("q", "")
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "management/routine_list.html",
        {
            "page_obj": page,
            **list_filter_context(
                clear_url=reverse("management:routine-list"),
                total=page.paginator.count,
                filter_id="routine-filters",
                controls=[
                    search_filter("q", _("Search"), query),
                    choice_filter("state", _("Status"), selected_state, states),
                ],
                active_labels=[
                    _("search: “{value0}”").format(value0=query) if query else None,
                    dict(states).get(selected_state),
                ],
            ),
            "can_create": has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, "create"),
        },
    )


@login_required
def routine_edit(request, pk=None):
    routine = get_object_or_404(routines.visible_routines(request.user), pk=pk) if pk else None
    if not routine and not has_action_capability(request.user, CapabilityCode.TASKS_MANAGE, "create"):
        raise PermissionDenied
    if routine:
        routines.require(request.user, routine)
    initial = {"owner": request.user.pk, "time_zone": organization_settings().time_zone}
    # Active templates, plus the routine's own if it was deactivated since.
    task_templates = list(
        TaskTemplate.objects.filter(Q(active=True) | Q(pk=getattr(routine, "template_id", None)))
    )
    template = (
        next((item for item in task_templates if str(item.pk) == request.GET["template"]), None)
        if "template" in request.GET
        else routine.template
        if routine
        else None
    )
    form = RoutineForm(
        request.POST or None,
        actor=request.user,
        instance=routine,
        template=template,
        initial=initial if not routine else None,
    )
    today = timezone.localdate()
    schedule = (
        ScheduleForm(
            request.POST or None,
            prefix="schedule",
            initial={
                "start_date": today,
                "effective_from": today,
                "frequency": "WEEKLY",
                "interval": 1,
                "due_after_days": 0,
            },
        )
        if not routine
        else None
    )
    if request.method == "POST" and form.is_valid() and (schedule is None or schedule.is_valid()):
        try:
            item = routines.save_routine(
                request.user,
                form.cleaned_data,
                routine=routine,
                schedule_values=schedule.cleaned_data if schedule else None,
            )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, _("Routine updated.") if routine else _("Routine created."))
            return redirect("management:routine-detail", pk=item.pk)
    return render(
        request,
        "management/routine_form.html",
        {
            "form": form,
            "schedule_form": schedule,
            "task_templates": task_templates,
            "selected_template": template,
            "title": _("Edit routine") if routine else _("New routine"),
            "cancel_url": reverse("management:routine-detail", args=[pk])
            if pk
            else reverse("management:routine-list"),
        },
    )


@login_required
def routine_detail(request, pk):
    routine = get_object_or_404(routines.visible_routines(request.user), pk=pk)
    can_regenerate = routine.owner_id == request.user.pk and routine.state == "ACTIVE"
    if request.method == "POST" and request.POST.get("operation") == "generate":
        # The owner retries a failed generation now rather than waiting for the sweep (R3-PROC-08).
        if not can_regenerate:
            raise PermissionDenied
        result = routines.generate_all(routine.pk)
        routine.refresh_from_db()
        if routine.last_error:
            messages.error(request, routine.display_last_error)
        else:
            messages.success(
                request,
                ngettext(
                    "%(count)s occurrence generated.", "%(count)s occurrences generated.", result["generated"]
                )
                % {"count": result["generated"]},
            )
        return redirect("management:routine-detail", pk=pk)
    if request.method == "POST":
        try:
            routines.change_state(
                request.user, routine, request.POST.get("operation"), reason=request.POST.get("reason", "")
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, _("Routine updated."))
        return redirect("management:routine-detail", pk=pk)
    tasks = (
        task_queryset_for_user(request.user)
        .filter(routine_occurrence__routine=routine)
        .order_by("-routine_occurrence__nominal_date")
    )
    return render(
        request,
        "management/routine_detail.html",
        {
            "routine": routine,
            "preview": routines.preview(routine),
            "page_obj": Paginator(tasks, 30).get_page(request.GET.get("page")),
            "can_edit": has_action_capability(
                request.user, CapabilityCode.TASKS_MANAGE, "update", unit_id=str(routine.unit_id)
            ),
            "can_execute": has_action_capability(
                request.user, CapabilityCode.TASKS_MANAGE, "execute", unit_id=str(routine.unit_id)
            ),
            "can_regenerate": can_regenerate,
        },
    )


@login_required
def routine_schedule(request, pk):
    routine = get_object_or_404(routines.visible_routines(request.user), pk=pk)
    routines.require(request.user, routine)
    form = ScheduleForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            routines.save_routine(request.user, {}, routine=routine, schedule_values=form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            return redirect("management:routine-detail", pk=pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": _("New schedule version"),
            "cancel_url": reverse("management:routine-detail", args=[pk]),
        },
    )
