"""Read-only documentation of saved dependencies, independent of run execution."""

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from core.forms import person_label

from .flows import template_definitions, topological_order


def step_actor(step):
    responsibility = (
        person_label(step.assignee) if step.assignee else step.required_role or step.required_capability
    )
    return f"{step.unit or _('Unit of the record')} · {responsibility}"


def template_graph(template, definitions=None):
    steps = {step.code: step for step in template.steps.all()}
    if not steps:
        return None
    definitions = topological_order(definitions or template_definitions(template))
    successors = {code: [] for code in steps}
    for definition in definitions:
        for code in definition.predecessors:
            successors[code].append(definition.code)
    roots = [d.code for d in definitions if not d.predecessors]
    leaves = [d.code for d in definitions if not successors[d.code]]
    first_actor = step_actor(steps[roots[0]])
    nodes = [{"id": "start", "type": "startEvent", "actor": first_actor, "name": _("Flow started")}]
    edges = []

    def edge(source, target):
        edges.append({"source": source, "target": target, "label": ""})

    def gateway(code, actor):
        nodes.append({"id": code, "type": "parallelGateway", "actor": actor, "name": ""})
        return code

    start = "start"
    if len(roots) > 1:
        # Keep flow boundaries outside the step_, fork_ and join_ namespaces.
        start = gateway("flow_fork", first_actor)
        edge("start", start)
    for definition in definitions:
        step = steps[definition.code]
        actor = step_actor(step)
        node_id = f"step_{step.code}"
        if len(definition.predecessors) > 1:
            gateway(f"join_{step.code}", actor)
            edge(f"join_{step.code}", node_id)
        nodes.append(
            {
                "id": node_id,
                "element_id": f"Activity_{node_id}",
                "type": "userTask",
                "name": step.title,
                "actor": actor,
                "documentation": step.description,
                "duration_days": step.duration_days,
                "duration_label": ngettext(
                    "{count} working day", "{count} working days", step.duration_days
                ).format(count=step.duration_days),
                "code": step.code,
            }
        )
        if len(successors[step.code]) > 1:
            gateway(f"fork_{step.code}", actor)
            edge(node_id, f"fork_{step.code}")
    for definition in definitions:
        target = f"join_{definition.code}" if len(definition.predecessors) > 1 else f"step_{definition.code}"
        if not definition.predecessors:
            edge(start, target)
        for predecessor in definition.predecessors:
            source = f"fork_{predecessor}" if len(successors[predecessor]) > 1 else f"step_{predecessor}"
            edge(source, target)
    end_actor = step_actor(steps[leaves[-1]])
    end = gateway("flow_join", end_actor) if len(leaves) > 1 else "end"
    for code in leaves:
        edge(f"step_{code}", end)
    if end != "end":
        edge(end, "end")
    nodes.append({"id": "end", "type": "endEvent", "actor": end_actor, "name": _("Flow completed")})
    return {
        "key": f"template_{template.pk}",
        "name": template.name,
        "description": template.description,
        "nodes": nodes,
        "flows": edges,
    }
