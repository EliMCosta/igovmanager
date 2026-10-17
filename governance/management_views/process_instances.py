"""Executions of executable processes: the process page's section, the instance pages and their
actions, and the connectors their HTTPS calls go through."""

import json
from collections import Counter
from types import SimpleNamespace

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import CapabilityCode, OrganizationUnit
from core.navigation import navigation_read_required
from core.permissions import has_action_capability, scope_queryset
from core.review import record_transition
from core.unit_scope import scope_url
from governance.bpms_models import (
    LIVE_STATES,
    ProcessConnector,
    ProcessIncident,
    ProcessInstance,
    ProcessStartTrigger,
    listed,
)
from governance.forms import StyledModelForm
from governance.management_views.common import _page, global_capabilities_required
from governance.models import ITProcess
from governance.services import bpms_engine as engine
from governance.services import bpms_events
from governance.services.audit_presentation import record_url
from governance.services.bpmn_ids import display_code
from governance.services.grc_journey import journey_url
from work.models import Task, TaskTemplate

# A process runs partly outside the platform when its model keeps steps the engine only passes through.
DOCUMENTARY = {"task", "manualTask"}
SENDS = {"sendTask", "intermediateThrowEvent"}


def _instances(user):
    """Whoever reads the process sees its instances (the process page's scope)."""
    return ProcessInstance.objects.filter(process__in=scope_queryset(ITProcess.objects.all(), user))


def _back(instance):
    return redirect("management:process-instance-detail", pk=instance.pk)


def _trigger_detail(trigger):
    """A message start's message; a record event in words, with the task template it is limited to."""
    if trigger.kind != ProcessStartTrigger.Kind.EVENT:
        return trigger.message_name
    detail = bpms_events.describe(trigger.object_type, trigger.message_name)
    if template := trigger.filter.get("template"):
        name = TaskTemplate.objects.filter(pk=template).values_list("name", flat=True).first() or template
        detail = f"{detail} · {name}"
    return detail


def execution_context(user, process):
    """The process page's #execution section."""
    live, pilot = engine.live_deployment(process), engine.pilot_deployment(process)
    if pilot == live:
        pilot = None
    if live is None and pilot:
        mode = gettext("Executed outside the platform; a pilot version is being tested")
    elif live is None:
        mode = gettext("Executed outside the platform")
    elif any(
        node["kind"] in DOCUMENTARY or (node["kind"] in SENDS and node["send"] is None)
        for node in live.graph["nodes"].values()
    ):
        mode = gettext("Partially executed by the platform")
    else:
        mode = gettext("Executed by the platform")
    deployment = live or pilot
    triggers = list(deployment.triggers.all()) if deployment else []
    for trigger in triggers:
        trigger.detail = _trigger_detail(trigger)
        if trigger.kind == ProcessStartTrigger.Kind.MESSAGE:  # where external senders post it
            trigger.endpoint = reverse("itprocess-messages", args=[process.pk])
    # ponytail: the start events offered are the live (else pilot) version's; a pilot with other
    # start events gets the engine's "choose a start event" error on a test run.
    starts = [
        (trigger.element_id, deployment.graph["nodes"][trigger.element_id]["name"] or trigger.element_id)
        for trigger in triggers
        if trigger.kind == ProcessStartTrigger.Kind.NONE
    ]
    blocker = engine.start_blocker(process, is_test=False)
    allow_test = not engine.start_blocker(process, is_test=True)
    instances = process.instances.all()  # the page already checked that the user reads the process
    return {
        "bpms": {
            "mode": mode,
            "live": live,
            "monitoring_key": f"itprocess:{process.pk}",
            "pilot": pilot,
            "triggers": triggers,
            "starts": starts,
            "can_start": bool(starts) and engine.can_start_manually(user, process),
            "blocker": blocker if not allow_test else "",
            "test_only": blocker if allow_test else "",
            "allow_test": allow_test,
            "instances": listed(instances)[:10],
            "open_incidents": ProcessIncident.objects.filter(
                instance__in=instances, state=ProcessIncident.State.OPEN
            ).count(),
        }
    }


@navigation_read_required("processes")
def instance_list(request: HttpRequest) -> HttpResponse:
    visible = _instances(request.user)
    processes = ITProcess.objects.filter(pk__in=visible.values("process_id")).order_by("code")
    tests = [("real", gettext("Real runs")), ("test", gettext("Test runs"))]
    incidents = [("open", gettext("With open incidents"))]
    values = {key: request.GET.get(key, "").strip() for key in ("q", "process", "state", "test", "incident")}
    controls = [
        search_filter("q", gettext("Business key"), values["q"]),
        choice_filter("process", gettext("Process"), values["process"], [(p.pk, str(p)) for p in processes]),
        choice_filter("state", gettext("Status"), values["state"], ProcessInstance.State.choices),
        choice_filter("test", gettext("Runs"), values["test"], tests),
        choice_filter("incident", gettext("Incidents"), values["incident"], incidents),
    ]
    queryset = visible
    if values["q"]:
        queryset = queryset.filter(business_key__icontains=values["q"])
    if values["process"] in {str(p.pk) for p in processes}:
        queryset = queryset.filter(process_id=values["process"])
    if values["state"] in ProcessInstance.State.values:
        queryset = queryset.filter(state=values["state"])
    if values["test"] in dict(tests):
        queryset = queryset.filter(is_test=values["test"] == "test")
    if values["incident"] == "open":
        queryset = queryset.filter(incidents__state=ProcessIncident.State.OPEN).distinct()
    page = _page(request, listed(queryset))
    return render(
        request,
        "management/process_instance_list.html",
        {
            "page": page,
            "can_read_catalog": True,
            "reference_tab": "instances",
            "can_manage_connectors": has_action_capability(
                request.user, CapabilityCode.PROCESSES_MANAGE, "update", unit_id=""
            ),
            **list_filter_context(
                clear_url=reverse("management:process-instance-list"),
                total=page.paginator.count,
                filter_id="process-instance-filters",
                controls=controls,
                active_labels=[
                    gettext("search: “{value0}”").format(value0=values["q"]) if values["q"] else None,
                    *(
                        dict(control["choices"]).get(control["value"])
                        for control in controls
                        if control["type"] == "select"
                    ),
                ],
            ),
        },
    )


def _variables(values):
    return [(key, json.dumps(value, ensure_ascii=False)) for key, value in sorted(values.items())]


@login_required
def instance_detail(request: HttpRequest, pk) -> HttpResponse:
    visible = _instances(request.user)
    instance = get_object_or_404(
        visible.select_related("process", "deployment__revision", "started_by"), pk=pk
    )
    process = instance.process
    tokens = list(instance.tokens.order_by("entered_at", "created_at"))
    tasks = {
        task.source_object_id: task
        for task in Task.objects.filter(
            source_type=engine.SOURCE, source_object_id__in=[str(token.pk) for token in tokens]
        )
    }
    for token in tokens:
        token.code = display_code(process, token.element_id)
        token.name = instance.element_name(token.element_id)
        token.task = tasks.get(str(token.pk)) if token.wait == "TASK" else None
    live = [token for token in tokens if token.state in LIVE_STATES]
    incidents = list(instance.incidents.order_by("-created_at"))
    waiting = {token.pk for token in live if token.state == "WAITING"}
    for incident in incidents:
        incident.code = display_code(process, incident.element_id)
        incident.name = instance.element_name(incident.element_id)
        incident.retryable = incident.token_id in waiting  # e.g. not a refused send: its path went on
    waits = list(instance.subscriptions.filter(active=True))
    for wait in waits:
        wait.code = display_code(process, wait.element_id)
    can_operate = engine.can_start_manually(request.user, process)
    return render(
        request,
        "management/process_instance_detail.html",
        {
            "instance": instance,
            "process": process,
            "title": process.name,
            "parent": visible.filter(pk=instance.parent_id).first(),
            "children": visible.filter(parent=instance),
            "subject_url": record_url(
                SimpleNamespace(object_type=instance.subject_type, object_id=instance.subject_id)
            ),
            "live": live,
            "history": [token for token in tokens if token.state not in LIVE_STATES],
            "variables": _variables(instance.variables) if can_operate else None,
            "waits": waits,
            "incidents": incidents,
            "can_cancel": can_operate and instance.state == ProcessInstance.State.RUNNING,
            "can_operate": can_operate,  # instance data and incident details are for the operators
            "editor_config": {
                "xml": instance.deployment.revision.xml,
                "editable": False,
                "overlays": dict(Counter(token.element_id for token in live)),
                "done": list(dict.fromkeys(token.element_id for token in tokens if token.state == "DONE")),
                "links": {
                    token.element_id: journey_url(
                        request, scope_url(request, reverse("management:task-detail", args=[token.task.pk]))
                    )
                    for token in live
                    if token.task
                },
            },
        },
    )


class StartForm(forms.Form):
    business_key = forms.CharField(max_length=120, required=False)
    test = forms.BooleanField(required=False)
    element = forms.CharField(max_length=255, required=False)


@login_required
@require_POST
def instance_start(request: HttpRequest, pk) -> HttpResponse:
    process = get_object_or_404(scope_queryset(ITProcess.objects.all(), request.user), pk=pk)
    form = StartForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(error for errors in form.errors.values() for error in errors))
        return redirect(reverse("management:process-detail", args=[process.pk]) + "#execution")
    # The engine's refusals (permission, blockers) come back as messages (ValidationErrorMiddleware).
    instance = engine.start(
        request.user,
        process,
        element_id=form.cleaned_data["element"] or None,
        business_key=form.cleaned_data["business_key"],
        is_test=form.cleaned_data["test"],
    )
    messages.success(request, gettext("Process instance started."))
    return _back(instance)


def _required(request, field):
    value = request.POST.get(field, "").strip()
    if not value:
        messages.error(request, gettext("Please state a justification."))
    return value


@login_required
@require_POST
def instance_cancel(request: HttpRequest, pk) -> HttpResponse:
    instance = get_object_or_404(_instances(request.user).select_related("process"), pk=pk)
    if not (reason := _required(request, "reason")):
        return _back(instance)
    engine.cancel(request.user, instance, reason=reason)
    messages.success(request, gettext("Process instance cancelled."))
    return _back(instance)


def _incident(request, pk):
    return get_object_or_404(
        ProcessIncident.objects.filter(instance__in=_instances(request.user)).select_related("instance"),
        pk=pk,
    )


@login_required
@require_POST
def incident_retry(request: HttpRequest, pk) -> HttpResponse:
    incident = _incident(request, pk)
    engine.retry(request.user, incident)
    messages.success(request, gettext("The step runs again."))
    return _back(incident.instance)


@login_required
@require_POST
def incident_resolve(request: HttpRequest, pk) -> HttpResponse:
    incident = _incident(request, pk)
    if not (note := _required(request, "note")):
        return _back(incident.instance)
    engine.resolve(request.user, incident, note=note)
    messages.success(request, gettext("Incident resolved."))
    return _back(incident.instance)


# Connectors ----------------------------------------------------------------------------------

manage_connectors = global_capabilities_required(CapabilityCode.PROCESSES_MANAGE, action="update")


class ProcessConnectorForm(StyledModelForm):
    """The secret is written, never shown: left blank on edit, the current one stays."""

    secret = forms.CharField(
        label=gettext_lazy("Secret"),
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text=gettext_lazy("Signs each call (HMAC-SHA256); at least 32 characters."),
    )

    class Meta:
        model = ProcessConnector
        fields = ["code", "name", "unit", "base_url", "secret", "enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        if not self.instance._state.adding:
            # Deployed models name the connector by its code, and its unit and URL are where it sends and
            # whose processes it serves: another destination is another connector.
            for name in ("code", "unit", "base_url"):
                self.fields[name].disabled = True
            # Read-only, so it stays what it was even when the unit was deactivated since.
            self.fields["unit"].queryset = OrganizationUnit.objects.filter(
                Q(active=True) | Q(pk=self.instance.unit_id)
            )
            self.fields["secret"].widget.attrs["placeholder"] = gettext(
                "Already set up — Leave blank to keep"
            )
        else:
            self.fields["secret"].required = True

    def clean_secret(self):
        return self.cleaned_data["secret"] or self.instance.secret


@manage_connectors
def connector_list(request: HttpRequest) -> HttpResponse:
    values = {key: request.GET.get(key, "").strip() for key in ("q", "status")}
    statuses = [("enabled", gettext("Enabled")), ("disabled", gettext("Disabled"))]
    controls = [
        search_filter("q", gettext("Code or name"), values["q"]),
        choice_filter("status", gettext("Status"), values["status"], statuses),
    ]
    connectors = ProcessConnector.objects.select_related("unit")
    if values["q"]:
        connectors = connectors.filter(Q(code__icontains=values["q"]) | Q(name__icontains=values["q"]))
    if values["status"] in dict(statuses):
        connectors = connectors.filter(enabled=values["status"] == "enabled")
    page = _page(request, connectors)
    return render(
        request,
        "management/process_connector_list.html",
        {
            "page": page,
            **list_filter_context(
                clear_url=reverse("management:process-connector-list"),
                total=page.paginator.count,
                filter_id="process-connector-filters",
                controls=controls,
                active_labels=[
                    gettext("search: “{value0}”").format(value0=values["q"]) if values["q"] else None,
                    dict(statuses).get(values["status"]),
                ],
            ),
        },
    )


@manage_connectors
def connector_edit(request: HttpRequest, pk=None) -> HttpResponse:
    connector = get_object_or_404(ProcessConnector, pk=pk) if pk else None
    stored = connector.secret if connector else None  # read before validation, which overwrites it
    form = ProcessConnectorForm(request.POST or None, instance=connector)
    if request.method == "POST" and form.is_valid():
        form.instance.created_by = form.instance.created_by or request.user
        with transaction.atomic():
            form.save()
            if connector and form.instance.secret != stored:  # the generic trail masks every secret
                record_transition(form.instance, request.user, "BPMS_CONNECTOR_SECRET_CHANGED")
        messages.success(request, gettext("Connector saved."))
        return redirect("management:process-connector-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Process connector"),
            "eyebrow": gettext("Processes"),
            "description": gettext(
                "An HTTPS destination that service tasks and sends call by its code; disable it instead of deleting it."
            ),
            "cancel_url": reverse("management:process-connector-list"),
        },
    )
