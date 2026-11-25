import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

from governance.services import bpmn_ids
from governance.services.bpm import parse_xml

B = "{http://www.omg.org/spec/BPMN/20100524/MODEL}"
DI = "{http://www.omg.org/spec/BPMN/20100524/DI}"
MODDLE = Path(__file__).resolve().parents[2] / "node_modules/bpmn-moddle/dist/index.js"

# What bpmn-js serializes: prefixed namespaces, text references and DI shapes/edges.
XML = """<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" xmlns:di="http://www.omg.org/spec/DD/20100524/DI" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" id="Definitions_1" targetNamespace="http://bpmn.io/schema/bpmn">
  <bpmn:message id="Message_0a" name="Request" />
  <bpmn:collaboration id="Collaboration_1">
    <bpmn:participant id="Participant_1" name="Desk" processRef="Process_1" />
  </bpmn:collaboration>
  <bpmn:process id="Process_1" isExecutable="false">
    <bpmn:laneSet id="LaneSet_1">
      <bpmn:lane id="Lane_1" name="Clerk">
        <bpmn:flowNodeRef>Start_1</bpmn:flowNodeRef>
        <bpmn:flowNodeRef>Task_1</bpmn:flowNodeRef>
        <bpmn:flowNodeRef>Boundary_1</bpmn:flowNodeRef>
        <bpmn:flowNodeRef>Gateway_1</bpmn:flowNodeRef>
        <bpmn:flowNodeRef>End_1</bpmn:flowNodeRef>
      </bpmn:lane>
    </bpmn:laneSet>
    <bpmn:startEvent id="Start_1" name="Task_1">
      <bpmn:outgoing>Flow_1</bpmn:outgoing>
      <bpmn:messageEventDefinition id="MessageEventDefinition_1" messageRef="Message_0a" />
    </bpmn:startEvent>
    <bpmn:userTask id="Task_1" name="Review">
      <bpmn:incoming>Flow_1</bpmn:incoming>
      <bpmn:outgoing>Flow_2</bpmn:outgoing>
    </bpmn:userTask>
    <bpmn:boundaryEvent id="Boundary_1" attachedToRef="Task_1">
      <bpmn:outgoing>Flow_4</bpmn:outgoing>
      <bpmn:timerEventDefinition id="TimerEventDefinition_1" />
    </bpmn:boundaryEvent>
    <bpmn:exclusiveGateway id="Gateway_1" default="Flow_3">
      <bpmn:incoming>Flow_2</bpmn:incoming>
      <bpmn:outgoing>Flow_3</bpmn:outgoing>
      <bpmn:outgoing>Flow_5</bpmn:outgoing>
    </bpmn:exclusiveGateway>
    <bpmn:endEvent id="End_1">
      <bpmn:incoming>Flow_3</bpmn:incoming>
      <bpmn:incoming>Flow_4</bpmn:incoming>
      <bpmn:incoming>Flow_5</bpmn:incoming>
    </bpmn:endEvent>
    <bpmn:sequenceFlow id="Flow_1" sourceRef="Start_1" targetRef="Task_1" />
    <bpmn:sequenceFlow id="Flow_2" sourceRef="Task_1" targetRef="Gateway_1" />
    <bpmn:sequenceFlow id="Flow_3" sourceRef="Gateway_1" targetRef="End_1" />
    <bpmn:sequenceFlow id="Flow_4" sourceRef="Boundary_1" targetRef="End_1" />
    <bpmn:sequenceFlow id="Flow_5" sourceRef="Gateway_1" targetRef="End_1">
      <bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">approved</bpmn:conditionExpression>
    </bpmn:sequenceFlow>
  </bpmn:process>
  <bpmndi:BPMNDiagram id="BPMNDiagram_1">
    <bpmndi:BPMNPlane id="BPMNPlane_1" bpmnElement="Collaboration_1">
      <bpmndi:BPMNShape id="Participant_1_di" bpmnElement="Participant_1" isHorizontal="true">
        <dc:Bounds x="100" y="50" width="700" height="250" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="Lane_1_di" bpmnElement="Lane_1" isHorizontal="true">
        <dc:Bounds x="130" y="50" width="670" height="250" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="Start_1_di" bpmnElement="Start_1">
        <dc:Bounds x="160" y="102" width="36" height="36" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="Task_1_di" bpmnElement="Task_1">
        <dc:Bounds x="250" y="80" width="100" height="80" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="Gateway_1_di" bpmnElement="Gateway_1" isMarkerVisible="true">
        <dc:Bounds x="405" y="95" width="50" height="50" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="End_1_di" bpmnElement="End_1">
        <dc:Bounds x="512" y="102" width="36" height="36" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNShape id="Shape_7" bpmnElement="Boundary_1">
        <dc:Bounds x="282" y="142" width="36" height="36" />
      </bpmndi:BPMNShape>
      <bpmndi:BPMNEdge id="Flow_1_di" bpmnElement="Flow_1">
        <di:waypoint x="196" y="120" /><di:waypoint x="250" y="120" />
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="Flow_2_di" bpmnElement="Flow_2">
        <di:waypoint x="350" y="120" /><di:waypoint x="405" y="120" />
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="Flow_3_di" bpmnElement="Flow_3">
        <di:waypoint x="455" y="120" /><di:waypoint x="512" y="120" />
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="Flow_4_di" bpmnElement="Flow_4">
        <di:waypoint x="300" y="178" /><di:waypoint x="530" y="138" />
      </bpmndi:BPMNEdge>
      <bpmndi:BPMNEdge id="Flow_5_di" bpmnElement="Flow_5">
        <di:waypoint x="430" y="145" /><di:waypoint x="520" y="135" />
      </bpmndi:BPMNEdge>
    </bpmndi:BPMNPlane>
  </bpmndi:BPMNDiagram>
</bpmn:definitions>
"""

CODES = {
    "Message_0a": "MSG-0001",
    "Collaboration_1": "C-0002",
    "Participant_1": "PT-0003",
    "Process_1": "P-0004",
    "LaneSet_1": "LS-0005",
    "Lane_1": "LN-0006",
    "Start_1": "SE-0007",
    "Task_1": "UT-0008",
    "Boundary_1": "BE-0009",
    "Gateway_1": "GX-0010",
    "End_1": "EE-0011",
    **{f"Flow_{n}": f"SF-{n + 11:04d}" for n in range(1, 6)},
}


@pytest.fixture(scope="module")
def coded():
    return bpmn_ids.assign(XML, counter=1, known=set())[0]


def by_id(xml):
    return {e.get("id"): e for e in ET.fromstring(xml).iter() if e.get("id")}


def test_every_element_gets_a_typed_code_and_references_follow():
    xml, counter, id_map = bpmn_ids.assign(XML, counter=1, known=set())
    assert id_map == CODES
    assert counter == 17
    elements = by_id(xml)
    for old, new in CODES.items():
        assert old not in elements and new in elements
    # Elements outside the table keep their ids; a name equal to an old id is not a reference.
    assert {"Definitions_1", "MessageEventDefinition_1", "TimerEventDefinition_1"} <= elements.keys()
    assert {"BPMNDiagram_1", "BPMNPlane_1"} <= elements.keys()
    assert elements["SE-0007"].get("name") == "Task_1"
    assert elements["PT-0003"].get("processRef") == "P-0004"
    assert elements["MessageEventDefinition_1"].get("messageRef") == "MSG-0001"
    assert elements["BE-0009"].get("attachedToRef") == "UT-0008"
    assert elements["GX-0010"].get("default") == "SF-0014"
    assert (elements["SF-0015"].get("sourceRef"), elements["SF-0015"].get("targetRef")) == (
        "BE-0009",
        "EE-0011",
    )
    assert [e.text for e in elements["LN-0006"].iter(f"{B}flowNodeRef")] == [
        "SE-0007",
        "UT-0008",
        "BE-0009",
        "GX-0010",
        "EE-0011",
    ]
    assert [e.text for e in elements["GX-0010"].iter(f"{B}outgoing")] == ["SF-0014", "SF-0016"]
    assert [e.text for e in elements["EE-0011"].iter(f"{B}incoming")] == ["SF-0014", "SF-0015", "SF-0016"]
    assert elements["BPMNPlane_1"].get("bpmnElement") == "C-0002"
    shapes = [*ET.fromstring(xml).iter(f"{DI}BPMNShape"), *ET.fromstring(xml).iter(f"{DI}BPMNEdge")]
    assert len(shapes) == 12
    assert all(shape.get("id") == shape.get("bpmnElement") + "_di" for shape in shapes)


def test_unchanged_xml_is_returned_as_is(coded):
    known = bpmn_ids.ids(coded)
    xml, counter, id_map = bpmn_ids.assign(coded, counter=17, known=known)
    assert xml is coded and counter == 17 and id_map == {}
    # The counter never goes back, even when every code is below it.
    assert bpmn_ids.assign(coded, counter=50, known=known)[1:] == (50, {})


def test_new_codes_at_or_above_the_counter_are_accepted(coded):
    xml, counter, id_map = bpmn_ids.assign(coded, counter=1, known=set())
    assert (xml, counter, id_map) == (coded, 17, {})
    typed = coded.replace("UT-0008", "UT-0042")
    xml, counter, id_map = bpmn_ids.assign(typed, counter=17, known=bpmn_ids.ids(coded))
    assert (xml, counter, id_map) == (typed, 43, {})


def test_random_wrong_prefix_and_unknown_low_codes_are_recoded(coded):
    known = bpmn_ids.ids(coded)
    edited = (
        coded.replace("UT-0008", "GX-0040")  # wrong prefix for a user task
        .replace("GX-0010", "GX-0003")  # below the counter and not in the lineage
        .replace("EE-0011", "Event_0x1")  # bpmn-js random id
    )
    xml, counter, id_map = bpmn_ids.assign(
        edited, counter=17, known=known - {"UT-0008", "GX-0010", "EE-0011"}
    )
    assert id_map == {"GX-0040": "UT-0017", "GX-0003": "GX-0018", "Event_0x1": "EE-0019"}
    assert counter == 20
    elements = by_id(xml)
    assert elements["BE-0009"].get("attachedToRef") == "UT-0017"
    assert elements["SF-0014"].get("targetRef") == "EE-0019"
    assert {"UT-0017_di", "GX-0018_di", "EE-0019_di"} <= elements.keys()


def test_a_number_is_never_taken_twice(coded):
    edited = coded.replace("UT-0008", "UT-0020").replace("GX-0010", "GX-0020")
    xml, counter, id_map = bpmn_ids.assign(edited, counter=17, known=bpmn_ids.ids(coded))
    assert id_map == {"GX-0020": "GX-0021"} and counter == 22


def test_namespace_prefixes_are_preserved(coded):
    assert coded.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    for token in ("<bpmn:definitions", "<bpmn:userTask", "<bpmndi:BPMNShape", "<dc:Bounds", "<di:waypoint"):
        assert token in coded
    assert 'xsi:type="bpmn:tFormalExpression"' in coded and "ns0" not in coded
    default = (
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" id="D">'
        '<process id="Process_1"><task id="Task_1"/></process></definitions>'
    )
    assert bpmn_ids.assign(default, counter=1, known=set())[0] == (
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" id="D">'
        '<process id="P-0001"><task id="T-0002"/></process></definitions>'
    )


def test_fallback_prefixes_and_untouched_types():
    xml = (
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL" id="D"><signal id="UT-0002"/>'
        '<process id="P"><userTask id="u"/><businessRuleTask id="a"/><inclusiveGateway id="g"/>'
        '<implicitThrowEvent id="e"/><group id="x"/><dataObject id="d"/></process></definitions>'
    )
    xml, counter, id_map = bpmn_ids.assign(xml, counter=1, known=set())
    # A signal keeps its id, even one that looks like a code, and that code is not handed out again.
    assert id_map == {
        "P": "P-0001",
        "u": "UT-0003",
        "a": "A-0004",
        "g": "G-0005",
        "e": "EV-0006",
        "x": "X-0007",
        "d": "DO-0008",
    }
    assert 'id="UT-0002"' in xml and counter == 9


def test_parse_xml_accepts_the_output(coded):
    assert {e["id"] for e in parse_xml(coded, complete=True)} >= set(CODES.values())


@pytest.mark.skipif(not (shutil.which("node") and MODDLE.exists()), reason="needs node and npm packages")
def test_bpmn_js_imports_the_output_with_every_reference_resolved(coded):
    script = (
        f"import {{ BpmnModdle }} from {json.dumps(MODDLE.as_uri())};"
        "let xml = ''; for await (const chunk of process.stdin) xml += chunk;"
        "const { rootElement, warnings } = await new BpmnModdle().fromXML(xml);"
        "console.log(JSON.stringify({ warnings: warnings.map(w => w.message), id: rootElement.id }));"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], input=coded, capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == {"warnings": [], "id": "Definitions_1"}


def test_helpers():
    assert bpmn_ids.code_number("UT-0003") == 3
    assert bpmn_ids.code_number("SF-12345") == 12345
    assert bpmn_ids.code_number("Task_1") is None
    assert bpmn_ids.code_number("UT-003") is None
    assert bpmn_ids.display_code(SimpleNamespace(code="GOV-1"), "UT-0003") == "GOV-1.UT-0003"


def test_every_task_a_separation_names_follows_its_new_code():
    xml = (
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" '
        'xmlns:govtic="https://govtic.org/schema/bpmn/1.0" id="Definitions_1">'
        '<bpmn:process id="P-0001"><bpmn:userTask id="UT-0002" /><bpmn:userTask id="Step_2" />'
        '<bpmn:manualTask id="Step_3" govtic:separateFrom="UT-0002, Step_2,Step_9" /></bpmn:process>'
        "</bpmn:definitions>"
    )
    coded, _counter, id_map = bpmn_ids.assign(xml, counter=3, known={"P-0001", "UT-0002"})
    assert id_map == {"Step_2": "UT-0003", "Step_3": "MT-0004"}
    assert 'govtic:separateFrom="UT-0002,UT-0003,Step_9"' in coded
    single = xml.replace("UT-0002, Step_2,Step_9", "Step_2")
    assert (
        'govtic:separateFrom="UT-0003"' in bpmn_ids.assign(single, counter=3, known={"P-0001", "UT-0002"})[0]
    )


def test_huge_client_codes_are_recoded_without_overflowing_counter(coded):
    known = bpmn_ids.ids(coded)
    edited = coded.replace("UT-0008", "UT-9999999999").replace("GX-0010", "GX-2147483647")
    xml, counter, id_map = bpmn_ids.assign(edited, counter=17, known=known - {"UT-0008", "GX-0010"})
    assert id_map == {"UT-9999999999": "UT-0017", "GX-2147483647": "GX-0018"}
    assert counter == 19
    elements = by_id(xml)
    assert elements["BE-0009"].get("attachedToRef") == "UT-0017"
    assert elements["SF-0014"].get("sourceRef") == "GX-0018"


def test_empty_id_attribute_does_not_overwrite_other_empty_attributes():
    xml = (
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" id="Definitions_1">'
        '<bpmn:process id="P-0001" name="">'
        '<bpmn:userTask id="" name="" />'
        '<bpmn:endEvent id="EE-0002" name="" />'
        "</bpmn:process>"
        "</bpmn:definitions>"
    )
    coded, counter, id_map = bpmn_ids.assign(xml, counter=3, known={"P-0001", "EE-0002"})
    assert id_map == {}
    assert counter == 4
    root = ET.fromstring(coded)
    process = root.find(f"{B}process")
    user_task = process.find(f"{B}userTask")
    end_event = process.find(f"{B}endEvent")
    assert user_task.get("id") == "UT-0003"
    assert process.get("name") == ""
    assert user_task.get("name") == ""
    assert end_event.get("name") == ""


def test_eight_digit_composite_flow_codes_are_preserved_within_client_bound():
    xml = (
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" id="Definitions_1">'
        '<bpmn:process id="P-0001">'
        '<bpmn:startEvent id="SE-0601" />'
        '<bpmn:endEvent id="EE-0602" />'
        '<bpmn:sequenceFlow id="SF-06010602" sourceRef="SE-0601" targetRef="EE-0602" />'
        "</bpmn:process>"
        "</bpmn:definitions>"
    )
    coded, counter, id_map = bpmn_ids.assign(xml, counter=1, known=set())
    assert id_map == {}
    assert counter == 6010603
    assert 'id="SF-06010602"' in coded
