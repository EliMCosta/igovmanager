"""Executions of executable processes: the process page's section, the instance pages and their
actions, and the connectors their HTTPS calls go through."""

import secrets
from collections import Counter
from types import SimpleNamespace
from urllib.parse import urlencode

from django import forms
from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.fields.json import KT
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.audit import redact
from core.list_filters import choice_filter, filter_values, list_filter_context, search_filter
from core.models import AuditEvent, CapabilityCode, OrganizationUnit
from core.navigation import navigation_read_required
from core.permissions import (
    action_capability_candidates,
    apply_active_unit_scope,
    authorized_queryset,
    has_action_capability,
    read_capability_snapshot,
    scope_queryset,
    unit_tree_scope,
)
from core.review import record_transition
from core.scheduler import DATE_STARTS_AT
from core.unit_scope import scope_url
from governance.bpms_models import (
    LIVE_STATES,
    OPEN_STATES,
    ProcessConnector,
    ProcessDeployment,
    ProcessIncident,
    ProcessInstance,
    ProcessStartTrigger,
    ProcessSubscription,
    listed,
)
from governance.forms import FieldlessErrorsMixin, StyledModelForm
from governance.management_views.common import _page, global_capabilities_required
from governance.models import Contract, ITProcess
from governance.services import bpm, bpms_events, bpms_summary
from governance.services import bpms_engine as engine
from governance.services.audit_presentation import record_url
from governance.services.bpmn_ids import display_code
from governance.services.bpms_compile import project_problems
from governance.services.grc_journey import journey_url
from governance.services.institutional_risks import visible_risks
from work.flow_types import get_flow_type
from work.forms import add_custom_value_fields, pop_custom_values
from work.models import Task, TaskTemplate
from work.permissions import (
    can_view_project_summary,
    can_view_task,
    is_project_manager,
    project_queryset_for_user,
)

# A process runs partly outside the platform when its model keeps steps the engine only passes through.
DOCUMENTARY = {"task", "manualTask"}
SENDS = {"sendTask", "intermediateThrowEvent"}
Kind = ProcessIncident.Kind
# What to do about an open incident of each kind, said under it: plain sentences, without case data.
HINTS = {
    Kind.EXPRESSION: gettext_lazy(
        "A value or condition of this step could not be worked out from the case data: correct the data "
        "and Retry, or Resolve to end this path."
    ),
    Kind.NO_PATH: gettext_lazy(
        "No path's condition held and there is no default path: correct the data and Retry, or Resolve to "
        "end this path."
    ),
    Kind.SERVICE: gettext_lazy(
        "The step's action was refused for the reason above: fix it (the data, a person's roles, the other "
        "process), then Retry, or Resolve."
    ),
    Kind.HTTP: gettext_lazy(
        "The other system didn't accept the call: check the connector or the other system, then Retry."
    ),
    Kind.CALL: gettext_lazy(
        "The called process could not run or was stopped: once it can run, Retry, or Resolve to end this path."
    ),
    Kind.LOOP: gettext_lazy(
        "The model goes round without waiting for anything: Resolve to end this path, and fix the loop in a "
        "new version of the model."
    ),
    Kind.UNHANDLED_ERROR: gettext_lazy(
        "The instance ended on an error that no boundary event catches: Resolve once it is dealt with, and "
        "catch the error in a new version of the model if it can happen again."
    ),
    Kind.TASK_CANCELLED: gettext_lazy(
        "Retry opens the task again for its performers; Resolve ends this path."
    ),
    Kind.VARIABLES: gettext_lazy(
        "The case data was refused (too large, or named like a reserved variable): correct the variables "
        "and Retry, or Resolve to end this path."
    ),
    Kind.INTERNAL: gettext_lazy(
        "If it happens again, ask the platform administrator to look for the error in the log."
    ),
}


def readable_processes(user):
    return authorized_queryset(
        ITProcess.objects.all(),
        user,
        roles=action_capability_candidates(CapabilityCode.PROCESSES_MANAGE, "read"),
    )


def _instances(user, *, analysis: bool = False):
    """Whoever reads the process sees its instances (the process page's scope); the team of a project sees
    the instances started in it."""
    processes = readable_processes(user)
    projects = project_queryset_for_user(user, detail=True)
    if analysis:
        processes = apply_active_unit_scope(processes, user)
        projects = apply_active_unit_scope(projects, user)
    return ProcessInstance.objects.filter(Q(process__in=processes) | Q(project__in=projects))


def _back(instance):
    return redirect("management:process-instance-detail", pk=instance.pk)


def _trigger_detail(trigger):
    """A message start's message; a record event in words, with the task template it is limited to and its
    condition."""
    if trigger.kind != ProcessStartTrigger.Kind.EVENT:
        return trigger.message_name
    detail = bpms_events.describe(trigger.object_type, trigger.message_name)
    if template := trigger.filter.get("template"):
        name = TaskTemplate.objects.filter(pk=template).values_list("name", flat=True).first() or template
        detail = f"{detail} · {name}"
    if trigger.condition:
        detail = f"{detail} · " + gettext("when %(condition)s") % {"condition": trigger.condition}
    return detail


def _record_starts(triggers):
    """The record-event starts an operator may start by hand, for a chosen record."""
    return [
        trigger
        for trigger in triggers
        if trigger.kind == ProcessStartTrigger.Kind.EVENT and trigger.object_type in bpms_events.CATALOG
    ]


def start_records(user, process, trigger):
    """The records an operator may start ``trigger`` for: those of its type they read that its event reaches
    (a start explains why one it refuses, such as one its condition does not hold for, does not start), never
    the engine's tasks nor the tasks of another template; the latest updated first."""
    model = apps.get_model(trigger.object_type)
    records = engine.startable(trigger, bpm.related(user, model).filter(engine.in_reach(process)))
    return records.select_related(*bpms_events.CATALOG[trigger.object_type].related).order_by("-updated_at")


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
        # A date event is the daily bpms.date_starts job's (``start_dates``).
        trigger.daily = trigger.kind == ProcessStartTrigger.Kind.EVENT and trigger.message_name.startswith(
            "date:"
        )
    can_operate = engine.can_start_manually(user, process)
    # An operator starts a record event for a record: to pilot it, or to make up for a missed event.
    record_starts = _record_starts(triggers) if can_operate else []
    for trigger in record_starts:
        # ponytail: the latest 100 records, searched in the page; a search endpoint if older ones are needed
        trigger.records = [
            (record.pk, bpms_events.label_of(trigger.object_type, record))
            for record in start_records(user, process, trigger)[:100]
        ]
    blocker = engine.start_blocker(process, is_test=False)
    allow_test = not engine.start_blocker(process, is_test=True)
    manual_deployment = pilot if blocker and allow_test else deployment
    nodes = manual_deployment.graph["nodes"] if manual_deployment else {}
    starts = (
        [(key, nodes[key]["name"] or key) for key in engine.person_starts(manual_deployment)]
        if manual_deployment
        else []
    )
    start_fields = {}
    if can_operate and starts:
        forms_by_event = {key: nodes[key].get("form") for key, _ in starts}
        templates = {
            str(template.pk): template
            for template in TaskTemplate.objects.filter(
                pk__in={key for key in forms_by_event.values() if key}
            ).prefetch_related("task_fields")
        }
        start_fields = {
            key: [
                field.label for field in templates[form].task_fields.all() if field.active and field.required
            ]
            for key, form in forms_by_event.items()
            if form in templates
        }
    instances = process.instances.all()  # the page already checked that the user reads the process
    return {
        "bpms": {
            "mode": mode,
            "live": live,
            "monitoring_key": f"itprocess:{process.pk}",
            "pilot": pilot,
            "triggers": triggers,
            "date_starts_at": DATE_STARTS_AT,
            "starts": starts,
            "start_options": [
                {"id": key, "label": label, "required_fields": start_fields.get(key, [])}
                for key, label in starts
            ],
            "can_start": bool(starts) and can_operate,
            "can_operate": can_operate,  # instance titles name records: for the operators only
            "record_starts": record_starts,
            "blocker": blocker if not allow_test else "",
            "test_only": blocker if allow_test else "",
            "allow_test": allow_test,
            "can_prepare_pilot": (
                can_operate and not blocker and pilot is not None and bool(engine.person_starts(pilot))
            ),
            "instances": listed(instances)[:10],
            "running": instances.filter(state__in=OPEN_STATES).count(),
            # What the version the section is about will do, as its model page says.
            "summary": bpms_summary.describe(deployment.graph, unit=process.unit) if deployment else None,
            # The owner offers the version in force to projects, once it can run in one.
            "project_use": {
                "owner": (owner := user.pk == process.owner_id),
                "problems": project_problems(live.graph) if owner else [],
            }
            if live
            else None,
            # The kind of record it runs for (``start_in_context``), set on the process form.
            "runs_for": get_flow_type(process.flow_type) if process.flow_type else None,
            "open_incidents": ProcessIncident.objects.filter(
                instance__in=instances, state=ProcessIncident.State.OPEN
            ).count(),
        }
    }


@navigation_read_required("processes")
def instance_list(request: HttpRequest) -> HttpResponse:
    visible = _instances(request.user, analysis=True)
    processes = list(ITProcess.objects.filter(pk__in=visible.values("process_id")).order_by("code"))
    with unit_tree_scope(), read_capability_snapshot(request.user):  # the user's grants are read once
        operated = {row.pk for row in processes if engine.can_start_manually(request.user, row)}
    tests = [("real", gettext("Real runs")), ("test", gettext("Test runs"))]
    incidents = [("open", gettext("With open incidents"))]
    # A process reader lists the runs of projects they don't see: only the projects they see are offered.
    projects = (
        project_queryset_for_user(request.user, detail=True)
        .filter(pk__in=visible.values("project_id"))
        .order_by("code")
    )
    values = {
        key: request.GET.get(key, "").strip()
        for key in ("q", "process", "project", "context", "state", "test", "incident")
    }
    # The kinds of record the listed runs are for.
    contexts = [
        (code, str(flow_type.label) if (flow_type := get_flow_type(code)) else code)
        for code in sorted(set(visible.exclude(context="").values_list("context", flat=True).distinct()))
    ]
    controls = [
        search_filter("q", gettext("Reference"), values["q"]),
        choice_filter("process", gettext("Process"), values["process"], [(p.pk, str(p)) for p in processes]),
        choice_filter(
            "project",
            gettext("Project"),
            values["project"],
            [(p.pk, f"{p.code} · {p.title}") for p in projects],
        ),
        choice_filter("context", gettext("Runs for"), values["context"], contexts),
        choice_filter("state", gettext("Status"), values["state"], ProcessInstance.State.choices),
        choice_filter("test", gettext("Runs"), values["test"], tests),
        choice_filter("incident", gettext("Incidents"), values["incident"], incidents),
    ]
    queryset = visible
    if values["q"]:
        queryset = queryset.annotate(_search_label=KT("variables__record__label")).filter(
            Q(business_key__icontains=values["q"]) | Q(_search_label__icontains=values["q"]),
            process_id__in=operated,
        )
    if filter_values(request.GET, "process", allowed=[str(p.pk) for p in processes]):
        queryset = queryset.filter(
            process_id__in=filter_values(request.GET, "process", allowed=[str(p.pk) for p in processes])
        )
    if filter_values(request.GET, "project", allowed=[str(p.pk) for p in projects]):
        queryset = queryset.filter(
            project_id__in=filter_values(request.GET, "project", allowed=[str(p.pk) for p in projects])
        )
    if filter_values(request.GET, "context", allowed=dict(contexts)):
        queryset = queryset.filter(context__in=filter_values(request.GET, "context", allowed=dict(contexts)))
    if filter_values(request.GET, "state", allowed=ProcessInstance.State.values):
        queryset = queryset.filter(
            state__in=filter_values(request.GET, "state", allowed=ProcessInstance.State.values)
        )
    if filter_values(request.GET, "test", allowed=dict(tests)):
        queryset = queryset.filter(
            is_test__in=[value == "test" for value in filter_values(request.GET, "test", allowed=dict(tests))]
        )
    if values["incident"] == "open":
        queryset = queryset.filter(incidents__state=ProcessIncident.State.OPEN).distinct()
    page = _page(request, listed(queryset))
    for instance in page:
        instance.operated = instance.process_id in operated  # its title names a record: for its operators
    return render(
        request,
        "management/process_instance_list.html",
        {
            "page": page,
            "titles": any(instance.operated for instance in page),  # operators read the instance title
            "can_read_catalog": True,
            "reference_tab": "instances",
            "can_manage_connectors": can_manage_connectors(request.user),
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
    """(name, value, summary) of each variable, whole (with sensitive keys redacted): a text as written, Yes or
    No, — for null, a number as the reader writes it, and a record or a list as itself, which the page shows as
    JSON under ``summary``."""
    rows = []
    for key, value in sorted(redact(values).items()):
        if isinstance(value, (dict, list)):
            rows.append((key, value, gettext("Record") if isinstance(value, dict) else gettext("List")))
        elif isinstance(value, bool):
            rows.append((key, gettext("Yes") if value else gettext("No"), ""))
        else:
            rows.append((key, "—" if value is None else formats.localize(value), ""))
    return rows


def _schedule(instance):
    """The planned steps' rows: code, name, planned start and end, and its task's status."""
    from governance.services import bpms_plan

    found = bpms_plan.tasks(instance)
    try:
        planned = bpms_plan.dates(instance, found)
    except (KeyError, ValidationError):
        return []
    return [
        SimpleNamespace(
            code=display_code(instance.process, ident),
            name=instance.element_name(ident),
            start=start,
            end=end,
            status=found[ident].get_status_display() if ident in found else "",
        )
        for ident, (start, end) in planned.items()
    ]


@login_required
def instance_detail(request: HttpRequest, pk) -> HttpResponse:
    visible = _instances(request.user)
    instance = get_object_or_404(
        visible.select_related("process", "deployment__revision", "started_by", "project"), pk=pk
    )
    process = instance.process
    tokens = list(instance.tokens.order_by("entered_at", "created_at"))
    tasks = {
        task.source_object_id: task
        for task in Task.objects.filter(
            source_type=engine.SOURCE, source_object_id__in=[str(token.pk) for token in tokens]
        ).select_related("assignee")
    }
    can_operate = engine.can_start_manually(request.user, process)
    can_read_data = engine.can_read_data(request.user, instance)
    for token in tokens:
        token.code = display_code(process, token.element_id)
        token.name = instance.element_name(token.element_id)
        token.task = tasks.get(str(token.pk)) if token.wait == "TASK" else None
    live = [token for token in tokens if token.state in LIVE_STATES]
    # An operator or the project team reads a current task's title; its link when they may open it.
    for token in live:
        token.task_open = bool(
            token.task and (can_operate or instance.project_id) and can_view_task(request.user, token.task)
        )
    # The project team reads state, history and decisions; an incident's message is for the process's readers.
    reads_process = readable_processes(request.user).filter(pk=process.pk).exists()
    manages_project = bool(instance.project_id) and is_project_manager(request.user, instance.project)
    incidents = list(instance.incidents.order_by("-created_at"))
    waiting = {token.pk for token in live if token.state == "WAITING"}
    for incident in incidents:
        incident.code = display_code(process, incident.element_id)
        incident.name = instance.element_name(incident.element_id)
        incident.retryable = incident.token_id in waiting  # e.g. not a refused send: its path went on
        incident.hint = HINTS.get(incident.kind) if incident.state == ProcessIncident.State.OPEN else ""
        if incident.kind == ProcessIncident.Kind.TASK_CANCELLED and (
            task := tasks.get(str(incident.token_id))
        ):
            if can_view_task(request.user, task):
                incident.related_task = task
    waits = list(instance.subscriptions.filter(active=True))
    for wait in waits:
        wait.code = display_code(process, wait.element_id)
        if wait.kind == ProcessSubscription.Kind.EVENT:
            _record_wait(wait, can_operate)
    history = [token for token in tokens if token.state not in LIVE_STATES]
    last_activity = max(
        (token for token in history if token.left_at and str(token.pk) in tasks),
        key=lambda token: token.left_at,
        default=None,
    )
    if last_activity is None and instance.ended_at:
        last_activity = max(
            (token for token in history if token.left_at),
            key=lambda token: token.left_at,
            default=None,
        )
    return render(
        request,
        "management/process_instance_detail.html",
        {
            "instance": instance,
            "process": process,
            "title": process.name,
            "heading": instance.title if can_operate else "",  # what it is about names a record
            "parent": visible.filter(pk=instance.parent_id).first(),
            "children": visible.filter(parent=instance),
            "subject_url": _subject_url(request.user, instance) if can_operate else "",
            "live": live,
            "history": history,
            "last_activity": last_activity,
            "variables": _variables(instance.variables) if can_read_data else None,
            "can_read_data": can_read_data,  # the operators and the project manager
            "reads_process": reads_process,
            "waits": waits,
            "incidents": incidents,
            "open_incidents": [item for item in incidents if item.state == ProcessIncident.State.OPEN],
            "resolved_incidents": [
                item for item in incidents if item.state == ProcessIncident.State.RESOLVED
            ],
            "can_cancel": (can_operate or manages_project or engine.operates_context(request.user, instance))
            and instance.state in OPEN_STATES,
            # Its operators pause and resume it; a paused project's instance resumes with the project.
            "can_suspend": can_operate and instance.state == ProcessInstance.State.RUNNING,
            "can_resume": can_operate
            and instance.state == ProcessInstance.State.SUSPENDED
            and not (instance.project_id and instance.project.status == "PAUSED"),
            # Its operators may correct a variable only where Retry is offered, to run the step with it.
            "can_correct": can_operate
            and instance.state in OPEN_STATES
            and any(
                incident.retryable and incident.state == ProcessIncident.State.OPEN for incident in incidents
            ),
            "can_operate": can_operate,  # instance data and incident details are for the operators
            "schedule": _schedule(instance) if instance.planned else None,
            "editor_config": {
                "xml": instance.deployment.revision.xml,
                "editable": False,
                "overlays": dict(Counter(token.element_id for token in live)),
                # The elements passed and the flows taken to each element entered.
                "done": list(
                    dict.fromkeys(
                        [
                            *(token.element_id for token in tokens if token.state == "DONE"),
                            *(token.via_flow for token in tokens if token.via_flow),
                        ]
                    )
                ),
                "incidents": list(
                    dict.fromkeys(
                        incident.element_id
                        for incident in incidents
                        if incident.state == ProcessIncident.State.OPEN
                    )
                ),
                "links": {
                    token.element_id: journey_url(
                        request, scope_url(request, reverse("management:task-detail", args=[token.task.pk]))
                    )
                    for token in live
                    if token.task_open  # the others may not open the task
                },
            },
        },
    )


# Whoever may open the page of a record an instance is about, by the check that page makes; the other record
# types of the catalog have no page an instance links to (``record_url``).
OPENS = {
    "work.task": can_view_task,
    "work.project": can_view_project_summary,
    "governance.contract": lambda user, record: scope_queryset(
        Contract.objects.filter(pk=record.pk), user
    ).exists(),
    "governance.governancerisk": lambda user, record: visible_risks(user).filter(pk=record.pk).exists(),
}


def _subject_url(user, instance):
    """The page of the record the instance is about, when ``user`` may open it."""
    opens = OPENS.get(instance.subject_type)
    if not opens or not instance.subject_id:
        return ""
    try:
        record = apps.get_model(instance.subject_type).objects.filter(pk=instance.subject_id).first()
    except (ValueError, ValidationError):
        return ""
    if not record or not opens(user, record):
        return ""
    return record_url(SimpleNamespace(object_type=instance.subject_type, object_id=instance.subject_id))


def _record_wait(wait, can_operate):
    """A record-event wait in words; the record it waits for only for the operators."""
    object_type, _sep, pk = wait.correlation.partition(":")
    wait.event = bpms_events.describe(object_type, wait.message_name)
    if can_operate and object_type in bpms_events.CATALOG and pk:
        try:
            record = apps.get_model(object_type).objects.filter(pk=pk).first()
        except (ValueError, ValidationError):
            record = None
        wait.record = record and bpms_events.label_of(object_type, record)


def _start_record(user, process, element, pk, *, is_test: bool = False):
    """The record chosen for the record-event start ``element``, one the page offers it for; else 404."""
    deployment = (
        engine.start_deployment(process, is_test=is_test)
        or engine.live_deployment(process)
        or engine.pilot_deployment(process)
    )
    triggers = _record_starts(deployment.triggers.filter(element_id=element)) if deployment else []
    if not triggers:
        raise Http404
    try:
        return get_object_or_404(start_records(user, process, triggers[0]), pk=pk)
    except (ValueError, ValidationError) as exc:  # a malformed id
        raise Http404 from exc


class StartForm(FieldlessErrorsMixin, forms.Form):
    """A start by a person: its reference, a test run and the fields of its start's form (``cf_<key>``)."""

    business_key = forms.CharField(
        label=gettext_lazy("Reference (optional)"),
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"class": "ui-input"}),
        # Task titles and lists show it, and the audit trail keeps them past the retention purge.
        help_text=gettext_lazy(
            "Names the case in its tasks' titles, such as a protocol number. Don't use personal data."
        ),
    )
    test = forms.BooleanField(
        label=gettext_lazy("Test run"),
        required=False,
        widget=forms.HiddenInput,
        help_text=gettext_lazy(
            "Its tasks go to the real performers, titled “Test · …”; its notify steps reach only you, and its "
            "incidents also the process owner."
        ),
    )
    deployment = forms.UUIDField(required=False, widget=forms.HiddenInput)
    target_date = forms.DateField(
        label=gettext_lazy("Target date"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
    )

    def __init__(self, *args, fields=(), test_only=False, deployment=None, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["test"].required = test_only  # only a test run can start
        if not (deployment and engine._is_list_of_steps(deployment.graph)):
            self.fields.pop("target_date", None)
        self.form_fields = add_custom_value_fields(self, fields, None)
        self.responsibility_keys = []
        if deployment and engine.declared_responsibilities(deployment.graph):
            from governance.bpm_views import execution_choices

            offered = execution_choices(actor, deployment.process)
            pool_choices = [(f"user:{pk}", label) for pk, label in offered["users"]]
            pool_choices += [(f"role:{pk}", label) for pk, label in offered["task_roles"]]
            pool_choices += [(f"capability:{code}", label) for code, label in offered["capabilities"]]
            for key, item in engine.declared_responsibilities(deployment.graph).items():
                field = f"responsibility_{key}"
                self.responsibility_keys.append((key, field))
                empty = ("", gettext("Use default pool")) if item.get("default") else ("", "—")
                self.fields[field] = forms.ChoiceField(
                    label=item["name"],
                    choices=[empty, *pool_choices],
                    required=not item.get("default"),
                    widget=forms.Select(attrs={"class": "ui-select"}),
                )

    def clean(self):
        cleaned = super().clean()
        cleaned.setdefault("target_date", None)
        cleaned["variables"] = pop_custom_values(cleaned, self.form_fields)
        cleaned["responsibilities"] = {
            key: cleaned.pop(field) for key, field in self.responsibility_keys if cleaned.get(field)
        }
        return cleaned


@login_required
def instance_start(request: HttpRequest, pk) -> HttpResponse:
    """The page that starts the process at a start event a person starts (``?element=``, the only one by
    default): a reference, a test run and the fields of its form, whose values become the instance's
    variables; Start for this record posts here from the process page too."""
    process = get_object_or_404(readable_processes(request.user), pk=pk)
    engine.require_operator(request.user, process)
    if request.method == "POST" and "record" in request.POST:  # Start for this record
        element = request.POST.get("element", "")
        is_test = StartForm.base_fields["test"].to_python(request.POST.get("test"))
        subject = _start_record(request.user, process, element, request.POST["record"], is_test=is_test)
        # The engine's refusals (blockers, a record it would not start for) go back to the process page as
        # messages (ValidationErrorMiddleware).
        instance = engine.start(request.user, process, element_id=element, is_test=is_test, subject=subject)
        messages.success(
            request,
            gettext("Test instance started.") if is_test else gettext("Process instance started."),
        )
        return _back(instance)
    live = engine.start_deployment(process, is_test=False)
    test_deployment = engine.start_deployment(process, is_test=True)
    if request.method == "POST":
        is_test = StartForm.base_fields["test"].to_python(request.POST.get("test"))
    else:
        is_test = request.GET.get("test") == "1" or (live is None and test_deployment is not None)
    deployment = test_deployment if is_test else live
    alternate = live if is_test else test_deployment
    starts = engine.person_starts(deployment) if deployment else []
    element = request.GET.get("element") or (starts[0] if len(starts) == 1 else "")
    start_url = reverse("management:process-instance-start", args=[pk])
    mode_query = {"test": "1"} if is_test else {}
    links = []
    if alternate and (alternate_starts := engine.person_starts(alternate)):
        switch_query = {} if is_test else {"test": "1"}
        if element in alternate_starts:
            switch_query["element"] = element
        links.append(
            {
                "url": reverse("management:process-instance-start", args=[pk], query=switch_query),
                "label": gettext("Prepare live run") if is_test else gettext("Prepare test run"),
            }
        )
    title = gettext("Start test instance") if is_test else gettext("Start instance")
    page = {"process": process, "title": title, "heading_links": links}
    cancel_url = reverse("management:process-detail", args=[process.pk]) + "#execution"
    if deployment is None:
        return render(
            request,
            "management/form.html",
            {
                **page,
                "cancel_url": cancel_url,
                "description": engine.start_blocker(process, is_test=is_test),
                "guidance_only": True,
            },
        )
    nodes = deployment.graph["nodes"]
    if element not in starts:  # several: one link to each one's form
        event_links = [
            {
                "url": f"{start_url}?{urlencode({'element': ident, **mode_query})}",
                "label": nodes[ident]["name"] or ident,
            }
            for ident in starts
        ]
        return render(
            request,
            "management/form.html",
            {
                **page,
                "cancel_url": cancel_url,
                "description": gettext("Choose one of the start events that a person starts."),
                "heading_links": event_links + links,
                "guidance_only": True,
            },
        )
    form_id = nodes[element].get("form")  # the task template whose fields the start asks for
    template = TaskTemplate.objects.filter(pk=form_id).first() if form_id else None
    form = StartForm(
        request.POST if request.method == "POST" else None,
        initial={"test": is_test, "deployment": deployment.pk},
        fields=template.task_fields.filter(active=True) if template else (),
        test_only=live is None,
        deployment=deployment,
        actor=request.user,
    )
    if form.is_valid():
        try:
            instance = engine.start(
                request.user,
                process,
                element_id=element,
                variables=form.cleaned_data["variables"],
                business_key=form.cleaned_data["business_key"],
                is_test=is_test,
                responsibilities=form.cleaned_data["responsibilities"],
                target_date=form.cleaned_data["target_date"],
                expected_deployment_id=form.cleaned_data["deployment"],
            )
        except ValidationError as exc:  # such as a field named like a reserved variable, added since approval
            if getattr(exc, "code", None) == "deployment_changed":
                messages.warning(request, exc.message)
                url = f"{start_url}?{urlencode({'element': element, **mode_query})}"
                return redirect(scope_url(request, url))
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                gettext("Test instance started.") if is_test else gettext("Process instance started."),
            )
            return _back(instance)
    run_summary = bpms_summary.describe(deployment.graph, unit=process.unit)
    human_steps = [
        (row["name"] or row["code"], performer)
        for row in run_summary
        if nodes[row["code"]]["kind"] == "userTask"
        for label, performer in row["settings"]
        if label == gettext("Performer")
    ]
    return render(
        request,
        "management/process_start_form.html",
        {
            **page,
            "cancel_url": cancel_url,
            "form": form,
            "start_name": nodes[element]["name"] or element,
            "process_version": deployment.revision.semver,
            "run_summary": run_summary,
            "human_steps": human_steps,
            "form_warning": engine.start_blocker(process, is_test=False) if live is None else "",
            "submit_label": title,
            "is_test": is_test,
        },
    )


@login_required
@require_POST
def project_use(request: HttpRequest, pk) -> HttpResponse:
    """The process owner makes the version in force available for projects, or stops offering it: instances
    started already go on."""
    bpm.architecture.require_module("processes")
    process = get_object_or_404(readable_processes(request.user), pk=pk)
    if not has_action_capability(
        request.user,
        CapabilityCode.PROCESSES_MANAGE,
        "update",
        unit_id=str(process.unit_id),
    ):
        raise PermissionDenied
    if request.user.pk != process.owner_id:
        raise PermissionDenied(gettext("Only the process owner can offer its version to projects."))
    enable = request.POST.get("enable") == "1"
    with transaction.atomic():
        # The audit lock before any row lock (lock order). The deployment refuses save(): it is immutable but
        # for this flag.
        AuditEvent.lock_trail()
        process = ITProcess.objects.select_for_update().get(pk=process.pk)
        if request.user.pk != process.owner_id:
            raise PermissionDenied(gettext("Only the process owner can offer its version to projects."))
        live = engine.live_deployment(process)
        if live is None:
            raise ValidationError(gettext("This process has no executable version in force."))
        if enable and (problems := project_problems(live.graph)):
            raise ValidationError(problems)
        record_transition(live, request.user, "BPMS_PROJECT_USE_CHANGED", metadata={"project_use": enable})
        ProcessDeployment.objects.filter(pk=live.pk).update(project_use=enable)
    messages.success(
        request,
        gettext("The version in force is available for projects.")
        if enable
        else gettext("The version in force is no longer offered to projects; started runs go on."),
    )
    return redirect(reverse("management:process-detail", args=[process.pk]) + "#execution")


def _required(request, field):
    value = request.POST.get(field, "").strip()
    if not value:
        messages.error(request, gettext("Please state a justification."))
    return value


@login_required
@require_POST
def instance_cancel(request: HttpRequest, pk) -> HttpResponse:
    instance = get_object_or_404(_instances(request.user).select_related("process", "project"), pk=pk)
    if not engine.operates_context(request.user, instance):
        engine.require_operator_or_manager(request.user, instance)
    if not (reason := _required(request, "reason")):
        return _back(instance)
    engine.cancel(request.user, instance, reason=reason)
    messages.success(request, gettext("Process instance cancelled."))
    return _back(instance)


@login_required
@require_POST
def instance_suspend(request: HttpRequest, pk) -> HttpResponse:
    instance = get_object_or_404(_instances(request.user).select_related("process"), pk=pk)
    engine.require_operator(request.user, instance.process)
    if not (reason := _required(request, "reason")):
        return _back(instance)
    engine.suspend(request.user, instance, reason=reason)
    messages.success(request, gettext("Process instance suspended."))
    return _back(instance)


@login_required
@require_POST
def instance_resume(request: HttpRequest, pk) -> HttpResponse:
    instance = get_object_or_404(_instances(request.user).select_related("process"), pk=pk)
    engine.require_operator(request.user, instance.process)
    if not (reason := _required(request, "reason")):
        return _back(instance)
    engine.resume(request.user, instance, reason=reason)
    messages.success(request, gettext("Process instance resumed."))
    return _back(instance)


@login_required
@require_POST
def instance_correct(request: HttpRequest, pk) -> HttpResponse:
    """Correct a variable of an instance an open incident holds, before Retry (the engine's refusals come back
    as messages)."""
    instance = get_object_or_404(_instances(request.user).select_related("process"), pk=pk)
    engine.require_operator(request.user, instance.process)
    if not (reason := _required(request, "reason")):
        return _back(instance)
    engine.correct_variable(
        request.user,
        instance,
        name=request.POST.get("name", "").strip(),
        text=request.POST.get("value", ""),
        reason=reason,
    )
    messages.success(request, gettext("Variable corrected: Retry runs the step with it."))
    return _back(instance)


def _incident(request, pk):
    return get_object_or_404(
        ProcessIncident.objects.filter(instance__in=_instances(request.user)).select_related(
            "instance__process"
        ),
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
    engine.require_operator(request.user, incident.instance.process)
    if not (note := _required(request, "note")):
        return _back(incident.instance)
    engine.resolve(request.user, incident, note=note)
    messages.success(request, gettext("Incident resolved."))
    return _back(incident.instance)


# Connectors ----------------------------------------------------------------------------------

manage_connectors = global_capabilities_required(CapabilityCode.PROCESSES_MANAGE, action="update")


def can_manage_connectors(user) -> bool:
    """The rule of ``manage_connectors``: process managers with institution-wide reach."""
    return has_action_capability(user, CapabilityCode.PROCESSES_MANAGE, "update", unit_id="")


class ProcessConnectorForm(StyledModelForm):
    """The secret is shown once, generated, when the connector is created; then written, never shown: left
    blank on edit, the current one stays."""

    secret = forms.CharField(
        label=gettext_lazy("Secret"),
        required=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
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
            secret = self.fields["secret"]
            secret.required, secret.initial = True, secrets.token_urlsafe(32)  # 43 characters
            secret.widget = forms.TextInput(attrs={**secret.widget.attrs, "autocomplete": "off"})
            secret.help_text = gettext_lazy(
                "Copy it now and configure it in the other system; it won't be shown again."
            )

    def clean_secret(self):
        return self.cleaned_data["secret"] or self.instance.secret


def filter_connectors(params):
    """Connectors filtered as their page filters them; the page and its API share it."""
    values = {key: params.get(key, "").strip() for key in ("q", "status")}
    statuses = [("enabled", gettext("Enabled")), ("disabled", gettext("Disabled"))]
    connectors = ProcessConnector.objects.select_related("unit")
    if values["q"]:
        connectors = connectors.filter(Q(code__icontains=values["q"]) | Q(name__icontains=values["q"]))
    if filter_values(params, "status", allowed=dict(statuses)):
        connectors = connectors.filter(
            enabled__in=[
                value == "enabled" for value in filter_values(params, "status", allowed=dict(statuses))
            ]
        )
    return connectors, values, statuses


@manage_connectors
def connector_list(request: HttpRequest) -> HttpResponse:
    connectors, values, statuses = filter_connectors(request.GET)
    controls = [
        search_filter("q", gettext("Code or name"), values["q"]),
        choice_filter("status", gettext("Status"), values["status"], statuses),
    ]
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
@never_cache
def connector_edit(request: HttpRequest, pk=None) -> HttpResponse:
    connector = get_object_or_404(ProcessConnector, pk=pk) if pk else None
    stored = connector.secret if connector else None  # read before validation, which overwrites it
    form = ProcessConnectorForm(request.POST or None, instance=connector)
    if request.method == "POST" and form.is_valid():
        form.instance.created_by = form.instance.created_by or request.user
        with transaction.atomic():
            AuditEvent.lock_trail()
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
