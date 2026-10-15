"""Minimal BPMN documents for executable-model tests: semantic XML only, no DI (nothing requires it)."""

NAMESPACES = (
    'xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" '
    'xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:govtic="https://govtic.org/schema/bpmn/1.0"'
)


def definitions(body, *, executable=True, root="", process_id="P-0001"):
    """One process ``process_id`` holding ``body``; ``root`` holds messages, errors and collaborations."""
    flag = "true" if executable else "false"
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<bpmn:definitions {NAMESPACES} id="Definitions_1" '
        f'targetNamespace="https://govtic.org/bpmn">{root}'
        f'<bpmn:process id="{process_id}" isExecutable="{flag}">{body}</bpmn:process></bpmn:definitions>'
    )


def flow(ident, source, target, condition=None):
    if condition is None:
        return f'<bpmn:sequenceFlow id="{ident}" sourceRef="{source}" targetRef="{target}" />'
    return (
        f'<bpmn:sequenceFlow id="{ident}" sourceRef="{source}" targetRef="{target}">'
        f'<bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">{condition}</bpmn:conditionExpression>'
        "</bpmn:sequenceFlow>"
    )


def element(kind, ident, inner="", **attributes):
    attrs = "".join(f' {key.replace("__", ":")}="{value}"' for key, value in attributes.items())
    return f'<bpmn:{kind} id="{ident}"{attrs}>{inner}</bpmn:{kind}>'


def chain(*elements):
    """Elements as (kind, id, attributes) tuples or raw XML, joined in order by flows SF-<source><target>."""
    parts, ids = [], []
    for item in elements:
        if isinstance(item, str):
            parts.append(item)
            ids.append(item.split('id="', 1)[1].split('"', 1)[0])
        else:
            kind, ident, *rest = item
            parts.append(element(kind, ident, **(rest[0] if rest else {})))
            ids.append(ident)
    flows = [flow(f"SF-{a[-4:]}{b[-4:]}", a, b) for a, b in zip(ids, ids[1:], strict=False)]
    return "".join(parts + flows)


def simple(*middle, **options):
    """Start SE-0001 → ``middle`` → end EE-0099, by default one user task UT-0002 the starter performs."""
    middle = middle or (("userTask", "UT-0002", {"govtic__performer": "starter", "name": "Review"}),)
    return definitions(chain(("startEvent", "SE-0001"), *middle, ("endEvent", "EE-0099")), **options)
