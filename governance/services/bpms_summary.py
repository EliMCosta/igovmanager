"""What an executable process will do, in the words of the modeler's panel: a settings table made from its
compiled graph for the people who approve, adopt and operate it (a module apart from the compiler, which
validates, while this only says what the graph holds)."""

import re
from collections import deque

from django.contrib.auth import get_user_model
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, ngettext, ngettext_lazy, pgettext

from core.forms import person_label
from core.models import AccessRole, Capability, Holder, OrganizationUnit, Position
from governance import models as m
from governance.services import bpms_events
from governance.services.bpmn_ids import code_number
from governance.services.bpms_compile import element_label
from governance.services.bpms_expr import CYCLE, DURATION
from work.models import TaskFieldDefinition, TaskTemplate
from work.task_workflow import ACTION_LABELS

# The parts of a duration in words, in the order they are said.
UNITS = (
    ("years", ngettext_lazy("%(count)s year", "%(count)s years", "count")),
    ("months", ngettext_lazy("%(count)s month", "%(count)s months", "count")),
    ("weeks", ngettext_lazy("%(count)s week", "%(count)s weeks", "count")),
    ("days", ngettext_lazy("%(counter)s day", "%(counter)s days", "counter")),
    ("hours", ngettext_lazy("%(count)s hour", "%(count)s hours", "count")),
    ("minutes", ngettext_lazy("%(count)s minute", "%(count)s minutes", "count")),
)
WORKING_DAYS = ngettext_lazy("%(count)s working day", "%(count)s working days", "count")
# The service actions as the panel's Action list names them.
ACTIONS = {
    "set": gettext_noop("Set variables"),
    "notify": gettext_noop("Notify"),
    "createTask": gettext_noop("Create task"),
    "updateRecord": gettext_noop("Update record"),
    "http": gettext_noop("HTTP call"),
    "markMilestoneDone": gettext_noop("Mark milestone done"),
    "acceptReleaseDelivery": gettext_noop("Accept release delivery"),
}
# The element types a model's list of saved activities names (``kind_text``) and the panel's header does not:
# registered for the catalogs as the panel's own are.
# ponytail: the other elements with an id (loop characteristics, data inputs, resources) read in English;
# add them here and to the catalogs once models use them.
OUTLINE_KINDS = (
    gettext_noop("Definitions"),
    gettext_noop("Lane Set"),
    gettext_noop("Child Lane Set"),
    gettext_noop("Ad Hoc Sub Process"),
    gettext_noop("Data Object"),
    gettext_noop("Data Store"),
    gettext_noop("Category Value"),
    gettext_noop("Property"),
    gettext_noop("Message Event Definition"),
    gettext_noop("Timer Event Definition"),
    gettext_noop("Conditional Event Definition"),
    gettext_noop("Signal Event Definition"),
    gettext_noop("Error Event Definition"),
    gettext_noop("Escalation Event Definition"),
    gettext_noop("Compensate Event Definition"),
    gettext_noop("Link Event Definition"),
    gettext_noop("Cancel Event Definition"),
    gettext_noop("Terminate Event Definition"),
)


def duration_text(text, working=False):
    """A duration in words, such as "1 year, 2 months" or, ``working`` (a due time), "3 working days";
    any other text (a value such as {deadline}, an expression, a duration in seconds) as written."""
    match = DURATION.match(text or "")
    if not match or text in {"P", "PT"} or text.endswith("T") or match["seconds"]:
        return text
    return ", ".join(
        (WORKING_DAYS if working and unit == "days" else words)
        % {"count": int(match[unit]), "counter": int(match[unit])}
        for unit, words in UNITS
        if match[unit]
    )


def timer_text(timer):
    """When a timer fires: "After 2 days", "On 2026-11-01" or "Every 1 month, 12 times"; a cycle given as a
    value (worked out when the timer is set) as written."""
    value = timer["value"]
    if timer["kind"] == "duration":
        return _("After %(duration)s") % {"duration": duration_text(value)}
    if timer["kind"] == "date":
        return _("On %(date)s") % {"date": value}
    if not (match := CYCLE.match(value)):
        return value
    count = int(match["count"] or 0)
    words = {"duration": duration_text(match["duration"]), "count": count, "start": match["start"]}
    if match["start"]:
        return (
            ngettext(
                "Every %(duration)s, %(count)s time, from %(start)s",
                "Every %(duration)s, %(count)s times, from %(start)s",
                count,
            )
            % words
        )
    return (
        ngettext("Every %(duration)s, %(count)s time", "Every %(duration)s, %(count)s times", count) % words
    )


def kind_text(kind):
    """An element type as the panel's header names it, translated with the editor's texts: ``userTask`` is
    "User Task" and ``TimerBoundaryEventNonInterrupting`` is "Timer Boundary Event (Non Interrupting)"."""
    kind = kind[0].upper() + kind[1:]
    if kind == "SubProcess":  # expanded or collapsed is the diagram's: a graph or a file's list has neither
        return _("Subprocess")
    text = re.sub(r"\bNon Interrupting", r"(\g<0>)", re.sub(r"\B([A-Z])", r" \1", kind))
    # the catalog's plain "Group" is another thing: the BPMN element has its own context
    return pgettext("BPMN element", text) if text == "Group" else _(text)


def _kind(node):
    """The element's type in the panel's words, then a service task's action: "Service Task · Notify"."""
    kind = node["kind"]
    event = (node["event"] or {}).get("type") if kind.endswith("Event") else None
    name = f"{(event or '').capitalize()}{kind[0].upper()}{kind[1:]}"
    name += "NonInterrupting" if node["cancel"] is False else ""
    text = kind_text(name)
    action = (node["action"] or {}).get("type") if kind == "serviceTask" else None
    return f"{text} · {_(ACTIONS[action])}" if action in ACTIONS else text


def record_names(graph):
    """{kind: {id: name}} of the records the graph names: one query for each kind it names."""
    performers, units, templates, fielded, processes, connectors = set(), set(), set(), set(), set(), set()
    for lane in graph["lanes"].values():
        performers.add(lane["performer"])
        units.add(lane["unit"])
    for node in graph["nodes"].values():
        task, action, call, send, event = (
            node[key] or {} for key in ("task", "action", "call", "send", "event")
        )
        params = action.get("params") or {}
        performers.add(task.get("performer"))
        units.add(task.get("unit"))
        templates |= {task.get("template"), call.get("task_template"), event.get("filter"), node.get("form")}
        if task.get("presets") or node.get("decision"):
            fielded.add(task["template"])
        if action.get("type") in {"notify", "createTask"}:
            performers.add(params.get("to"))
        if action.get("type") == "createTask":
            units.add(params.get("unit"))
            templates.add(params.get("template"))
        processes |= {call.get("process"), send.get("target_process")}
        connectors.add(action.get("connector"))

    def named(queryset, key, label, ids):
        ids = {str(ident) for ident in ids if ident}
        return (
            {str(getattr(row, key)): label(row) for row in queryset.filter(**{f"{key}__in": ids})}
            if ids
            else {}
        )

    def referenced(prefix):
        return {value.partition(":")[2] for value in performers if value and value.startswith(prefix)}

    return {
        "responsibility": {item["key"]: item["name"] for item in graph.get("responsibilities", ())},
        "user": named(get_user_model().objects, "pk", person_label, referenced("user:")),
        "position": named(
            Position.objects, "pk", lambda row: str(Holder(position=row)), referenced("position:")
        ),
        "role": named(AccessRole.objects, "id", lambda row: row.display_name, referenced("role:")),
        "capability": named(
            Capability.objects, "code", lambda row: row.display_name, referenced("capability:")
        ),
        "unit": named(OrganizationUnit.objects, "pk", str, units),
        "template": named(TaskTemplate.objects, "pk", lambda row: row.name, templates),
        "process": named(m.ITProcess.objects, "pk", lambda row: f"{row.code} — {row.name}", processes),
        "connector": named(m.ProcessConnector.objects, "code", lambda row: row.name, connectors),
        "field": {
            (str(row.template_id), row.key): row.label
            for row in TaskFieldDefinition.objects.filter(template_id__in=fielded - {None})
        }
        if fielded - {None}
        else {},
    }


def describe(graph, *, unit):
    """What the deployment of ``graph`` does, step by step: one row per element with its code, name, kind
    and settings, (label, value) pairs in the panel's words, of the process unit ``unit``.

    Rows follow the flow (``_flow_order``); records are named, not given by id; a value is shown as the model
    writes it and never as an instance has it, and what an HTTP call, a send or a call passes, or a set
    writes, only by its names."""
    names = record_names(graph)
    return [
        {
            "code": ident,
            "name": " ".join(graph["nodes"][ident]["name"].split()),
            "kind": _kind(graph["nodes"][ident]),
            "settings": _settings(graph, ident, names, unit),
        }
        for ident in _flow_order(graph)
    ]


def _flow_order(graph):
    """The element ids breadth-first from the starts along the flows (a gateway's in the order they are tried),
    each subprocess's steps and then each activity's boundary events right after it; what no path reaches
    last, by code. Codes need not follow the flow: Change element recodes an element on save. A stored graph
    keeps the order of its lists only (starts, flows out, boundary events), never of its nodes."""
    nodes, flows = graph["nodes"], graph["flows"]
    by_code = sorted(nodes, key=lambda ident: (code_number(ident) is None, code_number(ident) or 0))
    order = {}  # the ids met, in order

    def walk(queue):
        queue = deque(queue)
        while queue:
            ident = queue.popleft()
            if ident in order or ident not in nodes:
                continue
            for step in (ident, *graph["boundaries"].get(ident, ())):
                node = order[step] = nodes[step]
                if node["kind"] == "subProcess":
                    walk(
                        inner
                        for inner in by_code
                        if nodes[inner]["scope"] == step and nodes[inner]["kind"] == "startEvent"
                    )
                out = sorted(node["out"], key=lambda flow: flow == node["default"])  # the default last
                queue.extend(flows[flow]["dst"] for flow in out)

    walk(graph["starts"])
    return [*order, *(ident for ident in by_code if ident not in order)]


def performer_text(value, names, lane=None):
    """Who acts, in the panel's words: "Starter", "Role · Analysts", a person's name; the lane's, said so."""
    kind, _sep, reference = (value or "").partition(":")
    if value in {"starter", "owner"}:
        text = _("Starter") if value == "starter" else _("Process owner")
    elif kind == "binding":
        text = _("Set when starting: %(name)s") % {"name": names["responsibility"].get(reference, reference)}
    elif (value or "").startswith("="):
        text = f"{_('Expression')} · {value}"
    elif kind == "user":
        text = names["user"].get(reference, value)
    elif kind == "position":
        text = f"{_('Position')} · {names['position'].get(reference, reference)}"
    elif kind in {"role", "capability"}:
        text = f"{_('Role') if kind == 'role' else _('Capability')} · {names[kind].get(reference, reference)}"
    else:
        text = value
    if lane and value and value == lane["performer"]:
        lane_name = " ".join(lane["name"].split()) or lane["id"]
        text = _("%(performer)s, from the lane %(lane)s") % {"performer": text, "lane": lane_name}
    return text


def _settings(graph, ident, names, unit):
    """The (label, value) settings of the element ``ident``, then its paths when it chooses among them."""
    nodes, flows, node = graph["nodes"], graph["flows"], graph["nodes"][ident]
    kind, settings = node["kind"], []
    task, action, call, send, event = (node[key] or {} for key in ("task", "action", "call", "send", "event"))
    params = action.get("params") or {}
    lane = {**graph["lanes"][node["lane"]], "id": node["lane"]} if node["lane"] in graph["lanes"] else None

    def add(label, value):
        if value:
            settings.append((label, str(value)))

    def unit_name(reference):  # a task's unit, else the process unit
        return names["unit"].get(str(reference), reference) if reference else str(unit or _("Process unit"))

    def template_name(reference):  # one that no longer exists, by its id
        return names["template"].get(reference, reference)

    if node["attached"]:
        add(_("Attached to"), element_label(node["attached"], nodes[node["attached"]]["name"]))
    if kind == "startEvent" and not node["scope"] and not event:
        add(pgettext("record event", "Starts on"), _("A person or the API"))
        add(_("Start form"), template_name(node.get("form")))
    if event.get("type") == "conditional":
        happening = bpms_events.describe(event["object_type"], event["trigger"])
        add(pgettext("record event", "Starts on") if kind == "startEvent" else _("Event"), happening)
        add(_("Record"), event["correlation"])
        add(_("Task template"), template_name(event["filter"]))
        add(_("Condition"), event["condition"])
    if event.get("type") == "timer":
        add(_("When"), timer_text(event["timer"]))
    if event.get("type") == "error":
        add(_("Error"), event["error_code"] or _("Any"))
    if call.get("process"):
        add(_("Calls"), names["process"].get(call["process"], call["process"]))
    elif call.get("task_template"):
        add(_("Calls"), _("Task template · {name}").format(name=template_name(call["task_template"])))
    if kind in {"userTask", "manualTask"} or call.get("task_template"):  # a template's task: as its lane says
        add(_("Performer"), performer_text(task.get("performer", (lane or {}).get("performer")), names, lane))
        add(_("Unit"), unit_name(task.get("unit", (lane or {}).get("unit"))))
    add(_("Task template"), template_name(task.get("template")))
    add(_("Due in"), duration_text(task.get("due_in"), working=True))
    if node.get("duration") is not None:  # a graph compiled before durations has none
        add(_("Planned duration"), WORKING_DAYS % {"count": node["duration"]})
    if node.get("separate_from"):
        others = ", ".join(element_label(other, nodes[other]["name"]) for other in node["separate_from"])
        add(_("Separation"), _("Must be someone other than who performed %(tasks)s") % {"tasks": others})
    if node.get("decision"):
        add(_("Decision field"), names["field"].get((task["template"], node["decision"]), node["decision"]))
    if node.get("evidence_required"):
        add(_("Evidence"), _("Required"))
    presets = (task.get("presets") or {}).items()
    add(
        _("Initial values"),
        "; ".join(f"{names['field'].get((task['template'], key), key)}: {text}" for key, text in presets),
    )
    if send.get("target_process"):
        add(_("Target process"), names["process"].get(send["target_process"], send["target_process"]))
    if event.get("type") == "message":
        add(_("Message"), event["message"])
        if kind not in {"startEvent", "sendTask", "intermediateThrowEvent"}:  # a wait matches its key
            add(_("Correlation"), event["correlation"])
    if action.get("type") == "notify":
        add(_("Recipient"), performer_text(params.get("to"), names))
        add(_("Title"), params.get("title"))
    if action.get("type") == "createTask":
        add(_("Title"), params.get("title"))
        add(_("Performer"), performer_text(params.get("to"), names))
        add(_("Task template"), template_name(params.get("template")))
        add(_("Unit"), unit_name(params.get("unit")))
        add(_("Due in"), duration_text(params.get("due_in"), working=True))
    if action.get("type") == "updateRecord":
        add(_("Task action"), ACTION_LABELS.get(params.get("action"), params.get("action")))
    if (step := params.get("performedBy")) and action.get("type") in (
        "markMilestoneDone",
        "acceptReleaseDelivery",
    ):
        add(_("Performed by"), element_label(step, (nodes.get(step) or {}).get("name")))
        add(_("Milestone"), params.get("milestone"))
        add(_("Release delivery"), params.get("delivery"))
    if action.get("connector"):
        add(_("Connector"), names["connector"].get(action["connector"], action["connector"]))
    if action.get("type") == "http":
        add(_("Method"), action["method"] or "POST")
        add(_("Path"), action["path"])
    if action.get("type") in {"set", "http"} or kind in {"sendTask", "intermediateThrowEvent"}:
        label = {"set": _("Variables"), "http": _("Request body")}.get(action.get("type"), _("Parameters"))
        add(label, ", ".join(params))  # names only: their values are the case's
    add(_("Parameters"), ", ".join(call.get("params") or {}))
    add(_("Result variable"), action.get("result") or call.get("result"))
    out = node["out"]
    if len(out) > 1 or any(flows[flow]["cond"] for flow in out):  # its paths, in the order they are tried
        for flow in sorted(out, key=lambda flow: flow == node["default"]):  # the default last
            target = flows[flow]["dst"]
            condition = flows[flow]["cond"] or (_("otherwise") if flow == node["default"] else "")
            settings.append((f"→ {element_label(target, nodes[target]['name'])}", condition))
    return settings
