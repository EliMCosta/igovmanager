"""A process as a list of steps: the steps profile of an executable model (``bpms_compile.profile``) read
into steps and written back as BPMN with a generated diagram. Pure: nothing is saved here.

A step is a dict: ``code`` (the element id, "" for a new step), ``name``, ``performer``, ``unit`` (id or ""),
``duration`` (planned working days or None), ``due_in``, ``template`` (id or ""), ``presets`` ({field: text}),
``predecessors`` (codes; [] runs it after the start), ``description``, ``decision``, ``separate_from``
(codes), ``evidence_required`` and ``manual`` (a manual task, done outside the platform).
"""

import heapq
import xml.etree.ElementTree as ET
from collections import defaultdict

from defusedxml.ElementTree import fromstring
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from governance.services import bpms_compile

BPMN = bpms_compile.BPMN
BPMNDI = "http://www.omg.org/spec/BPMN/20100524/DI"
DC = "http://www.omg.org/spec/DD/20100524/DC"
STEPS = {"userTask", "manualTask"}
START, END = "Start_1", "End_1"
# Shape sizes and the grid: one column per rank of the longest path from the start, one row per element in it.
SIZES = {"task": (100, 80), "event": (36, 36), "gateway": (50, 50)}
LEFT, TOP, COLUMN, ROW = 150, 100, 180, 120


def steps_from_xml(xml):
    """(steps, responsibilities, problems, frame) of a model: the problems say why it is not a list of steps
    (``profile``); its steps are then read as well as they can be, for a list only to look at. The frame
    names the ids of what surrounds the steps by role (``_frame``), for ``xml_from_steps`` to keep them."""
    graph, found = bpms_compile.compiled(xml, unit=None)
    if graph is None:
        return [], [], [problem["text"] for problem in found], {}
    nodes = graph["nodes"]
    predecessors = step_predecessors(graph)
    steps = list(predecessors)
    places = _places(xml)
    order = _ordered(steps, predecessors, lambda ident: (*places.get(ident, (float("inf"),) * 2), ident))
    rank = {ident: index for index, ident in enumerate(order)}
    return (
        [_step(ident, nodes[ident], sorted(predecessors[ident], key=rank.get)) for ident in order],
        graph["responsibilities"],
        bpms_compile.profile(graph),
        _frame(graph),
    )


def step_predecessors(graph):
    """{step id: the steps right before it, through gateways} of a compiled graph's top-level user and manual
    tasks; a step right after the start has none."""
    nodes, flows = graph["nodes"], graph["flows"]

    def before(ident, seen):
        found = []
        for flow in nodes[ident]["in"]:
            source = flows[flow]["src"]
            if source in seen or source not in nodes:
                continue
            seen.add(source)
            if nodes[source]["kind"] in STEPS:
                found.append(source)
            elif nodes[source]["kind"] != "startEvent":
                found += before(source, seen)
        return found

    return {
        ident: before(ident, {ident})
        for ident, node in nodes.items()
        if node["kind"] in STEPS and not node["scope"]
    }


def _frame(graph):
    """{role: id} of the start ("start"), the end ("end"), the gateways that split from or join into a step,
    the start or the end ("split:<code>", "join:<code>", "join:end") and the flows between those and the steps
    ("flow:<role>><role>"), the names of the start and the end ("name:start", "name:end") and the process's
    safety margin ("margin", working days); the first of a role counts."""
    nodes, flows = graph["nodes"], graph["flows"]
    roles = {}
    for ident, node in nodes.items():
        if node["scope"] is None and node["kind"] in STEPS:
            roles[ident] = ident
        elif node["scope"] is None and node["kind"] in {"startEvent", "endEvent"}:
            roles[ident] = "start" if node["kind"] == "startEvent" else "end"
    for ident, node in nodes.items():
        if node["kind"] != "parallelGateway" or node["scope"] is not None:
            continue
        sources = [roles.get(flows[flow]["src"]) for flow in node["in"]]
        targets = [roles.get(flows[flow]["dst"]) for flow in node["out"]]
        if len(sources) == 1 and len(targets) > 1 and sources[0]:
            roles[ident] = f"split:{sources[0]}"
        elif len(sources) > 1 and len(targets) == 1 and targets[0]:
            roles[ident] = f"join:{targets[0]}"
    frame = {"margin": graph.get("margin") or 0}
    for ident, role in roles.items():
        if role != ident:  # a step keeps its code anyway
            frame.setdefault(role, ident)
        if role in {"start", "end"}:  # and their names ("name:start", "name:end")
            frame.setdefault(f"name:{role}", nodes[ident]["name"])
    for ident, flow in flows.items():
        if flow["src"] in roles and flow["dst"] in roles:
            frame.setdefault(f"flow:{roles[flow['src']]}>{roles[flow['dst']]}", ident)
    return frame


def _places(xml):
    """{element id: (x, y)} of the diagram's shapes."""
    places = {}
    for shape in fromstring(xml, forbid_dtd=True).iter(f"{{{BPMNDI}}}BPMNShape"):
        bounds = shape.find(f"{{{DC}}}Bounds")
        if bounds is not None:
            try:
                places[shape.get("bpmnElement")] = (float(bounds.get("x")), float(bounds.get("y")))
            except (TypeError, ValueError):
                continue
    return places


def _ordered(idents, predecessors, key):
    """``idents`` after their predecessors, the smallest ``key`` first among those ready; those in a loop last."""
    waiting = {ident: len(set(predecessors[ident])) for ident in idents}
    after = defaultdict(list)
    for ident in idents:
        for other in set(predecessors[ident]):
            after[other].append(ident)
    ready = [(key(ident), ident) for ident in idents if not waiting[ident]]
    heapq.heapify(ready)
    order = []
    while ready:
        ident = heapq.heappop(ready)[1]
        order.append(ident)
        for other in after[ident]:
            waiting[other] -= 1
            if not waiting[other]:
                heapq.heappush(ready, (key(other), other))
    return order + sorted((ident for ident in idents if ident not in order), key=key)


def _step(ident, node, predecessors):
    task = node["task"] or {}
    return {
        "code": ident,
        "name": node["name"],
        "performer": task.get("performer") or "",
        "unit": task.get("unit") or "",
        "duration": node.get("duration"),
        "due_in": task.get("due_in") or "",
        "template": task.get("template") or "",
        "presets": dict(task.get("presets") or {}),
        "predecessors": predecessors,
        "description": node["doc"],
        "decision": node["decision"] or "",
        "separate_from": list(node["separate_from"]),
        "evidence_required": node["evidence_required"],
        "manual": node["kind"] == "manualTask",
    }


def xml_from_steps(steps, responsibilities, *, process_code, name, frame=None):
    """The BPMN of ``steps``: start, the steps as their predecessors say, end, with parallel gateways where
    a step (or the start) leads to several steps (``split_<source>``) and where several lead to a step (or
    the end: ``join_<target>``), and a diagram worked out from the steps alone, the same for the same steps.

    ``process_code`` is the id of the process element (``Process_1`` when empty). A step keeps its code as
    its id; a new one is ``Step_<n>`` (its place in ``steps``) until the model is saved and coded. ``frame``,
    from ``steps_from_xml``, gives the ids of the start, the end, the gateways and the flows whose role remains,
    so saving the same steps again recodes nothing; a new role gets a temporary id; its "margin" is the process's
    safety margin.
    ValidationError names a repeated code, an unknown predecessor, a step after itself or a loop."""
    from work.flows import StepDefinition, topological_order  # the planning of flows of records

    if not steps:
        raise ValidationError(_("A flow needs at least one step."))
    process_id = process_code or "Process_1"
    reserved = {START, END, process_id}
    used, idents, seen_idents = {step.get("code") for step in steps if step.get("code")} | reserved, [], set()
    for index, step in enumerate(steps, 1):
        ident = step.get("code")
        if ident:
            if (
                not isinstance(ident, str)
                or ident != ident.strip()
                or ident in reserved
                or ident.startswith(("join_", "split_"))
            ):
                raise ValidationError(_("Invalid step code “%(code)s”.") % {"code": ident})
            if ident in seen_idents:
                raise ValidationError(_("Step code %(code)s is repeated.") % {"code": ident})
        else:
            while not ident or ident in used:  # a new step: the next free Step_<n>
                ident, index = f"Step_{index}", index + 1
        used.add(ident)
        seen_idents.add(ident)
        idents.append(ident)
    by_id = dict(zip(idents, steps, strict=True))
    for ident in idents:
        for other in by_id[ident].get("separate_from") or ():
            if other == ident or other not in by_id:
                raise ValidationError(
                    _("Step “%(code)s” cannot be separated from unknown step “%(other)s”.")
                    % {"code": ident, "other": other}
                )
    before = {ident: list(dict.fromkeys(by_id[ident].get("predecessors") or ())) for ident in idents}
    flowing = [
        step.code for step in topological_order([StepDefinition(i, 0, tuple(before[i])) for i in idents])
    ]

    # The graph: start → steps → end, with a gateway wherever several flows leave or reach an element.
    after = {START: [], **{ident: [] for ident in idents}}
    for ident in idents:
        for source in before[ident] or [START]:
            after[source].append(ident)
    for ident in idents:
        if not after[ident]:
            after[ident].append(END)
    reached = defaultdict(list)
    for source, targets in after.items():
        for target in targets:
            reached[target].append(source)

    def around(ident, kind):  # the element between the gateways that join into it and split from it
        return (
            [(f"join_{ident}", "parallelGateway")] * (len(reached[ident]) > 1)
            + [(ident, kind)]
            + [(f"split_{ident}", "parallelGateway")] * (len(after.get(ident, ())) > 1)
        )

    def task(ident):
        return "manualTask" if by_id[ident].get("manual") else "userTask"

    # In the order given (the file and the rows), and in flow order (the columns).
    kinds = dict(
        [
            *around(START, "startEvent"),
            *(n for i in idents for n in around(i, task(i))),
            *around(END, "endEvent"),
        ]
    )
    flow_order = [
        ident
        for ident, _kind in [
            *around(START, ""),
            *(n for i in flowing for n in around(i, "")),
            *around(END, ""),
        ]
    ]
    edges = []
    for target in [*idents, END]:
        joined = len(reached[target]) > 1
        for source in reached[target]:
            edges.append(
                (
                    f"split_{source}" if len(after[source]) > 1 else source,
                    f"join_{target}" if joined else target,
                )
            )
        if joined:
            edges.append((f"join_{target}", target))
    edges += [(ident, f"split_{ident}") for ident in [START, *idents] if len(after[ident]) > 1]
    position = {ident: index for index, ident in enumerate(kinds)}
    edges.sort(key=lambda edge: (position[edge[0]], position[edge[1]]))

    # The ids: a step's code, else the frame's id for the element's role, else a temporary one never taken.
    def role(node):
        if node in by_id:
            return node
        if node in {START, END}:
            return "start" if node == START else "end"
        kind, _sep, around_node = node.partition("_")
        return f"{kind}:{role(around_node)}"

    frame, taken, final = frame or {}, {process_id, *idents}, {ident: ident for ident in idents}
    flow_roles = [f"flow:{role(source)}>{role(target)}" for source, target in edges]
    wanted = [(node, role(node)) for node in kinds if node not in by_id] + list(enumerate(flow_roles))
    for key, wanted_role in wanted:
        if frame.get(wanted_role) and frame[wanted_role] not in taken:
            final[key] = frame[wanted_role]
            taken.add(final[key])
    counter = 0
    for key, _role in wanted:
        if key not in final:
            temporary = key if isinstance(key, str) else None
            while temporary is None or temporary in taken:
                counter += 1
                temporary = f"{key}_{counter}" if isinstance(key, str) else f"Flow_{counter}"
            final[key] = temporary
            taken.add(temporary)
    flow_ids = [final[index] for index in range(len(edges))]
    kinds = {final[node]: kind for node, kind in kinds.items()}
    flow_order = [final[node] for node in flow_order]
    edges = [(final[source], final[target]) for source, target in edges]

    root = ET.Element(
        "definitions",
        {
            "xmlns": BPMN,
            "xmlns:bpmndi": BPMNDI,
            "xmlns:dc": DC,
            "xmlns:di": "http://www.omg.org/spec/DD/20100524/DI",
            "xmlns:govtic": bpms_compile.GOVTIC,
            "id": "Definitions_1",
            "targetNamespace": "https://govtic.org/bpmn",
        },
    )
    process = ET.SubElement(
        root,
        "process",
        {"id": process_id, "name": name, "isExecutable": "true"}
        | ({"govtic:safetyMargin": str(frame["margin"])} if frame.get("margin") else {}),
    )
    if responsibilities:
        extensions = ET.SubElement(process, "extensionElements")
        for item in responsibilities:
            ET.SubElement(
                extensions,
                "govtic:responsibility",
                {key: item[key] for key in ("key", "name", "default") if item.get(key)},
            )
    elements = {}
    for ident, kind in kinds.items():
        attributes = {"id": ident}
        step = by_id.get(ident)
        if kind in STEPS:
            attributes |= {"name": step.get("name") or ""} | _attributes(step)
        elif kind == "startEvent":  # the name it has, else a default one
            attributes["name"] = frame["name:start"] if "name:start" in frame else _("Start")
        elif kind == "endEvent":
            attributes["name"] = frame["name:end"] if "name:end" in frame else _("End")
        element = elements[ident] = ET.SubElement(process, kind, attributes)
        if kind in STEPS:
            if step.get("description"):
                ET.SubElement(element, "documentation").text = step["description"]
            if step.get("presets"):
                extensions = ET.SubElement(element, "extensionElements")
                for key, value in step["presets"].items():
                    ET.SubElement(extensions, "govtic:preset", {"name": key, "value": str(value)})
    for ident, (source, target) in zip(flow_ids, edges, strict=True):
        ET.SubElement(elements[source], "outgoing").text = ident
        ET.SubElement(elements[target], "incoming").text = ident
    for ident, (source, target) in zip(flow_ids, edges, strict=True):
        ET.SubElement(process, "sequenceFlow", {"id": ident, "sourceRef": source, "targetRef": target})
    _diagram(root, process_id, kinds, flow_order, list(zip(flow_ids, edges, strict=True)))
    return ET.tostring(root, encoding="unicode")


def _attributes(step):
    """The govtic attributes of a step's task, only those set."""
    values = {
        "govtic:performer": step.get("performer"),
        "govtic:unit": step.get("unit"),
        "govtic:template": step.get("template"),
        "govtic:dueIn": step.get("due_in"),
        "govtic:duration": "" if step.get("duration") is None else str(step["duration"]),
        "govtic:decision": step.get("decision"),
        "govtic:separateFrom": ",".join(step.get("separate_from") or ()),
        "govtic:evidenceRequired": "true" if step.get("evidence_required") else "",
    }
    return {key: str(value) for key, value in values.items() if value}


def _diagram(root, process_id, kinds, flow_order, flows):
    """Shapes on a grid (column: the longest path from the start; row: the order within the column) and
    flows drawn right, then down or up, then right; ``flow_order`` lists every element after its sources."""
    rank, sources = {}, defaultdict(list)
    for _flow, (source, target) in flows:
        sources[target].append(source)
    for ident in flow_order:
        rank[ident] = max((rank[source] + 1 for source in sources[ident]), default=0)
    rows, center = defaultdict(int), {}
    for ident in kinds:
        column = rank[ident]
        center[ident] = (LEFT + column * COLUMN + 50, TOP + rows[column] * ROW + 40)
        rows[column] += 1
    plane = ET.SubElement(
        ET.SubElement(root, "bpmndi:BPMNDiagram", {"id": "Diagram_1"}),
        "bpmndi:BPMNPlane",
        {"id": "Plane_1", "bpmnElement": process_id},
    )
    size = {}
    for ident, kind in kinds.items():
        width, height = size[ident] = SIZES[
            "task" if kind in STEPS else "gateway" if kind == "parallelGateway" else "event"
        ]
        x, y = center[ident]
        shape = ET.SubElement(plane, "bpmndi:BPMNShape", {"id": f"{ident}_di", "bpmnElement": ident})
        bounds = {"x": x - width // 2, "y": y - height // 2, "width": width, "height": height}
        ET.SubElement(shape, "dc:Bounds", {key: str(value) for key, value in bounds.items()})
    for ident, (source, target) in flows:
        (sx, sy), (tx, ty) = center[source], center[target]
        start, end = sx + size[source][0] // 2, tx - size[target][0] // 2
        middle = (start + end) // 2
        points = (
            [(start, sy), (end, ty)] if sy == ty else [(start, sy), (middle, sy), (middle, ty), (end, ty)]
        )
        edge = ET.SubElement(plane, "bpmndi:BPMNEdge", {"id": f"{ident}_di", "bpmnElement": ident})
        for x, y in points:
            ET.SubElement(edge, "di:waypoint", {"x": str(x), "y": str(y)})


def rearranged(xml):
    """Whether saving the steps of ``xml`` as they are would move its shapes: a diagram drawn in the modeler.
    False for a model that is not a list of steps (the steps editor does not save it)."""
    steps, responsibilities, problems, frame = steps_from_xml(xml)
    if problems or not steps:
        return False
    process = fromstring(xml, forbid_dtd=True).find(f"{{{BPMN}}}process")
    again = xml_from_steps(
        steps, responsibilities, process_code=process.get("id", ""), name=process.get("name", ""), frame=frame
    )
    return _places(again) != _places(xml)
