"""Readable, stable codes for process model elements: type prefix + one number sequence per process.

The server is the authority: a code is kept while it stays in the model's lineage, a new one is
accepted only above the process counter, and anything else is recoded, so a number is never reused.
"""

import re

from defusedxml.ElementTree import fromstring
from defusedxml.minidom import parseString

BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
BPMNDI = "http://www.omg.org/spec/BPMN/20100524/DI"
GOVTIC = "https://govtic.org/schema/bpmn/1.0"
CODE = re.compile(r"\A([A-Z]{1,3})-(\d{4,})\Z")
# Bound client-supplied sequence numbers so hand-edited/imported IDs cannot overflow PositiveIntegerField
# (32-bit signed max 2,147,483,647) while keeping valid 8-digit composite flow codes (e.g. SF-06010602).
MAX_CLIENT_CODE = 100_000_000
PREFIXES = {
    "process": "P",
    "collaboration": "C",
    "participant": "PT",
    "laneSet": "LS",
    "lane": "LN",
    "task": "T",
    "userTask": "UT",
    "manualTask": "MT",
    "serviceTask": "ST",
    "sendTask": "SD",
    "receiveTask": "RC",
    "callActivity": "CA",
    "subProcess": "SP",
    "exclusiveGateway": "GX",
    "parallelGateway": "GP",
    "eventBasedGateway": "GE",
    "startEvent": "SE",
    "intermediateCatchEvent": "IC",
    "intermediateThrowEvent": "IT",
    "boundaryEvent": "BE",
    "endEvent": "EE",
    "sequenceFlow": "SF",
    "messageFlow": "MF",
    "association": "AS",
    "dataInputAssociation": "DIA",
    "dataOutputAssociation": "DOA",
    "dataObject": "DO",
    "dataObjectReference": "DOR",
    "dataStore": "DS",
    "dataStoreReference": "DSR",
    "textAnnotation": "TA",
    "message": "MSG",
    "error": "ERR",
    "group": "X",
}
# Attributes naming something else than an element of this model.
NOT_REFERENCES = {"name", "calledElement"}


def prefix(local_name):
    if local_name in PREFIXES:
        return PREFIXES[local_name]
    name = local_name[:1].upper() + local_name[1:]
    if name.endswith(("Task", "Activity", "SubProcess", "Transaction")):
        return "A"
    if name.endswith("Event"):
        return "EV"
    if name.endswith("Gateway"):
        return "G"
    return None  # definitions, event definitions, expressions, properties… keep their ids


def code_number(element_id):
    match = CODE.match(element_id or "")
    return int(match[2]) if match else None


def display_code(process, element_id):
    return f"{process.code}.{element_id}"


def ids(xml):
    return {e.get("id") for e in fromstring(xml, forbid_dtd=True).iter() if e.get("id")}


def assign(xml, *, counter, known):
    """Code ``xml``'s elements: returns (xml, next counter, {old semantic id: new id})."""
    document = parseString(xml, forbid_dtd=True)
    elements = [document.documentElement, *document.documentElement.getElementsByTagName("*")]
    taken = {e.getAttribute("id") for e in elements if e.hasAttribute("id") and e.getAttribute("id")}
    used, pending = set(), []
    for element in elements:
        kind = element.namespaceURI == BPMN and element.hasAttribute("id") and prefix(element.localName)
        if not kind:
            continue
        ident = element.getAttribute("id")
        number = code_number(ident)
        accepted_new = number is not None and counter <= number <= MAX_CLIENT_CODE
        fresh = number is not None and number not in used and (ident in known or accepted_new)
        if fresh and ident.startswith(f"{kind}-"):
            used.add(number)
        else:
            pending.append((element, kind))
    counter = max([counter, *(number + 1 for number in used if number <= MAX_CLIENT_CODE)])
    renames, mutated = {}, False
    for element, kind in pending:
        while f"{kind}-{counter:04d}" in taken:
            counter += 1
        new_id = f"{kind}-{counter:04d}"
        taken.add(new_id)
        counter += 1
        old_id = element.getAttribute("id")
        if old_id:
            renames[old_id] = new_id
        else:
            element.setAttribute("id", new_id)
            mutated = True
    id_map = dict(renames)
    for element in elements:
        if element.namespaceURI == BPMNDI and element.localName in {"BPMNShape", "BPMNEdge"}:
            target = element.getAttribute("bpmnElement")
            ident = f"{renames.get(target, target)}_di"
            old_di = element.getAttribute("id")
            if target and ident != old_di and ident not in taken:
                if old_di:
                    renames[old_di] = ident
                else:
                    element.setAttribute("id", ident)
                    mutated = True
                taken.add(ident)
    if not renames and not mutated:
        return xml, counter, id_map
    for element in elements:
        for attribute in element.attributes.values():
            if attribute.name not in NOT_REFERENCES and attribute.value in renames:
                attribute.value = renames[attribute.value]
            elif attribute.localName == "separateFrom" and attribute.namespaceURI == GOVTIC:
                # A list of codes, each followed.
                codes = [code.strip() for code in attribute.value.split(",")]
                if any(code in renames for code in codes):
                    attribute.value = ",".join(renames.get(code, code) for code in codes)
        name = element.localName
        if name in {"incoming", "outgoing"} or name.endswith(("Ref", "Refs")):
            text = element.firstChild
            if (
                len(element.childNodes) == 1
                and text.nodeType == text.TEXT_NODE
                and text.data.strip() in renames
            ):
                text.data = renames[text.data.strip()]
    # Re-serialized from the parsed document, so every namespace prefix stays as written.
    head = xml[: xml.index("?>") + 2] + "\n" if xml.startswith("<?xml") else ""
    return head + document.documentElement.toxml(), counter, id_map
