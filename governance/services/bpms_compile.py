"""Compiles an executable TO BE model into the graph its deployment runs.

``compile_model`` validates the executable process (elements, events, structure, expressions,
timers and the records it references) and returns the graph whose shape the runtime relies on;
each problem is labelled with the name and code of the element it concerns (``Review (UT-0003): …``).
``problems`` lists them by element for the modeler, and ``compiled`` returns the graph with its problems
for a page that shows either.
"""

import re
from collections import defaultdict
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop

from core.forms import person_label
from core.holders import resolve_position
from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, Position, Role
from core.permissions import action_capability_candidates, has_action_capability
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
from work.models import TaskFieldDefinition, TaskFieldType, TaskTemplate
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
# Module actions: a module's own operation, run as whoever performed the decision step ``performedBy`` names.
EFFECTS = {"markMilestoneDone", "acceptReleaseDelivery"}
ACTIONS = {"set", "notify", "createTask", "updateRecord", "http", *EFFECTS}
# The parameters each action needs, named as the panel labels them.
REQUIRED_PARAMS = {
    "markMilestoneDone": (
        ("performedBy", gettext_noop("Performed by")),
        ("milestone", gettext_noop("Milestone")),
    ),
    "acceptReleaseDelivery": (
        ("performedBy", gettext_noop("Performed by")),
        ("notes", gettext_noop("Acceptance notes")),
    ),
    "notify": (("to", gettext_noop("Recipient")), ("title", gettext_noop("Title"))),
    "createTask": (("title", gettext_noop("Title")), ("to", gettext_noop("Performer"))),
    "updateRecord": (("action", gettext_noop("Task action")),),
}
# What the platform cannot run, in words; any other refused tag or attribute is named as written.
REFUSED = {
    "inclusiveGateway": gettext_lazy(
        "An inclusive gateway can't run on the platform; use exclusive or parallel gateways."
    ),
    "complexGateway": gettext_lazy(
        "A complex gateway can't run on the platform; use exclusive or parallel gateways."
    ),
    "signalEventDefinition": gettext_lazy("A signal event can't run on the platform; use a message event."),
    "escalationEventDefinition": gettext_lazy(
        "An escalation event can't run on the platform; use an error event."
    ),
    "compensateEventDefinition": gettext_lazy("A compensation event can't run on the platform."),
    "linkEventDefinition": gettext_lazy(
        "A link event can't run on the platform; connect the elements with a flow."
    ),
    "scriptTask": gettext_lazy("A script task can't run on the platform; use a service task."),
    "businessRuleTask": gettext_lazy("A business rule task can't run on the platform; use a service task."),
    "eventSubProcess": gettext_lazy("An event subprocess can't run on the platform; use boundary events."),
    "multiInstanceLoopCharacteristics": gettext_lazy(
        "A multi-instance marker can't run on the platform; remove it."
    ),
    "standardLoopCharacteristics": gettext_lazy(
        "A loop marker can't run on the platform; draw the loop with a gateway."
    ),
}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
TASK_TEMPLATE = "task-template:"
BINDING = "binding:"
KEY = re.compile(r"[a-z][a-z0-9_]*")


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


def _performer(value, empty=None, bindings=None):
    """The problem with a performer reference, or None; ``empty`` asks to choose one (who performs the
    task, by default). ``bindings``, the declared responsibility keys, allows ``binding:<key>`` (a task's or
    lane's performer, set when starting)."""
    if value in {"starter", "owner"}:
        return None
    if bindings is not None and value.startswith(BINDING):
        key = value.removeprefix(BINDING)
        return (
            None if key in bindings else _("The process declares no responsibility “%(key)s”.") % {"key": key}
        )
    if value.startswith("="):
        try:
            check(value[1:])
        except ValidationError as exc:
            return exc.messages[0]
        return None
    kind, _sep, reference = value.partition(":")
    lookups = {
        "user": (get_user_model(), {"pk": reference, "is_active": True}, _("No active user has this id.")),
        "position": (Position, {"pk": reference, "active": True}, _("No active position has this id.")),
        "role": (AccessRole, {"id": reference, "active": True}, _("No active access role has this id.")),
        "capability": (Capability, {"code": reference}, _("No capability has this code.")),
    }
    if kind not in lookups or not reference:
        return empty or _("Choose who performs this task.")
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


def element_label(ident, name):
    """How a problem names its element: "Name (CODE)", or the code of an unnamed one."""
    name = " ".join((name or "").split())  # a label drawn on several lines
    return f"{name} ({ident})" if name else ident


def compile_model(xml, *, unit, owner=None, process_id=None):
    """The graph of the model's executable process; ValidationError lists every problem found.

    ``owner`` is the process owner: a process this one calls or messages must be one the owner can
    operate (not checked when unknown). ``process_id`` is the pk of the process the model is of: a send
    to it reaches this model once in force, so it names a message the model itself waits for."""
    graph, found = compiled(xml, unit=unit, owner=owner, process_id=process_id)
    if found:
        raise ValidationError([problem["text"] for problem in found])
    return graph


def problems(xml, *, unit, owner=None, process_id=None):
    """The problems ``compile_model`` refuses the model for, each {"element": id, "text": "Name (CODE): …"}."""
    return compiled(xml, unit=unit, owner=owner, process_id=process_id)[1]


def compiled(xml, *, unit, owner=None, process_id=None):
    """(graph, problems) of the model's executable process; the graph is complete only without problems."""
    root = _parse(xml)
    found = {}  # (element id, message): None, in the order found
    line = unit_line(unit.pk) if unit is not None else None
    itself = str(process_id) if process_id else None
    to_itself = []  # (send, target code, message): checked on the model's own waits once all nodes are read

    def fail(ident, message):
        found.setdefault((ident, message))

    executable = [p for p in root.findall("b:process", NS) if p.get("isExecutable") == "true"]
    if not executable:
        return None, [{"element": None, "text": _("The model has no executable process.")}]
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
                refused = "eventSubProcess" if name == "subProcess" else name
            elif space not in {BPMN, GOVTIC, *DIAGRAM}:
                refused = name
            foreign = [
                a for a in element.attrib if a.startswith("{") and a[1:].split("}")[0] not in {GOVTIC, XSI}
            ]
            if refused or foreign:
                tag = refused or foreign[0].rsplit("}", 1)[-1]
                fail(
                    code(element),
                    str(REFUSED[tag])
                    if tag in REFUSED
                    else _("“%(element)s” is not supported in an executable process.") % {"element": tag},
                )

    nodes, flows, scope_of = {}, {}, {}

    def collect(container, scope):
        for element in container:
            if _space(element) != BPMN:
                continue
            name = _name(element)
            if name not in FLOW_NODES and name != "sequenceFlow":
                continue
            ident = (element.get("id") or "").strip()
            if not ident:
                fail(scope or pid, _("Every BPMN element must have an id."))
                continue
            if ident in nodes or ident in flows:
                fail(ident, _("Use each element id once."))
                continue
            if name in FLOW_NODES:
                nodes[ident], scope_of[ident] = element, scope
                if name == "subProcess":
                    collect(element, ident)
            else:
                flows[ident] = element

    collect(process, None)

    responsibilities = _responsibilities(process, unit, fail)
    bindings = {item["key"] for item in responsibilities}
    lanes, lane_of = {}, {}

    def collect_lanes(lane_set, performer, lane_unit):
        for lane in lane_set.findall("b:lane", NS):
            ident = lane.get("id")
            own_performer, own_unit = _attr(lane, "performer"), _attr(lane, "unit")
            if own_performer and (problem := _performer(own_performer, bindings=bindings)):
                fail(ident, problem)
            if own_unit and (problem := _unit_problem(own_unit, line)):
                fail(ident, problem)
            # Its own, else its parent's: never a sibling's, read before it.
            performer_here, lane_unit_here = own_performer or performer, own_unit or lane_unit
            lanes[ident] = {"name": lane.get("name", ""), "performer": performer_here, "unit": lane_unit_here}
            for ref in lane.findall("b:flowNodeRef", NS):
                lane_of[_text(ref)] = ident  # a child lane, read later, overrides its parent
            for child in lane.findall("b:childLaneSet", NS):
                collect_lanes(child, performer_here, lane_unit_here)

    for lane_set in process.iter(f"{{{BPMN}}}laneSet"):
        collect_lanes(lane_set, None, None)

    def lane(ident):
        return lane_of.get(ident) or (lane(scope_of[ident]) if scope_of.get(ident) else None)

    messages = {e.get("id"): (e.get("name") or "").strip() for e in root.findall("b:message", NS)}
    errors = {e.get("id"): (e.get("errorCode") or "").strip() for e in root.findall("b:error", NS)}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for ident, element in flows.items():
        src, dst = (element.get("sourceRef") or "").strip(), (element.get("targetRef") or "").strip()
        if src not in nodes or dst not in nodes:
            fail(ident, _("Connect this flow to two elements of the process."))
            continue
        if scope_of[src] != scope_of[dst]:
            fail(ident, _("A flow cannot cross a subprocess boundary."))
            continue
        outgoing[src].append(ident)
        incoming[dst].append(ident)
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
    if not starts[None]:
        fail(pid, _("Add at least one start event to the executable process."))
    reached, queue = set(), [ident for group in starts.values() for ident in group]
    while queue:
        ident = queue.pop()
        if ident not in reached:
            reached.add(ident)
            queue += [flows[f].get("targetRef") for f in outgoing[ident]] + boundaries.get(ident, [])

    graph_nodes = {}
    start_messages = set()
    for ident, element in nodes.items():
        kind = _name(element)
        out = outgoing[ident]
        default = element.get("default")
        if ident not in reached:
            fail(ident, _("Connect this element to a start event."))
        if kind in {"startEvent", "boundaryEvent"} and incoming[ident]:
            fail(ident, _("A start or boundary event takes no incoming flow."))
        if kind == "endEvent" and out:
            fail(ident, _("An end event takes no outgoing flow."))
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
            if not out:
                fail(ident, _("Connect this event-based gateway to at least one event or receive task."))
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
            if (
                kind == "startEvent"
                and scope_of[ident] is None
                and event["type"] == "message"
                and event["message"]
            ):
                if event["message"] in start_messages:
                    fail(ident, _("Use a different message name for each message start event."))
                else:
                    start_messages.add(event["message"])

        task, separate_from, decision, evidence, duration = None, [], None, False, None
        if kind in {"userTask", "manualTask"}:
            task, decision, evidence = _task(
                element, kind, lanes.get(lane(ident)) or {}, fail, line, unit, bindings
            )
            separate_from = _separate_from(element, nodes, fail)
            duration = _duration(element, fail)
        action = None
        if kind in {"serviceTask", "sendTask", "intermediateThrowEvent"}:
            action = _action(element, kind, fail, unit, line, nodes)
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
                # Performed as its lane says, as a task is: by its person too (a lane's refused unit is its own).
                performer, where = ((lanes.get(lane(ident)) or {}).get(key) for key in ("performer", "unit"))
                if not performer:
                    fail(ident, _("Choose who performs this task."))
                elif not (where and _unit_problem(where, line)) and (
                    problem := _cannot_perform(performer, where or unit)
                ):
                    fail(ident, problem)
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
                elif pk and pk == itself:
                    to_itself.append((ident, target, event["message"]))
                elif pk and (problem := _unwaited(pk, target, event["message"])):
                    fail(ident, problem)
                send = {"target_process": pk} if pk else None
            elif _attr(element, "connector"):
                send = {"connector": _attr(element, "connector")}
        # The variables this node writes, whether or not its call or send target resolved.
        written = {action["result"]} if action else set()
        if action and (action["type"] == "set" or target):
            written |= set(action["params"])  # a send's parameters become the target's variables
        written_names = {name for name in (written | {result, *params}) if name}
        if any(not name.isidentifier() or name.startswith("_") for name in written_names):
            fail(
                ident,
                _(
                    "A variable name has only letters, digits and underscores, "
                    "and does not start with a digit or underscore."
                ),
            )
        if problem := reserved_problem(written_names):  # and a call's result and parameters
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
            # Task rules the engine and project adapter read: whom the performer must differ from, the field
            # whose value is the outcome, and whether closing asks for evidence.
            "separate_from": separate_from,
            "decision": decision,
            "evidence_required": evidence,
            "duration": duration,  # planned working days (govtic:duration), for planning only
            "action": action,
            "call": call,
            "send": send,
            "default": default,
            "form": _form(element, scope_of[ident], fail) if kind == "startEvent" else None,
        }
    for ident, target, message in to_itself:
        if problem := _unwaited(itself, target, message, graph_nodes):
            fail(ident, problem)
    if not any(
        (graph_nodes[ident]["event"] or {}).get("type") == "conditional"
        and graph_nodes[ident]["event"]["object_type"] == "work.task"
        for ident in starts[None]
    ):  # only a task event makes an instance about a task, the one updateRecord moves
        for ident, node in graph_nodes.items():
            if (node["action"] or {}).get("type") == "updateRecord":
                fail(ident, _("Update record needs the process to start from a task event."))
    # Working days kept between the end of a record's flow and its target (``govtic:safetyMargin``).
    margin = _duration(process, fail, "safetyMargin") or 0
    names = {e.get("id"): e.get("name") for e in root.iter() if e.get("id")}
    labelled = [
        {"element": ident, "text": f"{element_label(ident, names.get(ident))}: {message}"}
        for ident, message in found
    ]
    graph = {
        "process": pid,
        "margin": margin,
        "responsibilities": responsibilities,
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
    return graph, labelled


def project_problems(graph):
    """Why the compiled ``graph`` can't run in a project, one text per element; empty when it can: a person (the
    project manager) starts it, and it updates no record. Its called processes and the tasks it creates stay in
    the project (``bpms_engine``). A start on a project event runs in that event's project."""
    texts = [
        f"{element_label(ident, node['name'])}: "
        + _("Update record needs a record the instance is about; a project instance has none.")
        for ident, node in graph["nodes"].items()
        if (node["action"] or {}).get("type") == "updateRecord"
    ]
    if not any(
        (event := graph["nodes"][ident]["event"]) is None
        or (
            event["type"] == "conditional"
            and bpms_events.project_bound(event["object_type"], event["trigger"])
        )
        for ident in graph["starts"]
    ):
        texts.append(
            _("The process can run in a project only with a start by a person or on a project event.")
        )
    return texts


STEP_KINDS = {"startEvent", "endEvent", "userTask", "manualTask", "parallelGateway"}


def profile(graph):
    """Why the compiled ``graph`` is not a list of steps, one text per element; empty when it is (the steps
    profile): one start without a trigger or form, user and manual tasks, parallel gateways that either split
    or join (no merge or split without one), one end without a trigger, no conditions, no lanes and no loops."""
    from governance.services.bpms_summary import kind_text  # the summary imports this module

    nodes, texts = graph["nodes"], []
    top = [node["kind"] for node in nodes.values() if node["scope"] is None]
    if top.count("startEvent") != 1 or top.count("endEvent") != 1:
        texts.append(_("A list of steps has exactly one start event and one end event."))
    for ident, node in nodes.items():
        label, kind = element_label(ident, node["name"]), node["kind"]
        event = (node["event"] or {}).get("type") or ""
        if node["scope"]:  # inside a subprocess, named as such
            continue
        if kind not in STEP_KINDS or event:
            kind = kind_text(f"{event.capitalize()}{kind[0].upper()}{kind[1:]}")
            texts.append(_("Uses %(kind)s %(element)s.") % {"kind": kind, "element": label})
            continue
        if node["form"]:
            texts.append(_("Uses a start form on %(element)s.") % {"element": label})
        if kind == "parallelGateway" and len(node["in"]) > 1 and len(node["out"]) > 1:
            texts.append(_("%(element)s both joins and splits the flow.") % {"element": label})
        # Only gateways merge or split: steps written back put a gateway there, which a plain merge is not.
        if kind != "parallelGateway" and len(node["in"]) > 1:
            texts.append(_("%(element)s is reached by several flows without a gateway.") % {"element": label})
        if kind != "parallelGateway" and len(node["out"]) > 1:
            texts.append(_("%(element)s leads to several flows without a gateway.") % {"element": label})
    for ident, lane in graph["lanes"].items():
        texts.append(
            _("Uses %(kind)s %(element)s.")
            % {"kind": kind_text("lane"), "element": element_label(ident, lane["name"])}
        )
    texts += [
        _("Uses a condition on %(element)s.") % {"element": ident}
        for ident, f in graph["flows"].items()
        if f["cond"]
    ]
    if (target := _loop(graph)) is not None:
        texts.append(
            _("The flow loops back to %(element)s.")
            % {"element": element_label(target, nodes[target]["name"])}
        )
    if not texts and not any(kind in {"userTask", "manualTask"} for kind in top):
        texts.append(_("A list of steps needs at least one step."))
    return texts


def _loop(graph):
    """The element a flow loops back to, depth first from the starts, or None."""
    nodes, state = graph["nodes"], {}
    for root in graph["starts"]:
        state[root], stack = "open", [(root, iter(nodes[root]["out"]))]
        while stack:
            ident, out = stack[-1]
            if (flow := next(out, None)) is None:
                state[ident] = "done"
                stack.pop()
                continue
            target = graph["flows"][flow]["dst"]
            if state.get(target) == "open":
                return target
            if target in nodes and target not in state:
                state[target] = "open"
                stack.append((target, iter(nodes[target]["out"])))
    return None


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


def _form(element, scope, fail):
    """The task template a start event takes as its form (``govtic:template``), whose fields the start asks for
    and gives the instance as variables: only a top-level start without a trigger, which a person starts."""
    ident, template = element.get("id"), _attr(element, "template")
    if not template:
        return None
    if scope or _definitions(element):
        fail(ident, _("Only a start by a person or the API takes a form."))
    elif not _exists(TaskTemplate, pk=template, active=True):
        fail(ident, _("No active task template has this id."))
    else:
        for problem in _reserved_fields(template):  # its values become variables
            fail(ident, problem)
    return template


def _extension(element, name, fail):
    """{name: value} of the element's govtic:preset or govtic:param entries."""
    values = {}
    for container in element.findall("b:extensionElements", NS):
        for item in container:
            if _space(item) == GOVTIC and _name(item).lower() == name:
                if not (item.get("name") or "").strip():
                    fail(
                        element.get("id"),
                        _("Name every initial value.") if name == "preset" else _("Name every parameter."),
                    )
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


def _task(element, kind, lane, fail, line, process_unit, bindings):
    """(task, decision field, evidence required) of a user or manual task."""
    ident = element.get("id")
    performer, unit, template, due = (_attr(element, a) for a in ("performer", "unit", "template", "dueIn"))
    decision, evidence = _attr(element, "decision"), _attr(element, "evidenceRequired")
    if performer and (problem := _performer(performer, bindings=bindings)):
        fail(ident, problem)
    if not (performer or lane.get("performer")):
        fail(ident, _("Choose who performs this task."))
    where = unit or lane.get("unit")  # else the process unit
    if where and (problem := _unit_problem(where, line)):
        if unit:  # a lane's unit is the lane's problem
            fail(ident, problem)
    elif problem := _cannot_perform(performer or lane.get("performer"), where or process_unit):
        fail(ident, problem)
    fields = None  # the active fields of a valid template
    if template and (kind != "userTask" or not _exists(TaskTemplate, pk=template, active=True)):
        fail(ident, _("No active task template has this id."))
    elif template:
        for problem in _reserved_fields(template):
            fail(ident, problem)
        fields = dict(
            TaskFieldDefinition.objects.filter(template_id=template, active=True).values_list(
                "key", "field_type"
            )
        )
    if decision and not template:
        fail(ident, _("A decision field needs a task template: choose one or remove it."))
    elif decision and fields is not None and fields.get(decision) != TaskFieldType.CHOICE:
        fail(
            ident,
            _("The decision field “%(field)s” is not an active choice field of the template.")
            % {"field": decision},
        )
    if evidence not in {None, "true", "false"}:
        fail(ident, _("Set evidence required to true or false."))
    if due:
        try:
            check_timer("duration", due)
        except ValidationError as exc:
            fail(ident, exc.messages[0])
    presets = _extension(element, "preset", fail) if kind == "userTask" else {}
    _values(ident, presets.values(), fail)
    if presets and not template:
        fail(ident, _("Initial values need a task template: choose one or remove them."))
    for name in presets if fields is not None else ():
        if name and name not in fields:  # a field deactivated or removed since its value was set
            fail(
                ident,
                _("Remove the initial value “%(field)s”: the template has no such active field.")
                % {"field": name},
            )
    return (
        {
            "performer": performer or lane.get("performer"),
            "unit": unit or lane.get("unit"),
            "template": template,
            "due_in": due,
            "presets": presets,
        },
        decision,
        evidence == "true",
    )


MAX_WORKING_DAYS = 3650


def _duration(element, fail, name="duration"):
    """The planned working days of a user or manual task (``govtic:duration``), or None; a process's safety
    margin (``govtic:safetyMargin``) too."""
    value = _attr(element, name)
    if value is None:
        return None
    if not (value.isascii() and value.isdigit()):
        message = (
            _("Enter the planned duration as a whole number of working days.")
            if name == "duration"
            else _("Enter the safety margin as a whole number of working days.")
        )
        fail(element.get("id"), message)
        return None
    days = int(value)
    minimum = 1 if name == "duration" else 0
    if not minimum <= days <= MAX_WORKING_DAYS:
        message = (
            _("Enter the planned duration between 1 and 3,650 working days.")
            if name == "duration"
            else _("Enter the safety margin between 0 and 3,650 working days.")
        )
        fail(element.get("id"), message)
        return None
    return days


def _separate_from(element, nodes, fail):
    """The user and manual tasks whose performer must not perform this one (``govtic:separateFrom``)."""
    ident, found = element.get("id"), []
    for other in (_attr(element, "separateFrom") or "").split(","):
        other = other.strip()
        if not other or other in found:
            continue
        if other == ident:
            fail(ident, _("A task can't be separated from itself."))
        elif other not in nodes or _name(nodes[other]) not in {"userTask", "manualTask"}:
            fail(ident, _("“%(element)s” is not a user or manual task of this process.") % {"element": other})
        else:
            found.append(other)
    return found


def _responsibilities(process, unit, fail):
    """The responsibilities the process declares (``govtic:responsibility``), in document order: who a
    ``binding:<key>`` performer is is set when starting, from the ``default`` pool unless chosen."""
    ident, found = process.get("id"), []
    for container in process.findall("b:extensionElements", NS):
        for item in container:
            if _space(item) != GOVTIC or _name(item).lower() != "responsibility":
                continue
            key, name, default = ((item.get(a) or "").strip() or None for a in ("key", "name", "default"))
            if not KEY.fullmatch(key or ""):
                fail(
                    ident,
                    _(
                        "Write the responsibility key “%(key)s” in lowercase letters, digits and underscores, "
                        "starting with a letter."
                    )
                    % {"key": key or ""},
                )
            elif key in {other["key"] for other in found}:
                fail(ident, _("Use each responsibility key once: “%(key)s”.") % {"key": key})
                continue
            if not name:
                fail(ident, _("Name the responsibility “%(key)s”.") % {"key": key or ""})
            if default and default.partition(":")[0] not in {"role", "capability"}:
                fail(
                    ident,
                    _("The default of the responsibility “%(key)s” is a role or a capability.")
                    % {"key": key or ""},
                )
            elif default and (problem := _performer(default) or _cannot_perform(default, unit)):
                fail(ident, problem)
            found.append({"key": key, "name": name, "default": default})
    return found


def task_roles():
    """The active roles whose holders may carry out tasks (TASKS_MANAGE "execute", as ``eligible_users`` counts
    it: the administrator role grants configuration, never business work)."""
    codes = action_capability_candidates(CapabilityCode.TASKS_MANAGE, "execute")
    return (
        AccessRole.objects.filter(active=True, capabilities__code__in=codes)
        .exclude(code=Role.ADMIN)
        .distinct()
    )


def _cannot_perform(performer, unit):
    """Why the person or role a task names can't carry it out in ``unit`` (its unit, a pk or the process unit),
    or None: who completes a task must carry out tasks there (``work.permissions.can_execute_task``), and a
    role's pool waits for ever unless its holders may (``task_roles``)."""
    kind, _sep, reference = (performer or "").partition(":")
    if kind == "role":
        try:
            if task_roles().filter(id=reference).exists():
                return None
            role = AccessRole.objects.filter(id=reference, active=True).first()  # else refused as missing
        except (ValueError, ValidationError):  # a malformed id, refused as such
            return None
        return role and _("The role {role} cannot carry out tasks: choose a role that can.").format(
            role=role.display_name
        )
    if kind == "position" and unit:
        # Whoever occupies it now (or the seat above when vacant), and only a position of the unit line.
        try:
            position = (
                Position.objects.filter(pk=reference, active=True).select_related("unit", "occupant").first()
            )
            unit_pk = getattr(unit, "pk", unit)
        except (ValueError, ValidationError):  # a malformed id, refused as such
            return None
        if position is None:
            return None
        if str(position.unit_id) not in unit_line(unit_pk):
            return _("The position {position} isn't in this process's units.").format(position=position)
        occupant = resolve_position(position)
        reference = str(occupant) if occupant else ""
        kind = "user"
    if kind != "user" or not (reference.isascii() and reference.isdigit()) or not unit:
        return None
    person = get_user_model().objects.filter(pk=reference, is_active=True).first()
    try:
        unit = OrganizationUnit.objects.filter(pk=getattr(unit, "pk", unit)).first() if person else None
    except (ValueError, ValidationError):  # a malformed id, refused as such
        return None
    if unit and not has_action_capability(
        person, CapabilityCode.TASKS_MANAGE, "execute", unit_id=str(unit.pk)
    ):
        return _("{person} cannot carry out tasks in {unit}.").format(person=person_label(person), unit=unit)
    return None


def message_waits(nodes):
    """The message names that the compiled ``nodes`` wait for (a start, receive or catch of that name)."""
    return {
        node["event"]["message"]
        for node in nodes.values()
        if node["kind"] in {"startEvent", "receiveTask", "intermediateCatchEvent", "boundaryEvent"}
        and (node["event"] or {}).get("type") == "message"
        and node["event"]["message"]
    }


def _unwaited(pk, code, message, nodes=None):
    """Why a send of ``message`` to the process ``pk`` (code ``code``) finds nothing waiting for it, or None:
    ``nodes``, the model's own when it sends to its own process, else the live or pilot version of the target
    must wait for that name; a target without either is designed alongside."""
    from governance.services.bpms_engine import waited_messages  # the engine imports this module

    if nodes is not None:
        waited = message_waits(nodes)
    else:
        waited = waited_messages(m.ITProcess.objects.filter(pk=pk)).get(code)
    if waited is not None and message not in waited:
        return _("The process “%(code)s” doesn't wait for the message “%(message)s”.") % {
            "code": code,
            "message": message,
        }
    return None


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
        or any(encoded in parts.path.lower() for encoded in ("%2e", "%2f", "%5c", "%25"))
        or ".." in unquote(parts.path).split("/")
    ):
        return _("Enter a path relative to the connector, such as /cases?status=open.")
    return None


def _action(element, kind, fail, unit, line, nodes):
    """The action of a service task, send task or message throw.

    Parameters are values, except ``to`` (a performer), ``template`` and ``unit`` (ids), ``due_in``
    (a duration, which may be a value too) and a module action's ``performedBy`` (a user or manual task).
    """
    ident = element.get("id")
    action = _attr(element, "action") if kind == "serviceTask" else None
    if kind == "serviceTask" and action not in ACTIONS:
        fail(ident, _("Choose the action of this service task."))
    params = _extension(element, "param", fail)
    plain = {"to", "template", "unit", "due_in"} if action in {"notify", "createTask"} else set()
    if action in EFFECTS:
        plain = {"performedBy"}
        step = params.get("performedBy")
        if step and (step not in nodes or _name(nodes[step]) not in {"userTask", "manualTask"}):
            fail(ident, _("“%(element)s” is not a user or manual task of this process.") % {"element": step})
    _values(ident, (text for name, text in params.items() if name not in plain), fail)
    missing = [_(label) for name, label in REQUIRED_PARAMS.get(action, ()) if not params.get(name)]
    if missing:
        fail(ident, _("Fill in: {value0}.").format(value0=", ".join(missing)))
    chosen = params.get("action") if action == "updateRecord" else None
    if chosen and not computed(chosen) and chosen not in TASK_ACTIONS:  # a computed one: when the step runs
        fail(ident, _("Choose the task action."))
    if action == "set" and not params:
        fail(ident, _("Set at least one variable as a parameter."))
    recipient = _("Choose the recipient.") if action == "notify" else None
    if params.get("to") and plain and (problem := _performer(params["to"], recipient)):
        fail(ident, problem)
    if action == "createTask":
        if params.get("template") and not _exists(TaskTemplate, pk=params["template"], active=True):
            fail(ident, _("No active task template has this id."))
        if params.get("unit") and (problem := _unit_problem(params["unit"], line)):
            fail(ident, problem)
        elif problem := _cannot_perform(params.get("to"), params.get("unit") or unit):  # as a task's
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
    graph = compile_model(revision.xml, unit=unit, owner=owner, process_id=revision.cycle.process_id)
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
                raise ValidationError([f"{element_label(ident, graph['nodes'][ident]['name'])}: {problem}"])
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
