"""Execution monitoring pages under Portfolio › Processes."""

from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import wraps
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import CharField, Count, Q, Value
from django.db.models.functions import Cast, Replace
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from core.list_filters import choice_filter, filter_options, filter_values, list_filter_context, search_filter
from core.models import AuditEvent, CapabilityCode
from core.navigation import can_read_navigation
from core.permissions import authorized_queryset, has_action_capability
from governance import process_reference as reference
from governance.bpms_models import OPEN_STATES, ProcessInstance
from governance.management_views.common import _page
from governance.models import (
    ExecutionCoverage,
    ExecutionState,
    GuidingDocumentRevision,
    ICTPlanRevision,
    IndicatorMeasurement,
    IndicatorOperationalSource,
    MeasurementState,
    OperationalMeasure,
    PerformanceIndicator,
    ProcessEvent,
    ProcessExecution,
    ProcessIncident,
)
from governance.process_links import documentation_allowed, linked_process_ids
from governance.services import bpm, bpms_projection
from governance.services import process_execution as monitoring
from work.flow_models import ScheduleStatus
from work.flow_types import get_flow_type
from work.permissions import project_queryset_for_user

DEFAULT_DAYS = 90
INDICATOR_ROLES = (CapabilityCode.INDICATORS_MANAGE, CapabilityCode.INDICATORS_REVIEW)


class PeriodForm(forms.Form):
    start = forms.DateField(label=_("From"), widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label=_("To"), widget=forms.DateInput(attrs={"type": "date"}))

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            raise ValidationError(gettext("The start of the period must precede its end."))
        return data


def can_read_monitoring(user) -> bool:
    """Catalog readers, or readers of at least one instrumented workflow's records."""
    return bool(can_read_navigation(user, "processes") or monitoring.readable_processes(user))


def monitoring_read_required(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not can_read_monitoring(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def _period(request) -> tuple[date, date, PeriodForm]:
    today = timezone.localdate()
    initial = {"start": today - timedelta(days=DEFAULT_DAYS - 1), "end": today}
    start_raw = request.GET.get("start", "").strip()
    end_raw = request.GET.get("end", "").strip()
    if start_raw or end_raw:
        if not start_raw:
            try:
                parsed_end = date.fromisoformat(end_raw)
                start_default = (parsed_end - timedelta(days=DEFAULT_DAYS - 1)).isoformat()
            except (ValueError, OverflowError):
                start_default = initial["start"].isoformat()
        else:
            start_default = start_raw
        data = {
            "start": start_default,
            "end": end_raw or initial["end"].isoformat(),
        }
        form = PeriodForm(data, initial=initial)
        if form.is_valid():
            return form.cleaned_data["start"], form.cleaned_data["end"], form
    else:
        form = PeriodForm(None, initial=initial)
    return initial["start"], initial["end"], form


def _require_process(request, key) -> dict:
    """The monitored process's ``monitoring.source``, if the user reads its executions."""
    found = monitoring.source(key)
    if found is None:
        raise Http404
    if key not in monitoring.readable_processes(request.user):
        raise PermissionDenied
    return found


def _activity_names(found) -> dict[str, str]:
    return {node: row["name"] for node, row in found["nodes"].items()}


def _operates_executable(user, key: str) -> bool:
    if not key.startswith(monitoring.EXECUTABLE):
        return True
    from governance.models import ITProcess
    from governance.services import bpms_engine

    process = ITProcess.objects.filter(pk=key.removeprefix(monitoring.EXECUTABLE)).first()
    return bool(process and bpms_engine.can_start_manually(user, process))


def _catalog_access(request):
    return {"can_read_catalog": can_read_navigation(request.user, "processes")}


def _catalog_matrix(user):
    catalog_reader = can_read_navigation(user, "processes")
    rows = []
    for entry in reference.entries().values():
        if entry["level"] != "PROCESS":
            continue
        if not catalog_reader and not documentation_allowed(user, entry):
            continue
        if entry["key"] in monitoring.PARTIAL:  # also when its observable part is monitored
            status, note = "PARTIAL", monitoring.PARTIAL[entry["key"]]
        elif entry["key"] in monitoring.BY_PROCESS:
            status, note = ("VOLUME" if monitoring.counted_by_volume(entry["key"]) else "INSTRUMENTED"), ""
        else:
            status, note = "PENDING", ""
        rows.append({"entry": reference.localized(entry), "status": status, "note": note})
    return sorted(
        rows, key=lambda row: [int(part) for part in row["entry"]["code"].split("-")[-1].split(".")]
    )


HEALTH = {
    "attention": _("Needs attention"),
    "ok": _("No deviation"),
    "quiet": _("Nothing observed yet"),
}


def _health(figures) -> str:
    if figures["volume"]:
        return "ok" if figures["operations"] else "quiet"
    if figures["overdue"] or figures["divergent"] or figures.get("open_incidents"):  # the last: executable
        return "attention"
    return "ok" if figures["observed_since"] else "quiet"


def _runs_of(executions):
    """The process instances behind ``executions``, as a subquery."""
    if connection.vendor == "postgresql":
        return ProcessInstance.objects.annotate(_subject=Cast("pk", CharField())).filter(
            _subject__in=executions.values("subject_id")
        )
    return ProcessInstance.objects.filter(
        pk__in=executions.annotate(_hex=Replace("subject_id", Value("-"), Value(""))).values("_hex")
    )


def _executions_of(executions, instances):
    """``executions`` narrowed to those of ``instances``, as a subquery."""
    if connection.vendor == "postgresql":
        return executions.filter(
            subject_id__in=instances.annotate(_subject=Cast("pk", CharField())).values("_subject")
        )
    return executions.annotate(_hex=Replace("subject_id", Value("-"), Value(""))).filter(
        _hex__in=instances.values("pk")
    )


def _engine_scope(request, key, queryset):
    """An executable process's executions by project and by the kind of record its runs are for: the filters
    offered (only the projects the user sees), the executions they keep, and the schedule and open incidents of
    the runs they keep. ``queryset`` is already in the user's scope, so are the runs."""
    instances = _runs_of(queryset)
    projects = [
        (str(project.pk), f"{project.code} · {project.title}")
        for project in project_queryset_for_user(request.user, detail=True)
        .filter(pk__in=instances.values("project_id"))
        .order_by("code")
    ]
    contexts = [
        (code, str(flow_type.label) if (flow_type := get_flow_type(code)) else code)
        for code in sorted(set(instances.exclude(context="").values_list("context", flat=True)))
    ]
    values = {}
    if selected_projects := filter_values(request.GET, "project", allowed=dict(projects)):
        project = selected_projects[-1]
        instances, values["project"] = (
            instances.filter(project_id__in=filter_values(request.GET, "project", allowed=dict(projects))),
            project,
        )
    if selected_contexts := filter_values(request.GET, "context", allowed=dict(contexts)):
        context = selected_contexts[-1]
        instances, values["context"] = (
            instances.filter(context__in=filter_values(request.GET, "context", allowed=dict(contexts))),
            context,
        )
    if values:
        queryset = _executions_of(queryset, instances)
    open_runs = instances.filter(state__in=OPEN_STATES)
    schedule = Counter(
        open_runs.filter(state=ProcessInstance.State.RUNNING).values_list("schedule_status", flat=True)
    )
    incidents_url = (
        reverse("management:process-instance-list")
        + "?"
        + urlencode(
            {"process": key.removeprefix(monitoring.EXECUTABLE), "incident": "open", "test": "real"}
            | {
                name: filter_values(
                    request.GET, name, allowed=dict(projects if name == "project" else contexts)
                )
                for name in values
            },
            doseq=True,
        )
    )
    return queryset, {
        "projects": projects,
        "contexts": contexts,
        "values": values,
        "query": f"&{urlencode(values)}" if values else "",  # appended to the links to the executions
        # A suspended run is paused, never late: its schedule is not counted while it waits.
        "schedule_rows": [(label, schedule[status]) for status, label in ScheduleStatus.choices],
        "paused": open_runs.filter(state=ProcessInstance.State.SUSPENDED).count(),
        "incidents": ProcessIncident.objects.filter(
            instance__in=instances, instance__is_test=False, state=ProcessIncident.State.OPEN
        ).count(),
        "incidents_url": incidents_url,
    }


def overview_data(request) -> dict:
    """Every catalog workflow by category: how it is observed and, where the reader may see it, its health,
    filtered as the monitoring page filters it; the page and its API share it."""
    start, end, form = _period(request)
    figures = monitoring.panel(request.user, start, end)
    owners = monitoring.owners(request.user)
    names = {
        user.pk: user.get_full_name() or user.get_username()
        for user in get_user_model().objects.filter(pk__in={pk for found in owners.values() for pk in found})
    }
    entries = reference.entries()
    matrix = _catalog_matrix(request.user)
    rows = []
    for row in matrix:
        key = row["entry"]["key"]
        group = entries[entries[key]["parent"]]
        row["category"] = reference.localized(entries[group["parent"]])
        row["figures"] = figures.get(key)
        row["health"] = _health(row["figures"]) if row["figures"] else ""
        row["owners"] = sorted(names[pk] for pk in owners.get(key, ()) if pk in names)
        row["mine"] = request.user.pk in owners.get(key, ())
        rows.append(row)
    executable = {"key": "executable", "name": gettext("Executable processes")}
    processes = monitoring.executable_processes(bpm.processes(request.user)).order_by("code")
    # The open incidents of each process's real runs, as monitoring counts no test run.
    incidents = dict(
        ProcessIncident.objects.filter(
            state=ProcessIncident.State.OPEN, instance__is_test=False, instance__process__in=processes
        )
        .values("instance__process")
        .annotate(total=Count("pk"))
        .values_list("instance__process", "total")
    )
    for process in processes:
        key = f"{monitoring.EXECUTABLE}{process.pk}"
        if key in figures:
            figures[key]["open_incidents"] = incidents.get(process.pk, 0)
        rows.append(
            {
                "entry": {"key": key, "code": process.code, "name": process.name},
                "process_id": process.pk,  # its instances with open incidents are listed apart
                "status": "INSTRUMENTED",
                "note": "",
                "category": executable,
                "figures": figures.get(key),
                "health": _health(figures[key]) if key in figures else "",
                "owners": sorted(names[pk] for pk in owners.get(key, ()) if pk in names),
                "mine": request.user.pk in owners.get(key, ()),
            }
        )
    categories = {row["category"]["key"]: row["category"]["name"] for row in rows}
    filters = {
        "category": (filter_values(request.GET, "category", allowed=categories) or [""])[-1],
        "health": (filter_values(request.GET, "health", allowed=HEALTH) or [""])[-1],
        "mine": request.GET.get("mine") == "1",
    }
    shown = [
        row
        for row in rows
        if (
            not filters["category"]
            or row["category"]["key"] in filter_values(request.GET, "category", allowed=categories)
        )
        and (not filters["health"] or row["health"] in filter_values(request.GET, "health", allowed=HEALTH))
        and (not filters["mine"] or row["mine"])
    ]
    grouped = {}
    for row in shown:
        grouped.setdefault(row["category"]["key"], {"category": row["category"], "rows": []})["rows"].append(
            row
        )
    return {
        "groups": list(grouped.values()),
        "categories": categories,
        "health_choices": HEALTH,
        "filters": filters,
        "attention": sum(row["health"] == "attention" for row in rows),
        "matrix_counts": {
            status: sum(row["status"] == status for row in matrix)
            for status in ("INSTRUMENTED", "VOLUME", "PARTIAL", "PENDING")
        },
        "period_form": form,
        "start": start,
        "end": end,
        **monitoring.freshness(),
    }


@monitoring_read_required
def overview(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "management/process_monitoring_overview.html",
        {"reference_tab": "monitoring", **_catalog_access(request), **overview_data(request)},
    )


def _chart(series, value_key, *, target=None, width=720, height=160):
    """Bar geometry for a single-series monthly chart; months without data are gaps, not zero bars."""
    values = [row[value_key] for row in series if row[value_key] is not None]
    top = max([*values, target or 0, 1])
    slot = width / max(len(series), 1)
    bars = []
    for index, row in enumerate(series):
        value = row[value_key]
        bar = {"row": row, "value": value, "x": index * slot + slot * 0.2, "width": slot * 0.6}
        if value is not None:
            bar["height"] = max(value / top * (height - 20), 1)
            bar["y"] = height - bar["height"]
        bars.append(bar)
    target_y = height - target / top * (height - 20) if target is not None else None
    return {
        "bars": bars,
        "width": width,
        "height": height,
        "total_height": height + 24,
        "label_y": height + 16,
        "gap_y": height - 4,
        "target_y": target_y,
        "target_label_y": target_y - 4 if target_y is not None else None,
        "target": target,
    }


def _institutional(request, key):
    """Indicators of linked organizational processes, with approved history and a live check."""
    visible = bpm.processes(request.user)
    indicators = (
        authorized_queryset(PerformanceIndicator.objects.all(), request.user, roles=INDICATOR_ROLES)
        .filter(process_id__in=linked_process_ids(visible, key), active=True)
        .select_related("process", "operational_source", "unit_of_measure")
    )
    rows = []
    for indicator in indicators:
        source = getattr(indicator, "operational_source", None)
        other_workflow = ""
        if source and (effective := source.workflow_key or indicator.process.reference_key) != key:
            other_workflow = (monitoring.source(effective) or {}).get("name", effective)
            source = None
        approved = list(
            IndicatorMeasurement.objects.filter(indicator=indicator, state=MeasurementState.APPROVED)
            .filter(Q(computation__isnull=True) | Q(computation__process_key=key))
            .select_related("computation")
            .order_by("-period_end")[:6]
        )
        latest = approved[0] if approved else None
        check = None
        if latest and hasattr(latest, "computation"):
            check = monitoring.recomputed(latest.computation, indicator.process)
        rows.append(
            {
                "indicator": indicator,
                "source": source,
                "other_workflow": other_workflow,
                "approved": approved,
                "check": check,
                "can_measure": source is not None
                and has_action_capability(
                    request.user,
                    CapabilityCode.INDICATORS_MANAGE,
                    "create",
                    unit_id=str(indicator.unit_id or ""),
                )
                and any(
                    has_action_capability(request.user, role, "read", unit_id=str(indicator.process.unit_id))
                    for role in monitoring.instrumented(key).roles
                ),
                "can_link": has_action_capability(
                    request.user,
                    CapabilityCode.INDICATORS_MANAGE,
                    "update",
                    unit_id=str(indicator.unit_id or ""),
                ),
            }
        )
    return rows


def _improvement(user, key, summary, started) -> dict | None:
    """A deviation in the period offers an improvement of the organizational processes the workflow supports."""
    measures = summary["measures"]
    compliance = measures[OperationalMeasure.DEADLINE_COMPLIANCE]["value"]
    rework = measures[OperationalMeasure.REWORK_RATE]["value"]
    if not started or not (summary["overdue"] or (compliance is not None and compliance < 100) or rework):
        return None
    processes = [
        process
        for process in bpm.processes(user).order_by("name")
        if monitoring.supports(process, key)
        and has_action_capability(user, bpm.CAP, "create", unit_id=str(process.unit_id))
    ]
    if not processes:
        return None
    return {
        "processes": processes,
        "measures": [
            (value, label)
            for value, label in OperationalMeasure.choices
            if measures[value]["value"] is not None
        ],
        # The measure that shows the deviation: missed targets, returns, or else the slow tail of cycle time.
        "selected": OperationalMeasure.DEADLINE_COMPLIANCE
        if compliance is not None and compliance < 100
        else OperationalMeasure.REWORK_RATE
        if rework
        else OperationalMeasure.CYCLE_P90,
    }


def _volume_data(request, key, entry) -> dict:
    start, end, form = _period(request)
    volume = monitoring.volume(monitoring.operations(request.user, key), start, end)
    counted = {tally.task for tally in monitoring.BY_PROCESS[key].tallies}
    tasks, per_activity = [], {}
    for activity in reference.children(key):
        for task in reference.children(activity["key"]):
            count = volume["by_task"].get(task["key"], 0)
            tasks.append(
                {"name": reference.localized(task)["name"], "count": count, "counted": task["key"] in counted}
            )
            node = activity["key"].removeprefix(f"{key}-")
            per_activity[node] = per_activity.get(node, 0) + count
    nodes = {node["id"]: node for node in reference.get(key).get("nodes", [])}
    overlays = {
        monitoring.element_id(nodes[node]): count
        for node, count in per_activity.items()
        if count and node in nodes
    }
    return {
        "counted_by_volume": True,
        "entry": entry,
        "key": key,
        "volume": volume,
        "tasks": tasks,
        "chart": _chart(volume["series"], "count"),
        "overlays": overlays,
        "period_form": form,
        "start": start,
        "end": end,
        **monitoring.freshness(),
    }


def process_data(request, key) -> tuple[dict, dict]:
    """A monitored workflow's page data, counted by volume or by executions, for whoever reads its executions
    (404 for an unknown key, 403 otherwise); the page and its API share it. Returns ``monitoring.source`` and
    the data; the diagram itself is left to the page, which draws ``overlays`` on it."""
    found = _require_process(request, key)
    entry = found["entry"]
    if monitoring.counted_by_volume(key):
        return found, _volume_data(request, key, entry)
    start, end, form = _period(request)
    queryset = monitoring.executions(request.user, key)
    engine_scope = None
    if key.startswith(monitoring.EXECUTABLE):
        queryset, engine_scope = _engine_scope(request, key, queryset)
    targets = monitoring.targets(key)
    summary = monitoring.summary(queryset, start, end, targets=targets)
    stays = monitoring.stays(queryset, start, end, targets=targets)
    names = _activity_names(found)
    for row in stays:
        row["name"] = names.get(row["activity"], row["activity"])
    mapped = found["activities"]
    target_fields = [
        {"activity": "", "name": gettext("Whole execution"), "days": targets.get("")},
        *(
            {"activity": activity, "name": names.get(activity, activity), "days": targets.get(activity)}
            for activity in mapped
        ),
    ]
    series = monitoring.monthly_series(queryset)
    institutional = _institutional(request, key)
    cycle_target = next(
        (
            float(row["indicator"].target_value)
            for row in institutional
            if row["source"] and row["source"].measure == OperationalMeasure.CYCLE_MEDIAN
        ),
        None,
    )
    definition = monitoring.definition_for(key)
    # Ids come from the current nodes: the activities stored with an older definition may predate them.
    nodes = found["nodes"]
    overlays = {
        monitoring.element_id(nodes[row["activity"]]): row["queue"]
        for row in stays
        if row["queue"] and row["activity"] in nodes
    }
    today = timezone.localdate()
    last_month = today.replace(day=1) - timedelta(days=1)
    return found, {
        "counted_by_volume": False,
        "entry": entry,
        "key": key,
        "summary": summary,
        "engine_scope": engine_scope,
        "stays": stays,
        # Beside the diagram, as text: its badges are not readable by everyone (R3-PROC-10).
        "waiting": [row for row in stays if row["queue"]],
        "series": series,
        "completed_chart": _chart(series, "completed"),
        "cycle_chart": _chart(series, "median", target=cycle_target),
        "institutional": institutional,
        "measure_choices": OperationalMeasure.choices,
        "default_period": (last_month.replace(day=1), last_month),
        "rework_definition": monitoring.instrumented(key).rework_definition,
        "target_fields": target_fields,
        "can_set_targets": monitoring.can_set_targets(request.user),
        "improvement": _improvement(request.user, key, summary, end <= today),
        "definition": definition,
        "overlays": overlays,
        "period_form": form,
        "start": start,
        "end": end,
        "unobserved": monitoring.unobserved(request.user, key).count(),
        **monitoring.freshness(),
    }


@monitoring_read_required
def process(request: HttpRequest, key: str) -> HttpResponse:
    found, data = process_data(request, key)
    if data["counted_by_volume"]:
        template = "management/process_monitoring_volume.html"
        xml = reference.localized(reference.snapshot(key)).get("xml", "")
    else:
        template, xml = "management/process_monitoring_detail.html", found["diagram"]()
    return render(
        request,
        template,
        {
            "reference_tab": "monitoring",
            **_catalog_access(request),
            "monitoring_tab": "overview",
            **data,
            "editor_config": {"xml": xml, "editable": False, "overlays": data["overlays"]},
        },
    )


FILTER_STATES = {state.value for state in ExecutionState}


def execution_list_data(request, key) -> dict:
    """A workflow's executions filtered as its executions page filters them, newest activity first, for whoever
    reads them (404 for an unknown or volume-counted key, 403 otherwise); the page and its API share it.
    Returns the queryset, the applied filters, the activities a case can wait in, the engine scope (executable
    processes), the measure drill, if any, and the activity names."""
    found = _require_process(request, key)
    if monitoring.counted_by_volume(key):
        raise Http404  # no cases to list
    queryset = monitoring.executions(request.user, key).select_related("unit")
    engine_scope = None
    if key.startswith(monitoring.EXECUTABLE):
        queryset, engine_scope = _engine_scope(request, key, queryset)
    names = _activity_names(found)
    # Only activities some event enters can hold a queue; gateways and events never do.
    targets = set(found["activities"])
    waiting = {activity: name for activity, name in names.items() if activity in targets}
    filters = {}
    if selected_states := filter_values(request.GET, "state", allowed=FILTER_STATES):
        state = selected_states[-1]
        queryset, filters["state"] = (
            queryset.filter(state__in=filter_values(request.GET, "state", allowed=FILTER_STATES)),
            state,
        )
    if selected_activities := filter_values(request.GET, "activity", allowed=waiting):
        activity = selected_activities[-1]
        queryset = queryset.filter(
            state=ExecutionState.RUNNING,
            occurrences__activity__in=filter_values(request.GET, "activity", allowed=waiting),
            occurrences__exited_at__isnull=True,
        ).distinct()
        filters["activity"] = activity
    if selected_coverage := filter_values(request.GET, "coverage", allowed=ExecutionCoverage.values):
        queryset, filters["coverage"] = (
            queryset.filter(coverage__in=selected_coverage),
            selected_coverage[-1],
        )

    def filter_attention(rows, value):
        if value == "divergent":
            return rows.exclude(divergence="")
        if value == "rework":
            return rows.filter(rework_count__gt=0)
        if value == "overdue":
            return monitoring.overdue(rows, monitoring.targets(key))
        return rows

    allowed_attention = ("divergent", "rework", "overdue")
    queryset = filter_options(
        queryset, request.GET, "attention", "", filter_attention, allowed=allowed_attention
    )
    selected_attention = filter_values(request.GET, "attention", allowed=allowed_attention)
    filters["attention"] = selected_attention[-1] if selected_attention else ""
    operates = _operates_executable(request.user, key)
    if q := request.GET.get("q", "").strip():
        filters["q"] = q
        if operates:
            queryset = queryset.filter(subject_label__icontains=q)
        elif q.lower() not in found["entry"]["code"].lower():
            queryset = queryset.none()
    measure = request.GET.get("measure", "")
    drill = None
    if measure in OperationalMeasure.values:
        start, end, _form = _period(request)
        # The population is computed inside the already authorized queryset.
        drill = monitoring.compute(queryset, measure, start, end, target=monitoring.targets(key).get(""))
        queryset = queryset.filter(pk__in=drill["population"])
    return {
        "entry": found["entry"],
        "executions": queryset.order_by("-last_event_at", "pk"),
        "filters": filters,
        "waiting": waiting,
        "engine_scope": engine_scope,
        "measure": measure,
        "drill": drill,
        "names": names,
        "mask_code": "" if operates else found["entry"]["code"],
    }


def with_current_activity(executions, names, *, mask_code: str = ""):
    """``executions`` (a page of them), each with ``current``: the name(s) of the activity it is in now."""
    active = defaultdict(list)
    for execution_id, activity in (
        ProcessExecution.objects.filter(pk__in=[execution.pk for execution in executions])
        .filter(occurrences__exited_at__isnull=True)
        .order_by("occurrences__entered_at", "occurrences__pk")
        .values_list("pk", "occurrences__activity")
    ):
        label = names.get(activity, activity)
        if label and label not in active[execution_id]:
            active[execution_id].append(label)
    for execution in executions:
        execution.current = ", ".join(active.get(execution.pk, ()))
        if mask_code:
            execution.subject_label = bpms_projection.anonymous_label(mask_code, execution.started_at)
    return executions


@monitoring_read_required
def execution_list(request: HttpRequest, key: str) -> HttpResponse:
    data = execution_list_data(request, key)
    filters, waiting, engine_scope, drill = (
        data["filters"],
        data["waiting"],
        data["engine_scope"],
        data["drill"],
    )
    measure, entry = data["measure"], data["entry"]
    page = _page(request, data["executions"])
    with_current_activity(page, data["names"], mask_code=data["mask_code"])
    controls = [
        search_filter("q", gettext("Record"), filters.get("q", "")),
        choice_filter("state", gettext("Status"), filters.get("state", ""), ExecutionState.choices),
        choice_filter(
            "activity",
            gettext("Waiting in"),
            filters.get("activity", ""),
            waiting.items(),
            empty_label=gettext("Any activity"),
        ),
        choice_filter(
            "attention",
            gettext("Attention"),
            filters.get("attention", ""),
            [
                ("rework", gettext("With returns")),
                ("divergent", gettext("Divergent from the source record")),
                ("overdue", gettext("Past a target")),
            ],
        ),
        choice_filter(
            "coverage",
            gettext("History"),
            filters.get("coverage", ""),
            [("FULL", gettext("Complete history")), ("PARTIAL", gettext("Partial history"))],
        ),
    ]
    if engine_scope:
        values = engine_scope["values"]
        controls += [
            choice_filter("project", gettext("Project"), values.get("project", ""), engine_scope["projects"]),
            choice_filter(
                "context", gettext("Runs for"), values.get("context", ""), engine_scope["contexts"]
            ),
        ]
    return render(
        request,
        "management/process_execution_list.html",
        {
            "reference_tab": "monitoring",
            **_catalog_access(request),
            "monitoring_tab": "executions",
            "entry": entry,
            "key": key,
            "page": page,
            "drill": drill,
            **list_filter_context(
                clear_url=reverse("management:process-execution-list", args=[key]),
                total=page.paginator.count,
                filter_id="execution-filters",
                hidden={
                    "measure": measure,
                    "start": request.GET.get("start", ""),
                    "end": request.GET.get("end", ""),
                }
                if drill
                else None,
                controls=controls,
                active_labels=[
                    gettext("search: “{value0}”").format(value0=filters["q"]) if filters.get("q") else None,
                    *(
                        dict(control["choices"]).get(control["value"])
                        for control in controls
                        if control["type"] == "select"
                    ),
                ],
            ),
        },
    )


def _readable_execution(user, pk) -> ProcessExecution:
    execution = get_object_or_404(ProcessExecution.objects.only("process_key"), pk=pk)
    if execution.process_key not in monitoring.readable_processes(user):
        raise Http404
    # Object reads ignore the analysis filter but never the authorization scope.
    return get_object_or_404(
        monitoring.executions(user, execution.process_key, analysis=False).select_related(
            "unit", "definition", "predecessor"
        ),
        pk=pk,
    )


def _source_url(execution) -> str:
    if execution.subject_type == bpms_projection.SUBJECT:
        return reverse("management:process-instance-detail", args=[execution.subject_id])
    if execution.subject_type == "governance.guidingdocumentrevision":
        document_id = (
            GuidingDocumentRevision.objects.filter(pk=execution.subject_id)
            .values_list("document_id", flat=True)
            .first()
        )
        return reverse("management:guiding-document-detail", args=[document_id]) if document_id else ""
    if execution.subject_type == "governance.ictplanrevision":
        cycle_id = (
            ICTPlanRevision.objects.filter(pk=execution.subject_id)
            .values_list("plan__cycle_id", flat=True)
            .first()
        )
        return reverse("management:planning-cycle-detail", args=[cycle_id]) if cycle_id else ""
    return ""


class CorrectionForm(forms.Form):
    occurred_at = forms.DateTimeField(
        label=_("When it actually happened"), widget=forms.DateTimeInput(attrs={"type": "datetime-local"})
    )
    reason = forms.CharField(label=_("Reason"), max_length=500, widget=forms.Textarea(attrs={"rows": 2}))


def execution_detail_data(request, pk) -> dict:
    """An execution's page data (404 unless the user reads it); the page and its API share it."""
    execution = _readable_execution(request.user, pk)
    found = monitoring.source(execution.process_key)
    if found is None:
        raise Http404
    if not _operates_executable(request.user, execution.process_key):
        code = found["entry"]["code"]
        execution.subject_label = bpms_projection.anonymous_label(code, execution.started_at)
        if execution.predecessor:
            execution.predecessor.subject_label = bpms_projection.anonymous_label(
                code, execution.predecessor.started_at
            )
    # Names of the version it ran, then of the current one.
    names = {
        **{row["id"]: row["name"] for row in execution.definition.activities},
        **_activity_names(found),
    }
    steps = found["steps"]
    events = list(
        ProcessEvent.objects.filter(execution=execution)
        .select_related("audit_event", "actor", "responsible", "definition")
        .order_by("occurred_at", "pk")
    )
    corrected = {event.corrects_id for event in events if event.corrects_id}
    for event in events:
        event.label = steps[event.code].label if steps else bpms_projection.label(event, names)
        event.superseded = event.pk in corrected
    occurrences = list(execution.occurrences.select_related("responsible"))
    for occurrence in occurrences:
        occurrence.name = names.get(occurrence.activity, occurrence.activity)
    can_read_audit = has_action_capability(request.user, CapabilityCode.AUDIT_VIEW, "read", unit_id="")
    return {
        "entry": found["entry"],
        "key": execution.process_key,
        "execution": execution,
        "events": events,
        "occurrences": occurrences,
        "source_url": _source_url(execution),
        "can_correct": monitoring.can_correct(request.user, execution),
        "can_read_audit": can_read_audit,
        "definition_changed": bool(steps)
        and execution.definition.catalog_version != reference.catalog()["version"],
    }


@monitoring_read_required
def execution_detail(request: HttpRequest, pk) -> HttpResponse:
    return render(
        request,
        "management/process_execution_detail.html",
        {
            "reference_tab": "monitoring",
            **_catalog_access(request),
            "monitoring_tab": "executions",
            **execution_detail_data(request, pk),
            "correction_form": CorrectionForm(),
        },
    )


@monitoring_read_required
@require_POST
def event_correct(request: HttpRequest, pk, event_pk) -> HttpResponse:
    execution = _readable_execution(request.user, pk)
    if not monitoring.can_correct(request.user, execution):
        raise PermissionDenied
    event = get_object_or_404(ProcessEvent, pk=event_pk, execution=execution)
    form = CorrectionForm(request.POST)
    if form.is_valid():
        try:
            monitoring.correct_event(
                event,
                request.user,
                occurred_at=form.cleaned_data["occurred_at"],
                reason=form.cleaned_data["reason"],
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, gettext("Correction recorded; the original event is kept as evidence."))
    else:
        messages.error(request, gettext("Enter the time and the reason for the correction."))
    return redirect("management:process-execution-detail", pk=execution.pk)


def _indicator_for_action(request, key, action):
    visible = bpm.processes(request.user)
    indicator_pk = (request.POST.get("indicator") or "").strip()
    if not indicator_pk:
        raise Http404
    try:
        indicator = get_object_or_404(
            authorized_queryset(
                PerformanceIndicator.objects.all(), request.user, roles=INDICATOR_ROLES
            ).filter(process_id__in=linked_process_ids(visible, key), active=True),
            pk=indicator_pk,
        )
    except (ValueError, ValidationError) as exc:
        raise Http404 from exc
    if not has_action_capability(
        request.user, CapabilityCode.INDICATORS_MANAGE, action, unit_id=str(indicator.unit_id or "")
    ):
        raise PermissionDenied
    return indicator


@monitoring_read_required
@require_POST
def targets_save(request: HttpRequest, key: str) -> HttpResponse:
    _require_process(request, key)
    if monitoring.counted_by_volume(key):
        raise Http404
    if not monitoring.can_set_targets(request.user):
        raise PermissionDenied
    values = {}
    for name, value in request.POST.items():
        if name.startswith("target:"):
            value = value.strip()
            if value and (not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 3650):
                messages.error(request, gettext("A target is a whole number of days between 1 and 3650."))
                return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#targets")
            values[name.removeprefix("target:")] = int(value) if value else None
    try:
        monitoring.set_targets(request.user, key, values)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(
            request, gettext("Targets saved. They apply to every unit's executions of this workflow.")
        )
    return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#targets")


@monitoring_read_required
@require_POST
def indicator_source(request: HttpRequest, key: str) -> HttpResponse:
    _require_process(request, key)
    if monitoring.counted_by_volume(key):
        raise Http404
    indicator = _indicator_for_action(request, key, "update")
    measure = request.POST.get("measure", "").strip()
    with transaction.atomic():
        AuditEvent.lock_trail()
        existing = IndicatorOperationalSource.objects.select_for_update().filter(indicator=indicator).first()
        effective = existing and (existing.workflow_key or indicator.process.reference_key)
        if measure == "":
            if effective == key:
                existing.delete()
                messages.success(
                    request, gettext("The indicator is no longer prepared from observed executions.")
                )
            elif existing:
                messages.info(
                    request, gettext("This indicator is prepared from another workflow; change it there.")
                )
        elif measure in OperationalMeasure.values:
            IndicatorOperationalSource.objects.update_or_create(
                indicator=indicator,
                defaults={"measure": measure, "workflow_key": key, "created_by": request.user},
            )
            messages.success(
                request,
                gettext("Operational source moved to this workflow.")
                if effective and effective != key
                else gettext("Operational source saved. Approved measurements keep their own formula."),
            )
        else:
            messages.error(request, gettext("Choose a valid operational measure."))
    return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#institutional")


@monitoring_read_required
@require_POST
def measurement_prepare(request: HttpRequest, key: str) -> HttpResponse:
    _require_process(request, key)
    if monitoring.counted_by_volume(key):
        raise Http404
    indicator = _indicator_for_action(request, key, "create")
    source = getattr(indicator, "operational_source", None)
    if source is None or (source.workflow_key or indicator.process.reference_key) != key:
        raise Http404
    form = PeriodForm(request.POST)
    if not form.is_valid():
        messages.error(request, "; ".join(message for errors in form.errors.values() for message in errors))
        return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#institutional")
    try:
        monitoring.prepare_measurement(
            indicator, request.user, form.cleaned_data["start"], form.cleaned_data["end"]
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
        return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#institutional")
    except PermissionDenied as exc:
        messages.error(
            request, str(exc) or gettext("You cannot read the executions this measurement is based on.")
        )
        return redirect(reverse("management:process-monitoring-detail", args=[key]) + "#institutional")
    messages.success(
        request,
        gettext("Draft measurement prepared. Review the evidence and submit it for independent approval."),
    )
    return redirect("management:indicator-detail", pk=indicator.pk)
