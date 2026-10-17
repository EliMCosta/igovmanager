"""Compiles an executable TO BE model into the graph its deployment runs.

``compile_model`` validates the executable process (elements, events, structure, expressions,
timers and the records it references) and returns the graph whose shape the runtime relies on;
each problem is reported with the code of the element it concerns (``UT-0003: …``).
"""

from collections import defaultdict
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext as _

from core.models import AccessRole, Capability, OrganizationUnit
from governance import models as m
from governance.bpms_models import RESERVED_VARIABLES, reserved_problem, unit_line, usable_connectors
from governance.services import bpmn_ids, bpms_events
from governance.services.bpms_expr import (
    CYCLE,
    ExpressionError,
    check,
    check_timer,
    check_value,
    computed,
    next_time,
)
from work.models import TaskFieldDefinition, TaskTemplate
from work.task_workflow import ACTIONS as TASK_ACTIONS

BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
GOVTIC = "https://govtic.org/schema/bpmn/1.0"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
DIAGRAM = {
    "http://www.omg.org/spec/BPMN/20100524/DI",
    "http://www.omg.org/spec/DD/20100524/DC",
    "http://www.omg.org/spec/DD/20100524/DI",
}
NS = {"b": BPMN}
TASKS = {"task", "userTask", "manualTask", "serviceTask", "sendTask", "receiveTask"}
ACTIVITIES = TASKS | {"callActivity", "subProcess"}
EVENTS = {
    "startEvent": {None, "message", "timer", "conditional"},
    "intermediateCatchEvent": {"message", "timer", "conditional"},
    "intermediateThrowEvent": {"message"},
    "boundaryEvent": {"message", "timer", "error", "conditional"},
    "endEvent": {None, "error"},
}
FLOW_NODES = ACTIVITIES | set(EVENTS) | {"exclusiveGateway", "parallelGateway", "eventBasedGateway"}
ALLOWED = FLOW_NODES | {
    *("process", "laneSet", "lane", "flowNodeRef", "childLaneSet", "sequenceFlow", "conditionExpression"),
    *("messageFlow", "association", "dataInputAssociation", "dataOutputAssociation", "sourceRef"),
    *("targetRef", "property", "dataObject", "dataObjectReference", "dataStoreReference", "dataStore"),
    *("textAnnotation", "text", "documentation", "extensionElements", "incoming", "outgoing"),
    *("collaboration", "participant", "message", "error", "messageEventDefinition", "timerEventDefinition"),
    *("timeDate", "timeDuration", "timeCycle", "conditionalEventDefinition", "condition"),
    *("errorEventDefinition", "definitions"),
}
TIMERS = {"timeDate": "date", "timeDuration": "duration", "timeCycle": "cycle"}
ACTIONS = {"set", "notify", "createTask", "updateRecord", "http"}
REQUIRED_PARAMS = {"notify": ("to", "title"), "createTask": ("title", "to"), "updateRecord": ("action",)}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
TASK_TEMPLATE = "task-template:"


def _name(element):
    return element.tag.rsplit("}", 1)[-1]


def _space(element):
    return element.tag[1:].split("}", 1)[0] if element.tag.startswith("{") else ""


def _attr(element, name):
    return (element.get(f"{{{GOVTIC}}}{name}") or "").strip() or None


def _text(element):
    return (element.text or "").strip() if element is not None else ""


def _parse(xml):
    try:
        return fromstring(xml, forbid_dtd=True)
    except (ParseError, ValueError, DefusedXmlException) as exc:
        raise ValidationError(_("Invalid BPMN XML.")) from exc


def is_executable(xml):
    try:
        root = _parse(xml)
    except ValidationError:
        return False
    return any(p.get("isExecutable") == "true" for p in root.findall("b:process", NS))


def _exists(model, **lookup):
    try:
        return model.objects.filter(**lookup).exists()
    except (ValueError, ValidationError):  # a malformed id or UUID
        return False


def _performer(value):
    """The problem with a performer reference, or None."""
    if value in {"starter", "owner"}:
        return None
    if value.startswith("="):
        try:
            check(value[1:])
        except ValidationError as exc:
            return exc.messages[0]
        return None
    kind, _sep, reference = value.partition(":")
    lookups = {
        "user": (get_user_model(), {"pk": reference, "is_active": True}, _("No active user has this id.")),
        "role": (AccessRole, {"id": reference, "active": True}, _("No active access role has this id.")),
        "capability": (Capability, {"code": reference}, _("No capability has this code.")),
    }
    if kind not in lookups or not reference:
        return _("Choose the performer: starter, owner, user:, role:, capability: or an =expression.")
    model, lookup, missing = lookups[kind]
    return None if _exists(model, **lookup) else missing


def _unit_problem(unit_id, line):
    """The problem with a unit reference, or None: an active unit of the process unit line."""
    try:
        pk = OrganizationUnit.objects.filter(pk=unit_id, active=True).values_list("pk", flat=True).first()
    except (ValueError, ValidationError):  # a malformed id
        pk = None
    if pk is None:
        return _("No active organization unit has this id.")
    if line is not None and str(pk) not in line:
        return _("Choose the process unit, a unit above it or a unit below it.")
    return None


def _process(code, unit, line, owner):
    """(ITProcess pk, problem) for a process code of the unit line: this unit's process first, else
    the only one; ``owner`` (when known) must be able to operate it."""
    from governance.services.bpms_engine import consent_problem  # the engine imports this module

    rows = list(
        m.ITProcess.objects.filter(code=code)
        .exclude(lifecycle=m.Lifecycle.RETIRED)
        .only("pk", "code", "unit_id", "owner_id")
    )
    if not rows:
        return None, _("No process has the code %(code)s.") % {"code": code}
    if line is not None:
        rows = [row for row in rows if str(row.unit_id) in line]
        if not rows:
            return None, _(
                "The process %(code)s belongs to a unit outside the process unit, the units above it and "
                "the units below it."
            ) % {"code": code}
    here = [row for row in rows if unit is not None and row.unit_id == unit.pk]
    if here or len(rows) == 1:
        target = (here or rows)[0]
        if owner is not None and (problem := consent_problem(owner, target)):
            return None, problem
        return str(target.pk), None
    return None, _("The process %(code)s exists in several units; use one in this unit.") % {"code": code}


def compile_model(xml, *, unit, owner=None):
    """The graph of the model's executable process; ValidationError lists every problem found.

    ``owner`` is the process owner: a process this one calls or messages must be one the owner can
    operate (not checked when unknown)."""
    root = _parse(xml)
    problems = []
    line = unit_line(unit.pk) if unit is not None else None

    def fail(code, message):
        problems.append(f"{code}: {message}")

    executable = [p for p in root.findall("b:process", NS) if p.get("isExecutable") == "true"]
    if not executable:
        raise ValidationError([_("The model has no executable process.")])
    for extra in executable[1:]:
        fail(extra.get("id"), _("A model may hold only one executable process."))
    process = executable[0]
    pid = process.get("id")
    parents = {child: parent for parent in root.iter() for child in parent}

    def code(element):
        """The code of the element, or of the nearest coded element holding it."""
        while element is not None and not (
            _space(element) == BPMN and element.get("id") and bpmn_ids.prefix(_name(element))
        ):
            element = parents.get(element)
        return element.get("id") if element is not None else pid

    def expression(owner, text):
        try:
            check(text)
        except ValidationError as exc:
            fail(owner, exc.messages[0])

    collaborations = root.findall("b:collaboration", NS)
    collapsed = {
        shape.get("bpmnElement")
        for shape in root.iter("{http://www.omg.org/spec/BPMN/20100524/DI}BPMNShape")
        if shape.get("isExpanded") == "false"
    }
    for collaboration in collaborations:
        pools = [
            p.get("id") for p in collaboration.findall("b:participant", NS) if p.get("processRef") == pid
        ]
        if len(pools) != 1 or pools[0] in collapsed:
            fail(collaboration.get("id"), _("Draw the executable process in an expanded pool."))
    for scope in (process, *collaborations):
        for element in scope.iter():
            space, name = _space(element), _name(element)
            refused = None
            if space == BPMN and (name not in ALLOWED or element.get("triggeredByEvent") == "true"):
                refused = _("event subprocess") if name == "subProcess" else name
            elif space not in {BPMN, GOVTIC, *DIAGRAM}:
                refused = name
            foreign = [
                a for a in element.attrib if a.startswith("{") and a[1:].split("}")[0] not in {GOVTIC, XSI}
            ]
            if refused or foreign:
                fail(
                    code(element),
                    _("“%(element)s” is not supported in an executable process.")
                    % {"element": refused or foreign[0].rsplit("}", 1)[-1]},
                )

    nodes, flows, scope_of = {}, {}, {}

    def collect(container, scope):
        for element in container:
            if _space(element) != BPMN:
                continue
            if _name(element) in FLOW_NODES:
                nodes[element.get("id")], scope_of[element.get("id")] = element, scope
                if _name(element) == "subProcess":
                    collect(element, element.get("id"))
            elif _name(element) == "sequenceFlow":
                flows[element.get("id")] = element

    collect(process, None)

    lanes, lane_of = {}, {}

    def collect_lanes(lane_set, performer, lane_unit):
        for lane in lane_set.findall("b:lane", NS):
            ident = lane.get("id")
            own_performer, own_unit = _attr(lane, "performer"), _attr(lane, "unit")
            if own_performer and (problem := _performer(own_performer)):
                fail(ident, problem)
            if own_unit and (problem := _unit_problem(own_unit, line)):
                fail(ident, problem)
            performer, lane_unit_here = own_performer or performer, own_unit or lane_unit
            lanes[ident] = {"name": lane.get("name", ""), "performer": performer, "unit": lane_unit_here}
            for ref in lane.findall("b:flowNodeRef", NS):
                lane_of[_text(ref)] = ident  # a child lane, read later, overrides its parent
            for child in lane.findall("b:childLaneSet", NS):
                collect_lanes(child, performer, lane_unit_here)

    for lane_set in process.iter(f"{{{BPMN}}}laneSet"):
        collect_lanes(lane_set, None, None)

    def lane(ident):
        return lane_of.get(ident) or (lane(scope_of[ident]) if scope_of.get(ident) else None)

    messages = {e.get("id"): (e.get("name") or "").strip() for e in root.findall("b:message", NS)}
    errors = {e.get("id"): (e.get("errorCode") or "").strip() for e in root.findall("b:error", NS)}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for ident, element in flows.items():
        outgoing[element.get("sourceRef")].append(ident)
        incoming[element.get("targetRef")].append(ident)
    conditions = {ident: _text(e.find("b:conditionExpression", NS)) or None for ident, e in flows.items()}
    for ident, condition in conditions.items():
        if condition:
            expression(ident, condition)

    starts, boundaries = defaultdict(list), defaultdict(list)
    for ident, element in nodes.items():
        if _name(element) == "startEvent":
            starts[scope_of[ident]].append(ident)
        elif _name(element) == "boundaryEvent":
            boundaries[element.get("attachedToRef")].append(ident)
    reached, queue = set(), [ident for group in starts.values() for ident in group]
    while queue:
        ident = queue.pop()
        if ident not in reached:
            reached.add(ident)
            queue += [flows[f].get("targetRef") for f in outgoing[ident]] + boundaries.get(ident, [])

    graph_nodes = {}
    for ident, element in nodes.items():
        kind = _name(element)
        out = outgoing[ident]
        default = element.get("default")
        if ident not in reached:
            fail(ident, _("Connect this element to a start event."))
        if default and default not in out:
            fail(ident, _("The default flow must leave this element."))
        elif default and conditions[default]:
            fail(default, _("The default flow takes no condition."))
        if kind == "exclusiveGateway" and len(out) > 1:
            for flow in out:
                if flow != default and not conditions[flow]:
                    fail(flow, _("Give this flow a condition or make it the default."))
        elif kind == "parallelGateway":
            for flow in out:
                if conditions[flow]:
                    fail(flow, _("Flows leaving a parallel gateway take no condition."))
        elif kind == "eventBasedGateway":
            for flow in out:
                target = nodes.get(flows[flow].get("targetRef"))
                if conditions[flow]:
                    fail(flow, _("Flows leaving an event-based gateway take no condition."))
                elif target is None or _name(target) not in {"intermediateCatchEvent", "receiveTask"}:
                    fail(
                        flow,
                        _(
                            "An event-based gateway leads only to message, timer or record events and receive "
                            "tasks."
                        ),
                    )
        elif kind == "subProcess" and len(starts[ident]) != 1:
            fail(ident, _("A subprocess starts with exactly one start event without a trigger."))

        correlation = _attr(element, "correlation")
        if correlation:
            expression(ident, correlation)
        event = None
        if kind in EVENTS or kind in {"receiveTask", "sendTask"}:
            event = _event(element, kind, scope_of[ident], messages, errors, fail)
        if event is not None:
            event["correlation"] = correlation

        task = None
        if kind in {"userTask", "manualTask"}:
            task = _task(element, kind, lanes.get(lane(ident)) or {}, fail, line)
        action = None
        if kind in {"serviceTask", "sendTask", "intermediateThrowEvent"}:
            action = _action(element, kind, fail, unit, line)
        call, params, result = None, {}, None
        if kind == "callActivity":
            called = (element.get("calledElement") or "").strip()
            params, result = _extension(element, "param", fail), _attr(element, "result")
            if not called:
                fail(ident, _("Choose the process or task template this activity calls."))
            elif called.startswith(TASK_TEMPLATE):
                template = called.removeprefix(TASK_TEMPLATE)
                if params or result:
                    fail(ident, _("A call of a task template takes no parameters or result."))
                if _exists(TaskTemplate, pk=template, active=True):
                    call = {"task_template": template}
                    for problem in _reserved_fields(template):
                        fail(ident, problem)
                else:
                    fail(ident, _("No active task template has this id."))
            else:
                pk, problem = _process(called, unit, line, owner)
                if problem:
                    fail(ident, problem)
                _values(ident, params.values(), fail)  # all the child gets
                call = {"process": pk, "params": params, "result": result} if pk else None
        send, target = None, None
        if kind in {"sendTask", "intermediateThrowEvent"}:
            target = _attr(element, "targetProcess")
            if target:
                pk, problem = _process(target, unit, line, owner)
                if problem:
                    fail(ident, problem)
                if not (event and event["message"]):  # the receiver waits for a message by name
                    fail(ident, _("Choose a message with a name."))
                send = {"target_process": pk} if pk else None
            elif _attr(element, "connector"):
                send = {"connector": _attr(element, "connector")}
        # The variables this node writes, whether or not its call or send target resolved.
        written = {action["result"]} if action else set()
        if action and (action["type"] == "set" or target):
            written |= set(action["params"])  # a send's parameters become the target's variables
        if problem := reserved_problem(written | {result, *params}):  # and a call's result and parameters
            fail(ident, problem)
        cancel = None
        if kind == "boundaryEvent":
            cancel = element.get("cancelActivity", "true") != "false"
            host = nodes.get(element.get("attachedToRef"))
            if host is None or _name(host) not in ACTIVITIES:
                fail(ident, _("Attach this event to a task, subprocess or call activity."))
            if event and event["type"] == "error" and not cancel:
                fail(ident, _("An error boundary event interrupts its activity."))
        graph_nodes[ident] = {
            "kind": kind,
            "name": element.get("name", ""),
            "doc": _text(element.find("b:documentation", NS)),
            "scope": scope_of[ident],
            "lane": lane(ident),
            "in": incoming[ident],
            "out": out,
            "attached": element.get("attachedToRef") if kind == "boundaryEvent" else None,
            "cancel": cancel,
            "event": event,
            "task": task,
            "action": action,
            "call": call,
            "send": send,
            "default": default,
        }
    if problems:
        raise ValidationError(list(dict.fromkeys(problems)))
    return {
        "process": pid,
        "nodes": graph_nodes,
        "flows": {
            ident: {"src": e.get("sourceRef"), "dst": e.get("targetRef"), "cond": conditions[ident]}
            for ident, e in flows.items()
        },
        "lanes": lanes,
        "starts": starts[None],
        "boundaries": dict(boundaries),
        "messages": messages,
        "errors": errors,
    }


def _definitions(element):
    return [c for c in element if _space(c) == BPMN and _name(c).endswith("EventDefinition")]


def _event(element, kind, scope, messages, errors, fail):
    """The event part of a node: its trigger, message, timer, condition or error."""
    ident = element.get("id")
    definitions = _definitions(element)
    if len(definitions) > 1:
        fail(ident, _("Use one event definition per event."))
    definition = definitions[0] if definitions else None
    event_type = _name(definition).removesuffix("EventDefinition") if definition is not None else None
    if kind in {"receiveTask", "sendTask"}:
        event_type, definition = "message", element
    allowed = {None} if kind == "startEvent" and scope else EVENTS.get(kind, {"message"})
    if (
        event_type in {"message", "timer", "conditional", "error"}
        and event_type not in allowed
        or (event_type is None and None not in allowed)
    ):
        fail(
            ident,
            _("A start event inside a subprocess takes no trigger.")
            if kind == "startEvent" and scope
            else _("This kind of event is not supported in an executable process."),
        )
        return None
    trigger, object_type, template = (
        _attr(element, "trigger"),
        _attr(element, "objectType"),
        _attr(element, "filter"),
    )
    if event_type != "conditional":  # a start's is a top-level one, a wait's a catch or boundary: ``allowed``
        if trigger or object_type or template:
            fail(ident, _("Only record events take a record type."))
    elif kind != "startEvent":  # a wait, for the record its correlation gives the id of, else the instance's
        if trigger not in bpms_events.triggers(object_type, start=False):
            fail(ident, _("Choose the record type and the event to wait for."))
        if template:
            fail(ident, _("Only start events take a task template."))
    elif trigger not in bpms_events.triggers(object_type, start=True):
        fail(ident, _("Choose the record type, the event and its value."))
    elif template and object_type != "work.task":
        fail(ident, _("Only task events take a task template."))
    elif template and not _exists(TaskTemplate, pk=template, active=True):
        fail(ident, _("No active task template has this id."))
    if event_type is None:
        return None
    event = {
        "type": event_type,
        "message": None,
        "correlation": None,
        "timer": None,
        "condition": None,
        "error_code": None,
        "trigger": trigger,
        "object_type": object_type,
        "filter": template,
    }
    if event_type == "message":
        reference = definition.get("messageRef")
        # A send names its message in govtic:message, else through a BPMN message.
        sent = _attr(element, "message") if kind in {"sendTask", "intermediateThrowEvent"} else None
        event["message"] = sent or messages.get(reference) or None
        if (
            kind in {"startEvent", "intermediateCatchEvent", "boundaryEvent", "receiveTask"}
            and not event["message"]
        ):
            fail(ident, _("Choose a message with a name."))
    elif event_type == "timer":
        values = [(TIMERS[_name(c)], _text(c)) for c in definition if _name(c) in TIMERS and _text(c)]
        if not values:
            fail(ident, _("Set when this timer fires."))
        else:
            event["timer"] = {"kind": values[0][0], "value": values[0][1]}
            start = kind == "startEvent" and not scope
            try:
                check_timer(*values[0])
            except ValidationError as exc:
                fail(ident, exc.messages[0])
            else:
                if start and computed(values[0][1]):  # no variables exist before the start
                    fail(
                        ident,
                        _(
                            "A timer start takes a date, a duration or a cycle, not an expression or a placeholder."
                        ),
                    )
                elif start and (problem := start_due(event["timer"])[1]):
                    fail(ident, problem)
    elif event_type == "conditional":  # a record event; its condition is optional
        event["condition"] = _text(definition.find("b:condition", NS)) or None
        if event["condition"]:
            try:
                check(event["condition"])
            except ValidationError as exc:
                fail(ident, exc.messages[0])
    elif event_type == "error":
        reference = definition.get("errorRef")
        event["error_code"] = errors.get(reference) or None
        if (kind == "endEvent" or reference) and not event["error_code"]:
            fail(ident, _("Choose an error with a code."))
    return event


def _extension(element, name, fail):
    """{name: value} of the element's govtic:preset or govtic:param entries."""
    values = {}
    for container in element.findall("b:extensionElements", NS):
        for item in container:
            if _space(item) == GOVTIC and _name(item).lower() == name:
                if not (item.get("name") or "").strip():
                    fail(element.get("id"), _("Name every preset and parameter."))
                values[(item.get("name") or "").strip()] = item.get("value") or ""
    return values


def _values(ident, texts, fail):
    """Reports the problem of each typed value in ``texts``: the parameters or presets of an element."""
    for text in texts:
        try:
            check_value(text)
        except ValidationError as exc:
            fail(ident, exc.messages[0])


def _reserved_fields(template):
    """The problems with the active fields of a task template named like a reserved variable: the
    fields of a done task are merged into the instance variables."""
    fields = TaskFieldDefinition.objects.filter(template_id=template, active=True, key__in=RESERVED_VARIABLES)
    return [
        _("Rename the field “%(field)s” of the template “%(template)s”: the name is reserved.")
        % {"field": field.key, "template": field.template.name}
        for field in fields.select_related("template").order_by("key")
    ]


def _task(element, kind, lane, fail, line):
    ident = element.get("id")
    performer, unit, template, due = (_attr(element, a) for a in ("performer", "unit", "template", "dueIn"))
    if performer and (problem := _performer(performer)):
        fail(ident, problem)
    if not (performer or lane.get("performer")):
        fail(ident, _("Choose who performs this task."))
    if unit and (problem := _unit_problem(unit, line)):
        fail(ident, problem)
    if template and (kind != "userTask" or not _exists(TaskTemplate, pk=template, active=True)):
        fail(ident, _("No active task template has this id."))
    elif template:
        for problem in _reserved_fields(template):
            fail(ident, problem)
    if due:
        try:
            check_timer("duration", due)
        except ValidationError as exc:
            fail(ident, exc.messages[0])
    presets = _extension(element, "preset", fail) if kind == "userTask" else {}
    _values(ident, presets.values(), fail)
    return {
        "performer": performer or lane.get("performer"),
        "unit": unit or lane.get("unit"),
        "template": template,
        "due_in": due,
        "presets": presets,
    }


def _path(path):
    """The problem with a connector path, or None: relative, without host, ``..`` or fragment."""
    parts = urlsplit(path)
    if (
        parts.scheme
        or parts.netloc
        or path.startswith("//")
        or "\\" in path
        or "#" in path
        or path.count("?") > 1
        or any(char.isspace() or ord(char) < 32 for char in path)
        or ".." in unquote(parts.path).split("/")
    ):
        return _("Enter a path relative to the connector, such as /cases?status=open.")
    return None


def _action(element, kind, fail, unit, line):
    """The action of a service task, send task or message throw.

    Parameters are values, except ``to`` (a performer), ``template`` and ``unit`` (ids) and ``due_in``
    (a duration, which may be a value too).
    """
    ident = element.get("id")
    action = _attr(element, "action") if kind == "serviceTask" else None
    if kind == "serviceTask" and action not in ACTIONS:
        fail(ident, _("Choose what this service task does: set, notify, createTask, updateRecord or http."))
    params = _extension(element, "param", fail)
    plain = {"to", "template", "unit", "due_in"} if action in {"notify", "createTask"} else set()
    _values(ident, (text for name, text in params.items() if name not in plain), fail)
    missing = [name for name in REQUIRED_PARAMS.get(action, ()) if not params.get(name)]
    if missing:
        fail(ident, _("Set the parameters: %(names)s.") % {"names": ", ".join(missing)})
    chosen = params.get("action") if action == "updateRecord" else None
    if chosen and not computed(chosen) and chosen not in TASK_ACTIONS:  # a computed one: when the step runs
        fail(ident, _("Choose the task action: start, wait, block, done, cancel or reopen."))
    if action == "set" and not params:
        fail(ident, _("Set at least one variable as a parameter."))
    if params.get("to") and plain and (problem := _performer(params["to"])):
        fail(ident, problem)
    if action == "createTask":
        if params.get("template") and not _exists(TaskTemplate, pk=params["template"], active=True):
            fail(ident, _("No active task template has this id."))
        if params.get("unit") and (problem := _unit_problem(params["unit"], line)):
            fail(ident, problem)
        if params.get("due_in"):
            try:
                check_timer("duration", params["due_in"])
            except ValidationError as exc:
                fail(ident, exc.messages[0])
    connector = _attr(element, "connector")
    if action == "http" or (connector and kind != "serviceTask"):
        if not usable_connectors(unit and unit.pk).filter(code=connector or "").exists():
            fail(ident, _("Choose an enabled connector of the process unit."))
        if (_attr(element, "method") or "POST") not in METHODS:
            fail(ident, _("Choose the method: GET, POST, PUT, PATCH or DELETE."))
        if (path := _attr(element, "path")) and (problem := _path(path)):
            fail(ident, problem)
    return {
        "type": action,
        "params": params,
        **{key: _attr(element, key) for key in ("connector", "path", "method", "result")},
    }


def start_due(timer, deployment=None, after=None):
    """(due time, problem) of a timer start: its first one after ``after``, by default after it is armed.

    A start is armed when its version goes live (``arm``), before that when its deployment is created (now,
    when a model is only being checked). A duration and a cycle without a start count from that moment, each
    repetition being the arming plus that many steps. ``deploy``, ``arm`` and ``bpms_engine._next_start`` all
    come through here, so the anchor is set only here.
    """
    anchor = (deployment.adopted_at or deployment.created_at) if deployment else timezone.now()
    try:
        due = next_time(timer["kind"], timer["value"], after or anchor, anchor)
    except ExpressionError as exc:
        return None, str(exc)
    return due, None if due else _("The start date has passed.")


def deploy(revision, *, unit, owner=None):
    """Compiles the approved executable TO BE into its deployment, with one trigger per start event."""
    graph = compile_model(revision.xml, unit=unit, owner=owner)
    deployment = m.ProcessDeployment.objects.create(
        revision=revision, process_id=revision.cycle.process_id, graph=graph, digest=revision.digest
    )
    for ident in graph["starts"]:
        event = graph["nodes"][ident]["event"] or {"type": None}
        values = {"kind": m.ProcessStartTrigger.Kind.NONE}
        if event["type"] == "message":
            values = {"kind": m.ProcessStartTrigger.Kind.MESSAGE, "message_name": event["message"]}
        elif event["type"] == "timer":
            due, problem = start_due(event["timer"], deployment)
            if problem:  # time passed since the compilation
                raise ValidationError([f"{ident}: {problem}"])
            values = {"kind": m.ProcessStartTrigger.Kind.TIMER, "next_due": due}
        elif event["type"] == "conditional":
            values = {
                "kind": m.ProcessStartTrigger.Kind.EVENT,
                "object_type": event["object_type"],
                "message_name": event["trigger"],
                "filter": {"template": event["filter"]} if event["filter"] else {},
                "condition": event["condition"] or "",
            }
        m.ProcessStartTrigger.objects.create(deployment=deployment, element_id=ident, **values)
    return deployment


def arm(revision):
    """The version of ``revision`` went live: its timer starts without a date of their own (a duration, a
    cycle without a start) count from now (``start_due`` anchors them on the adoption); dates stay."""
    deployment = m.ProcessDeployment.objects.filter(revision=revision).first()
    triggers = deployment.triggers.filter(kind=m.ProcessStartTrigger.Kind.TIMER) if deployment else []
    for trigger in triggers:
        timer = deployment.graph["nodes"][trigger.element_id]["event"]["timer"]
        dated = timer["kind"] == "date" or (timer["kind"] == "cycle" and CYCLE.match(timer["value"])["start"])
        if not dated:
            due = start_due(timer, deployment)[0]
            m.ProcessStartTrigger.objects.filter(pk=trigger.pk).update(next_due=due)
