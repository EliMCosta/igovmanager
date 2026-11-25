import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.sax.saxutils import quoteattr

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.services.bpms_compile import compile_model, compiled, is_executable, problems, start_due
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import chain, definitions, element, flow, simple

actors = _fixture_actors
process = _fixture_process

ROOT = Path(__file__).resolve().parents[2]
MODDLE = ROOT / "node_modules/bpmn-moddle/dist/index.js"
MESSAGE = '<bpmn:message id="MSG-0050" name="Request received" />'
ERROR = '<bpmn:error id="ERR-0051" name="Refused" errorCode="REFUSED" />'
TIMER = '<bpmn:timerEventDefinition id="TED_1"><bpmn:timeDuration>{}</bpmn:timeDuration></bpmn:timerEventDefinition>'
TASK_WORK = ("management.tasks.read", "management.tasks.execute")  # what a role that performs tasks holds


def errors(xml, unit=None, owner=None, **options):
    with pytest.raises(ValidationError) as caught:
        compile_model(xml, unit=unit, owner=owner, **options)
    return caught.value.messages


def test_is_executable():
    assert is_executable(simple())
    assert not is_executable(simple(executable=False))


def test_minimal_model_compiles_without_the_database():
    graph = compile_model(simple(), unit=None)
    assert graph["process"] == "P-0001"
    assert graph["starts"] == ["SE-0001"]
    assert graph["nodes"]["UT-0002"]["task"]["performer"] == "starter"
    assert graph["flows"]["SF-00010002"] == {"src": "SE-0001", "dst": "UT-0002", "cond": None}


def test_one_executable_process_per_file():
    two = simple().replace(
        "</bpmn:definitions>", '<bpmn:process id="P-0002" isExecutable="true" /></bpmn:definitions>'
    )
    assert errors(two) == ["P-0002: A model may hold only one executable process."]
    assert errors(simple(executable=False)) == ["The model has no executable process."]


def test_pools_reference_the_executable_process_once():
    documentary = (
        '<bpmn:collaboration id="C-0010"><bpmn:participant id="PT-0011" processRef="P-0001" />'
        '<bpmn:participant id="PT-0012" name="Citizen" />'
        '<bpmn:messageFlow id="MF-0013" sourceRef="PT-0012" targetRef="UT-0002" /></bpmn:collaboration>'
    )
    compile_model(simple(root=documentary), unit=None)
    orphan = '<bpmn:collaboration id="C-0010"><bpmn:participant id="PT-0012" name="Citizen" /></bpmn:collaboration>'
    assert errors(simple(root=orphan)) == ["C-0010: Draw the executable process in an expanded pool."]


@pytest.mark.parametrize(
    ("snippet", "code"),
    [
        (element("inclusiveGateway", "GI-0020"), "GI-0020"),
        (element("complexGateway", "G-0020"), "G-0020"),
        (element("scriptTask", "A-0020"), "A-0020"),
        (element("businessRuleTask", "A-0020"), "A-0020"),
        (element("subProcess", "SP-0020", triggeredByEvent="true"), "SP-0020"),
        (element("transaction", "A-0020"), "A-0020"),
        (element("group", "X-0020"), "X-0020"),
        (element("endEvent", "EE-0020", '<bpmn:terminateEventDefinition id="TD_1" />'), "EE-0020"),
        (element("endEvent", "EE-0020", '<bpmn:signalEventDefinition id="SD_1" />'), "EE-0020"),
        (element("endEvent", "EE-0020", '<bpmn:escalationEventDefinition id="ED_1" />'), "EE-0020"),
        (element("endEvent", "EE-0020", '<bpmn:compensateEventDefinition id="CD_1" />'), "EE-0020"),
        (
            element("intermediateThrowEvent", "IT-0020", '<bpmn:linkEventDefinition id="LD_1" name="x" />'),
            "IT-0020",
        ),
        (
            element(
                "userTask",
                "UT-0020",
                "<bpmn:multiInstanceLoopCharacteristics />",
                govtic__performer="starter",
            ),
            "UT-0020",
        ),
        (element("userTask", "UT-0020", govtic__performer="starter", camunda__assignee="x"), "UT-0020"),
        (
            element(
                "serviceTask",
                "ST-0020",
                "<bpmn:extensionElements><camunda:properties /></bpmn:extensionElements>",
                govtic__action="set",
            ),
            "ST-0020",
        ),
    ],
)
def test_unsupported_elements_name_their_code(snippet, code):
    xml = simple(snippet, ("userTask", "UT-0002", {"govtic__performer": "starter"}))
    xml = xml.replace(
        "<bpmn:definitions ", '<bpmn:definitions xmlns:camunda="http://camunda.org/schema/1.0/bpmn" '
    )
    assert any(message.startswith(f"{code}: ") for message in errors(xml))


@pytest.mark.parametrize(
    ("middle", "root", "expected"),
    [
        # A message end, a none throw, and a conditional catch without its record event are not executable.
        ((element("endEvent", "EE-0020", '<bpmn:messageEventDefinition id="MD_1" />'),), "", "EE-0020"),
        ((("intermediateThrowEvent", "IT-0020"),), "", "IT-0020"),
        (
            (element("intermediateCatchEvent", "IC-0020", '<bpmn:conditionalEventDefinition id="CD_1" />'),),
            "",
            "IC-0020",
        ),
        # A message catch needs a named message; a timer needs a valid value.
        (
            (element("intermediateCatchEvent", "IC-0020", '<bpmn:messageEventDefinition id="MD_1" />'),),
            "",
            "IC-0020",
        ),
        (
            (
                element(
                    "intermediateCatchEvent",
                    "IC-0020",
                    '<bpmn:messageEventDefinition id="MD_1" messageRef="MSG-0050" />',
                ),
            ),
            '<bpmn:message id="MSG-0050" name=" " />',
            "IC-0020",
        ),
        ((element("intermediateCatchEvent", "IC-0020", TIMER.format("P1Q")),), "", "IC-0020"),
        (
            (element("intermediateCatchEvent", "IC-0020", '<bpmn:timerEventDefinition id="TED_1" />'),),
            "",
            "IC-0020",
        ),
        ((element("receiveTask", "RC-0020"),), "", "RC-0020"),
        # An error end needs an error with a code.
        ((element("endEvent", "EE-0020", '<bpmn:errorEventDefinition id="ER_1" />'),), "", "EE-0020"),
        # Tasks need a performer, a service task one of the actions.
        ((("userTask", "UT-0020"),), "", "UT-0020"),
        ((("manualTask", "MT-0020", {"govtic__performer": "anyone"}),), "", "MT-0020"),
        ((("userTask", "UT-0020", {"govtic__performer": "=2 ** 3"}),), "", "UT-0020"),
        ((("userTask", "UT-0020", {"govtic__performer": "starter", "govtic__dueIn": "P1Q"}),), "", "UT-0020"),
        ((("serviceTask", "ST-0020"),), "", "ST-0020"),
        ((("serviceTask", "ST-0020", {"govtic__action": "shell"}),), "", "ST-0020"),
        ((("callActivity", "CA-0020"),), "", "CA-0020"),
        ((("sendTask", "SD-0020", {"govtic__correlation": "a ** b"}),), "", "SD-0020"),
    ],
)
def test_event_and_activity_rules(middle, root, expected):
    assert any(message.startswith(f"{expected}: ") for message in errors(simple(*middle, root=root)))


def test_start_events_and_triggers():
    def start(inner="", **attributes):
        return definitions(
            chain(element("startEvent", "SE-0001", inner, **attributes), ("endEvent", "EE-0099")),
            root=MESSAGE,
        )

    def on(object_type, trigger, inner='<bpmn:conditionalEventDefinition id="CD_1" />', **attributes):
        return start(inner, govtic__objectType=object_type, govtic__trigger=trigger, **attributes)

    message = '<bpmn:messageEventDefinition id="MD_1" messageRef="MSG-0050" />'
    conditional = (
        '<bpmn:conditionalEventDefinition id="CD_1"><bpmn:condition xsi:type="bpmn:tFormalExpression">'
        "record.status == 'NORMAL'</bpmn:condition></bpmn:conditionalEventDefinition>"
    )
    for valid in (
        start(),
        start(message),
        start(TIMER.replace("timeDuration", "timeCycle").format("R2/PT1H")),
        on("work.task", "created"),  # a condition is optional
        on("work.task", "received"),
        on("governance.contract", "state:renewal_decision:RENEW", conditional),
        on("governance.contract", "date:current_end_date:-90"),
        on("integrations.operationalrecord", "state:kind:INCIDENT"),
    ):
        compile_model(valid, unit=None)
    record_type = "SE-0001: Only record events take a record type."
    choose = "SE-0001: Choose the record type, the event and its value."
    for invalid, expected in (
        (start(govtic__trigger="created"), record_type),
        (start(message, govtic__trigger="created"), record_type),  # a message start is only that
        (start(message, govtic__objectType="work.task"), record_type),
        (start(govtic__filter="5c3a8bd5-9d0f-4a3c-8f4e-2f1d6c1b7a90"), record_type),
        (start('<bpmn:conditionalEventDefinition id="CD_1" />'), choose),
        (start(conditional, govtic__trigger="created"), choose),  # no type
        (on("core.user", "created"), choose),  # not a type of the catalog
        (on("work.task", "updated"), choose),  # not an event
        (on("work.task", "state:status:OPEN"), choose),  # not a value of the field
        (on("work.task", "state:title:Request"), choose),  # not a state field
        (on("governance.contract", "received"), choose),  # nobody receives a contract
        (on("governance.contract", "date:current_end_date:-5"), choose),  # not an offset
        (
            on("governance.contract", "created", govtic__filter="5c3a8bd5-9d0f-4a3c-8f4e-2f1d6c1b7a90"),
            "SE-0001: Only task events take a task template.",
        ),
    ):
        assert errors(invalid) == [expected]
    for invalid in (
        on("work.task", "created", conditional.replace("record.status == 'NORMAL'", "record.__class__")),
        start('<bpmn:signalEventDefinition id="SG_1" />'),
        start(message + TIMER.format("PT1H")),
    ):
        assert errors(invalid)[0].startswith("SE-0001: ")


CONDITIONAL = '<bpmn:conditionalEventDefinition id="CD_1" />'


def test_catch_and_boundary_events_wait_for_record_events():
    """A wait names a record type and an event that is no creation nor date; its correlation gives the id of
    the record, else it is the instance's own; its condition is optional and it takes no task template."""

    def catch(inner=CONDITIONAL, **attributes):
        return simple(element("intermediateCatchEvent", "IC-0002", inner, **attributes))

    def boundary(**attributes):
        body = chain(
            ("startEvent", "SE-0001"),
            ("userTask", "UT-0002", {"govtic__performer": "starter"}),
            ("endEvent", "EE-0099"),
        )
        body += element("boundaryEvent", "BE-0003", CONDITIONAL, attachedToRef="UT-0002", **attributes)
        return definitions(body + element("endEvent", "EE-0098") + flow("SF-0004", "BE-0003", "EE-0098"))

    done = {"govtic__objectType": "work.task", "govtic__trigger": "state:status:DONE"}
    condition = (
        '<bpmn:conditionalEventDefinition id="CD_1"><bpmn:condition xsi:type="bpmn:tFormalExpression">'
        "record.priority == 'HIGH'</bpmn:condition></bpmn:conditionalEventDefinition>"
    )
    event = compile_model(catch(condition, govtic__correlation="created_task", **done), unit=None)["nodes"]
    assert event["IC-0002"]["event"] == {
        "type": "conditional",
        "message": None,
        "correlation": "created_task",
        "timer": None,
        "condition": "record.priority == 'HIGH'",
        "error_code": None,
        "trigger": "state:status:DONE",
        "object_type": "work.task",
        "filter": None,
    }
    assert compile_model(catch(**done), unit=None)["nodes"]["IC-0002"]["event"]["correlation"] is None
    received = {"govtic__objectType": "work.task", "govtic__trigger": "received"}
    for cancel in ("true", "false"):
        graph = compile_model(boundary(cancelActivity=cancel, **received), unit=None)
        assert graph["nodes"]["BE-0003"]["event"]["trigger"] == "received"
        assert graph["nodes"]["BE-0003"]["cancel"] is (cancel == "true")
    contract = {
        "govtic__objectType": "governance.contract",
        "govtic__trigger": "state:renewal_decision:RENEW",
    }
    compile_model(catch(**contract), unit=None)
    choose = "Choose the record type and the event to wait for."
    for refused in (
        {},
        {"govtic__trigger": "state:status:DONE"},  # no type
        {"govtic__objectType": "work.task", "govtic__trigger": "created"},  # a wait takes no creation
        {"govtic__objectType": "work.task", "govtic__trigger": "date:due_date:-1"},  # nor a date
        {"govtic__objectType": "governance.contract", "govtic__trigger": "received"},
        {"govtic__objectType": "work.task", "govtic__trigger": "state:status:OPEN"},
    ):
        assert errors(catch(**refused)) == [f"IC-0002: {choose}"]
        assert errors(boundary(**refused)) == [f"BE-0003: {choose}"]
    template = {"govtic__filter": "5c3a8bd5-9d0f-4a3c-8f4e-2f1d6c1b7a90"}
    assert errors(catch(**done, **template)) == ["IC-0002: Only start events take a task template."]
    assert errors(boundary(**done, **template)) == ["BE-0003: Only start events take a task template."]
    assert errors(catch(govtic__correlation="a ** b", **done))[0].startswith("IC-0002: ")
    throw = simple(element("intermediateThrowEvent", "IT-0002", CONDITIONAL, **done))
    assert errors(throw)[0].startswith("IT-0002: ")


def test_an_event_based_gateway_waits_for_a_record_event_or_a_timer():
    record = element(
        "intermediateCatchEvent",
        "IC-0003",
        CONDITIONAL,
        govtic__objectType="work.task",
        govtic__trigger="state:status:DONE",
    )
    body = (
        element("startEvent", "SE-0001")
        + element("eventBasedGateway", "GE-0002")
        + record
        + element("intermediateCatchEvent", "IC-0004", TIMER.format("PT1H"))
        + element("endEvent", "EE-0005")
        + flow("SF-0006", "SE-0001", "GE-0002")
        + flow("SF-0007", "GE-0002", "IC-0003")
        + flow("SF-0008", "GE-0002", "IC-0004")
        + flow("SF-0009", "IC-0003", "EE-0005")
        + flow("SF-0010", "IC-0004", "EE-0005")
    )
    graph = compile_model(definitions(body), unit=None)
    assert graph["nodes"]["IC-0003"]["event"]["type"] == "conditional"


@pytest.mark.django_db
def test_a_task_event_is_limited_only_to_an_active_template():
    from work.models import TaskTemplate

    active = TaskTemplate.objects.create(name="Intake")
    retired = TaskTemplate.objects.create(name="Retired", active=False)

    def start(template):
        return definitions(
            chain(
                element(
                    "startEvent",
                    "SE-0001",
                    '<bpmn:conditionalEventDefinition id="CD_1" />',
                    govtic__objectType="work.task",
                    govtic__trigger="created",
                    govtic__filter=template,
                ),
                ("endEvent", "EE-0099"),
            )
        )

    assert compile_model(start(active.pk), unit=None)["nodes"]["SE-0001"]["event"]["filter"] == str(active.pk)
    for refused in (retired.pk, "not-an-id"):
        assert errors(start(refused)) == ["SE-0001: No active task template has this id."]


def test_subprocess_starts_with_exactly_one_none_start():
    inner = chain(("startEvent", "SE-0031"), ("endEvent", "EE-0032"))
    compile_model(simple(element("subProcess", "SP-0030", inner)), unit=None)
    two = inner + element("startEvent", "SE-0033") + flow("SF-0034", "SE-0033", "EE-0032")
    assert errors(simple(element("subProcess", "SP-0030", two))) == [
        "SP-0030: A subprocess starts with exactly one start event without a trigger."
    ]
    timed = chain(element("startEvent", "SE-0031", TIMER.format("PT1H")), ("endEvent", "EE-0032"))
    assert errors(simple(element("subProcess", "SP-0030", timed)))[0].startswith("SE-0031: ")


def test_every_node_is_reachable_from_a_start():
    island = element("userTask", "UT-0040", govtic__performer="starter")
    assert errors(simple().replace("</bpmn:process>", island + "</bpmn:process>")) == [
        "UT-0040: Connect this element to a start event."
    ]


def test_gateway_rules():
    def split(kind, outgoing, root="", **attributes):
        body = (
            element("startEvent", "SE-0001")
            + element(kind, "G-0002", **attributes)
            + element("endEvent", "EE-0003")
            + element("endEvent", "EE-0004")
            + flow("SF-0005", "SE-0001", "G-0002")
            + outgoing
        )
        return definitions(body, root=root)

    two = flow("SF-0006", "G-0002", "EE-0003", "amount > 10") + flow("SF-0007", "G-0002", "EE-0004")
    compile_model(split("exclusiveGateway", two, default="SF-0007"), unit=None)
    assert errors(split("exclusiveGateway", two)) == [
        "SF-0007: Give this flow a condition or make it the default."
    ]
    conditioned = flow("SF-0006", "G-0002", "EE-0003", "amount > 10") + flow(
        "SF-0007", "G-0002", "EE-0004", "true"
    )
    assert errors(split("exclusiveGateway", conditioned, default="SF-0007")) == [
        "SF-0007: The default flow takes no condition."
    ]
    bad = flow("SF-0006", "G-0002", "EE-0003", "amount >") + flow("SF-0007", "G-0002", "EE-0004")
    assert errors(split("exclusiveGateway", bad, default="SF-0007"))[0].startswith("SF-0006: ")
    assert errors(split("parallelGateway", two)) == [
        "SF-0006: Flows leaving a parallel gateway take no condition."
    ]
    catch = element("intermediateCatchEvent", "IC-0008", TIMER.format("PT1H")) + flow(
        "SF-0009", "IC-0008", "EE-0003"
    )
    receive = element("receiveTask", "RC-0010", "", messageRef="MSG-0050") + flow(
        "SF-0011", "RC-0010", "EE-0004"
    )
    events = flow("SF-0006", "G-0002", "IC-0008") + flow("SF-0007", "G-0002", "RC-0010") + catch + receive
    compile_model(split("eventBasedGateway", events, root=MESSAGE), unit=None)
    direct = events.replace('targetRef="RC-0010"', 'targetRef="EE-0004"')
    assert (
        "SF-0007: An event-based gateway leads only to message, timer or record events and receive tasks."
        in errors(split("eventBasedGateway", direct, root=MESSAGE))
    )


def test_boundary_events():
    def host(boundary, root=""):
        body = (
            chain(
                ("startEvent", "SE-0001"),
                ("userTask", "UT-0002", {"govtic__performer": "starter"}),
                ("endEvent", "EE-0099"),
            )
            + boundary
        )
        return definitions(body + element("endEvent", "EE-0098"), root=root)

    def boundary(inner, attached="UT-0002", **attributes):
        return element("boundaryEvent", "BE-0003", inner, attachedToRef=attached, **attributes) + flow(
            "SF-0004", "BE-0003", "EE-0098"
        )

    compile_model(host(boundary(TIMER.format("PT1H"), cancelActivity="false")), unit=None)
    compile_model(host(boundary('<bpmn:errorEventDefinition id="E_1" />')), unit=None)
    message = '<bpmn:messageEventDefinition id="MD_1" messageRef="MSG-0050" />'
    graph = compile_model(host(boundary(message, cancelActivity="false"), root=MESSAGE), unit=None)
    assert graph["nodes"]["BE-0003"]["cancel"] is False
    assert graph["boundaries"] == {"UT-0002": ["BE-0003"]}
    for invalid in (
        boundary('<bpmn:errorEventDefinition id="E_1" />', cancelActivity="false"),
        boundary('<bpmn:signalEventDefinition id="S_1" />'),
        boundary(TIMER.format("PT1H"), attached="EE-0099"),
    ):
        assert errors(host(invalid))[0].startswith("BE-0003: ")


def test_lane_performer_is_inherited():
    lanes = (
        '<bpmn:laneSet id="LS-0005"><bpmn:lane id="LN-0006" name="Clerks" govtic:performer="owner">'
        '<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef><bpmn:childLaneSet id="LS-0007">'
        '<bpmn:lane id="LN-0008" name="Desk"><bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane>'
        "</bpmn:childLaneSet></bpmn:lane></bpmn:laneSet>"
    )
    xml = definitions(
        lanes
        + chain(
            ("startEvent", "SE-0001"),
            ("userTask", "UT-0002", {"govtic__performer": "owner"}),
            ("endEvent", "EE-0099"),
        )
    )
    graph = compile_model(xml, unit=None)
    assert graph["nodes"]["UT-0002"]["lane"] == "LN-0008"
    assert graph["nodes"]["UT-0002"]["task"]["performer"] == "owner"
    assert graph["lanes"]["LN-0008"] == {"name": "Desk", "performer": "owner", "unit": None}


def test_a_lane_without_a_performer_takes_its_parents_never_a_siblings():
    lanes = (
        '<bpmn:laneSet id="LS-0005"><bpmn:lane id="LN-0006" govtic:performer="owner">'
        '<bpmn:childLaneSet id="LS-0007">'
        '<bpmn:lane id="LN-0008" govtic:performer="starter"><bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane>'
        '<bpmn:lane id="LN-0009"><bpmn:flowNodeRef>UT-0003</bpmn:flowNodeRef></bpmn:lane>'
        "</bpmn:childLaneSet></bpmn:lane>"
        '<bpmn:lane id="LN-0010"><bpmn:flowNodeRef>UT-0004</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>'
    )
    tasks = [("userTask", f"UT-000{n}", {"name": f"Step {n}"}) for n in (2, 3, 4)]
    xml = definitions(lanes + chain(("startEvent", "SE-0001"), *tasks, ("endEvent", "EE-0099")))
    graph, found = compiled(xml, unit=None)
    # The second child lane takes its parent's performer; the top-level lane after the first takes none.
    assert [graph["nodes"][f"UT-000{n}"]["task"]["performer"] for n in (2, 3, 4)] == [
        "starter",
        "owner",
        None,
    ]
    assert [problem["text"] for problem in found] == ["Step 4 (UT-0004): Choose who performs this task."]


def in_lane(*middle, performer="owner"):
    """``simple`` with ``middle`` in the lane LN-0090, which ``performer`` performs (nobody when empty)."""
    ids = [
        item[1] if isinstance(item, tuple) else item.split('id="', 1)[1].split('"', 1)[0] for item in middle
    ]
    refs = "".join(f"<bpmn:flowNodeRef>{ident}</bpmn:flowNodeRef>" for ident in ids)
    performed = f' govtic:performer="{performer}"' if performer else ""
    lane = f'<bpmn:laneSet id="LS-0091"><bpmn:lane id="LN-0090" name="Front"{performed}>{refs}</bpmn:lane></bpmn:laneSet>'
    return definitions(lane + chain(("startEvent", "SE-0001"), *middle, ("endEvent", "EE-0099")))


@pytest.mark.django_db
def test_a_task_template_call_is_refused_without_a_performer_from_its_lane():
    from work.models import TaskTemplate

    template = TaskTemplate.objects.create(name="Checklist")
    call = ("callActivity", "CA-0002", {"name": "Check", "calledElement": f"task-template:{template.pk}"})
    refusal = ["Check (CA-0002): Choose who performs this task."]
    assert errors(simple(call)) == refusal  # in no lane
    assert errors(in_lane(call, performer="")) == refusal
    assert compile_model(in_lane(call), unit=None)["nodes"]["CA-0002"]["call"] == {
        "task_template": str(template.pk)
    }


@pytest.mark.django_db
def test_only_a_start_by_a_person_takes_a_task_template_as_its_form():
    from work.models import TaskTemplate

    template = TaskTemplate.objects.create(name="Request")
    retired = TaskTemplate.objects.create(name="Retired", active=False)

    def start(inner="", form=template.pk, **attributes):
        node = element("startEvent", "SE-0001", inner, govtic__template=form, **attributes)
        return definitions(chain(node, ("endEvent", "EE-0099")), root=MESSAGE)

    nodes = compile_model(start(), unit=None)["nodes"]
    assert (nodes["SE-0001"]["form"], nodes["EE-0099"]["form"]) == (str(template.pk), None)
    assert compile_model(simple(), unit=None)["nodes"]["SE-0001"]["form"] is None
    only = "Only a start by a person or the API takes a form."
    message = '<bpmn:messageEventDefinition id="MD_1" messageRef="MSG-0050" />'
    cycle = TIMER.replace("timeDuration", "timeCycle").format("R2/PT1H")
    record = {"govtic__objectType": "work.task", "govtic__trigger": "created"}
    for refused in (start(message), start(cycle), start(CONDITIONAL, **record)):
        assert errors(refused) == [f"SE-0001: {only}"]
    inner = chain(element("startEvent", "SE-0031", govtic__template=template.pk), ("endEvent", "EE-0032"))
    assert errors(simple(element("subProcess", "SP-0030", inner))) == [f"SE-0031: {only}"]
    for missing in (retired.pk, "not-an-id"):
        assert errors(start(form=missing)) == ["SE-0001: No active task template has this id."]


@pytest.mark.skipif(not (shutil.which("node") and MODDLE.exists()), reason="needs node and npm packages")
def test_bpmn_js_reads_the_govtic_extension():
    responsibility = '<govtic:responsibility key="executor" name="Executor" default="role:R-1" />'
    xml = definitions(
        f"<bpmn:extensionElements>{responsibility}</bpmn:extensionElements>"
        + chain(
            # A start takes a record type and a form (the compiler refuses them together, not the library).
            (
                "startEvent",
                "SE-0001",
                {"govtic__trigger": "created", "govtic__objectType": "work.task", "govtic__template": "T-1"},
            ),
            element(
                "userTask",
                "UT-0002",
                '<bpmn:extensionElements><govtic:preset name="priority" value="HIGH" /></bpmn:extensionElements>',
                govtic__performer="starter",
                govtic__dueIn="P3D",
                govtic__separateFrom="UT-0007",
                govtic__decision="verdict",
                govtic__evidenceRequired="true",
            ),
            element(
                "callActivity",
                "CA-0003",
                params(amount="{total}"),
                calledElement="CAL",
                govtic__result="answer",
            ),
            ("sendTask", "SD-0004", {"govtic__targetProcess": "CAL", "govtic__message": "paid"}),
            element(
                "intermediateCatchEvent",
                "IC-0005",
                CONDITIONAL,
                govtic__trigger="state:status:DONE",
                govtic__objectType="work.task",
                govtic__correlation="created_task",
            ),
            ("endEvent", "EE-0099"),
        )
    )
    script = (
        f"import {{ BpmnModdle }} from {json.dumps(MODDLE.as_uri())};"
        "import { readFileSync } from 'node:fs';"
        f"const govtic = JSON.parse(readFileSync({json.dumps(str(ROOT / 'frontend/igovmanager-moddle.json'))}));"
        "let xml = ''; for await (const chunk of process.stdin) xml += chunk;"
        "const { rootElement, warnings } = await new BpmnModdle({ govtic }).fromXML(xml);"
        "const model = rootElement.rootElements[0];"
        "const [start, task, call, send, wait] = model.flowElements;"
        "const pairs = e => e.extensionElements.values.map(v => [v.$type, v.name, v.value]);"
        "const { xml: written } = await new BpmnModdle({ govtic }).toXML(rootElement);"
        "console.log(JSON.stringify({ warnings: warnings.map(w => w.message), performer: task.performer,"
        " due: task.dueIn, preset: pairs(task), result: call.result, params: pairs(call),"
        " message: send.get('govtic:message'), wait: [wait.trigger, wait.objectType, wait.correlation],"
        " form: start.get('govtic:template'), rules: [task.separateFrom, task.decision, task.evidenceRequired],"
        " responsibilities: model.extensionElements.values.map(v => [v.$type, v.key, v.name, v.default]),"
        " written: ['govtic:responsibility key=\"executor\"', 'govtic:evidenceRequired=\"true\"']"
        ".every(text => written.includes(text)) }));"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], input=xml, capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == {
        "warnings": [],
        "performer": "starter",
        "due": "P3D",
        "preset": [["govtic:Preset", "priority", "HIGH"]],
        "result": "answer",
        "params": [["govtic:Param", "amount", "{total}"]],
        "message": "paid",
        "wait": ["state:status:DONE", "work.task", "created_task"],
        "form": "T-1",
        "rules": ["UT-0007", "verdict", True],
        "responsibilities": [["govtic:Responsibility", "executor", "Executor", "role:R-1"]],
        "written": True,
    }


@pytest.mark.django_db
def test_a_send_names_its_message_in_govtic_message(actors, process):
    another(process, "CAL")

    def sent(kind="sendTask", inner="", **attributes):
        """The message name the engine delivers: the one the compiled send carries."""
        node = element(kind, "SD-0002", inner, govtic__targetProcess="CAL", **attributes)
        xml = definitions(
            chain(("startEvent", "SE-0001"), node, ("endEvent", "EE-0099")),
            root='<bpmn:message id="MSG-0001" name="paid" />',
        )
        return compile_model(xml, unit=process.unit)["nodes"]["SD-0002"]["event"]["message"]

    throw = '<bpmn:messageEventDefinition id="MED_1" />'
    assert sent(govtic__message="approved") == "approved"
    assert sent("intermediateThrowEvent", throw, govtic__message="approved") == "approved"
    # It wins over a BPMN message, which still names the message without it.
    assert sent(govtic__message="approved", messageRef="MSG-0001") == "approved"
    assert sent(messageRef="MSG-0001") == "paid"


@pytest.mark.django_db
def test_references_are_resolved_against_the_database(user_factory, unit, other_unit):
    from core.models import AccessRole, Capability, OrganizationUnit, Role
    from governance import models as m
    from work.models import TaskTemplate

    active, inactive = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), user_factory(role=None)
    type(inactive).objects.filter(pk=inactive.pk).update(is_active=False)
    role = AccessRole.objects.create(code="DESK", name="Desk")
    role.capabilities.add(*Capability.objects.filter(code__in=TASK_WORK))
    template = TaskTemplate.objects.create(name="Intake")
    closed = OrganizationUnit.objects.create(code="OLD", name="Closed", active=False)

    def task(**attributes):
        return simple(("userTask", "UT-0002", {"govtic__performer": "starter", **attributes}))

    for valid in (
        task(govtic__performer=f"user:{active.pk}"),
        task(govtic__performer=f"role:{role.id}"),
        task(govtic__performer="capability:portfolio.processes.execute"),
        task(govtic__unit=str(unit.pk), govtic__template=str(template.pk)),
    ):
        compile_model(valid, unit=unit)
    for invalid in (
        task(govtic__performer=f"user:{inactive.pk}"),
        task(govtic__performer="user:abc"),
        task(govtic__performer="role:not-a-uuid"),
        task(govtic__performer="capability:nothing.manage"),
        task(govtic__unit=str(closed.pk)),
        task(govtic__template="00000000-0000-0000-0000-000000000000"),
    ):
        assert errors(invalid, unit)[0].startswith("UT-0002: ")
    AccessRole.objects.filter(pk=role.pk).update(active=False)
    assert errors(task(govtic__performer=f"role:{role.id}"), unit)[0].startswith("UT-0002: ")

    category = m.ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="BPM", defaults={"label": "M"}
    )[0]

    def process(code, owner_unit):
        return m.ITProcess.objects.create(
            code=code,
            name=code,
            description="Requests",
            purpose="Respond",
            inputs="Request",
            outputs="Decision",
            unit=owner_unit,
            owner=active,
            category=category,
            next_review=timezone.localdate() + timedelta(days=90),
        )

    other_unit.parent = unit  # below the process unit: in its line
    other_unit.save()
    sibling = OrganizationUnit.objects.create(code="SIB", name="Sibling", parent=unit)
    here, there = process("SHARED", unit), process("SHARED", other_unit)
    elsewhere = process("REMOTE", other_unit)

    def call(called):
        return in_lane(("callActivity", "CA-0002", {"calledElement": called}))

    assert compile_model(call("SHARED"), unit=unit)["nodes"]["CA-0002"]["call"] == {
        "process": str(here.pk),
        "params": {},
        "result": None,
    }
    assert compile_model(call("REMOTE"), unit=unit)["nodes"]["CA-0002"]["call"] == {
        "process": str(elsewhere.pk),
        "params": {},
        "result": None,
    }
    assert compile_model(call(f"task-template:{template.pk}"), unit=unit)["nodes"]["CA-0002"]["call"] == {
        "task_template": str(template.pk)
    }
    third = OrganizationUnit.objects.create(code="THIRD", name="Third", parent=other_unit)
    assert errors(call("SHARED"), third) == [
        "CA-0002: The process SHARED exists in several units; use one in this unit."
    ]
    assert errors(call("MISSING"), unit) == ["CA-0002: No process has the code MISSING."]
    # A sibling unit's process is out of reach; the one above is resolved.
    outside = "The process REMOTE belongs to a unit outside the process unit, the units above it and the units below it."
    assert errors(call("REMOTE"), sibling) == [f"CA-0002: {outside}"]
    assert compile_model(call("SHARED"), unit=sibling)["nodes"]["CA-0002"]["call"]["process"] == str(here.pk)
    in_line = "Choose the process unit, a unit above it or a unit below it."
    assert errors(task(govtic__unit=str(other_unit.pk)), sibling) == [f"UT-0002: {in_line}"]
    lane = (
        f'<bpmn:laneSet id="LS_1"><bpmn:lane id="LN-0003" govtic:unit="{other_unit.pk}">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    laned = definitions(
        lane
        + chain(
            ("startEvent", "SE-0001"),
            ("userTask", "UT-0002", {"govtic__performer": "owner"}),
            ("endEvent", "EE-0099"),
        )
    )
    assert errors(laned, sibling) == [f"LN-0003: {in_line}"]
    create = element(
        "serviceTask",
        "ST-0002",
        '<bpmn:extensionElements><govtic:param name="title" value="T" /><govtic:param name="to" value="owner" />'
        f'<govtic:param name="unit" value="{other_unit.pk}" /></bpmn:extensionElements>',
        govtic__action="createTask",
    )
    assert errors(simple(create), sibling) == [f"ST-0002: {in_line}"]
    assert compile_model(simple(create), unit=unit)
    assert errors(call("task-template:00000000-0000-0000-0000-000000000000"), unit)[0].startswith("CA-0002: ")

    def send(kind="sendTask", inner="", root='<bpmn:message id="MSG-0001" name="paid" />', **attributes):
        node = element(kind, "SD-0002", inner, govtic__targetProcess="REMOTE", **attributes)
        return definitions(chain(("startEvent", "SE-0001"), node, ("endEvent", "EE-0099")), root=root)

    assert compile_model(send(messageRef="MSG-0001"), unit=unit)["nodes"]["SD-0002"]["send"] == {
        "target_process": str(elsewhere.pk)
    }
    throw = '<bpmn:messageEventDefinition id="MED_1" messageRef="MSG-0001" />'
    assert compile_model(send("intermediateThrowEvent", throw), unit=unit)["nodes"]["SD-0002"]["send"]
    assert errors(send(messageRef="MSG-0001"), sibling) == [f"SD-0002: {outside}"]
    for unnamed in (
        send(),  # no message
        send(messageRef="MSG-0001", root='<bpmn:message id="MSG-0001" name=" " />'),
        send("intermediateThrowEvent", '<bpmn:messageEventDefinition id="MED_1" />'),
    ):
        assert errors(unnamed, unit) == ["SD-0002: Choose a message with a name."]
    assert there.pk


@pytest.mark.django_db
def test_graph_of_a_sample_model(unit):
    from work.models import TaskFieldDefinition, TaskTemplate

    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="priority", label="Priority")
    lanes = (
        '<bpmn:laneSet id="LS-0090"><bpmn:lane id="LN-0091" name="Desk" govtic:performer="starter">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef><bpmn:flowNodeRef>CA-0009</bpmn:flowNodeRef>"
        "</bpmn:lane></bpmn:laneSet>"
    )
    sub = chain(("startEvent", "SE-0021"), ("task", "T-0022"), ("endEvent", "EE-0023"))
    body = (
        lanes
        + element(
            "startEvent",
            "SE-0001",
            '<bpmn:conditionalEventDefinition id="CD_1" />',
            name="Intake task created",
            govtic__trigger="created",
            govtic__objectType="work.task",
            govtic__filter=str(template.pk),
        )
        + element(
            "userTask",
            "UT-0002",
            "<bpmn:documentation>Check the request</bpmn:documentation>"
            '<bpmn:extensionElements><govtic:preset name="priority" value="HIGH" /></bpmn:extensionElements>',
            name="Check",
            govtic__dueIn="P2D",
            govtic__template=str(template.pk),
        )
        + element("boundaryEvent", "BE-0003", TIMER.format("P3D"), attachedToRef="UT-0002")
        + element("exclusiveGateway", "GX-0004", default="SF-0012")
        + element("parallelGateway", "GP-0005")
        + element(
            "serviceTask",
            "ST-0006",
            '<bpmn:extensionElements><govtic:param name="to" value="starter" />'
            '<govtic:param name="title" value="{request.subject}" /></bpmn:extensionElements>',
            govtic__action="notify",
        )
        + element("subProcess", "SP-0007", sub)
        + element("parallelGateway", "GP-0008")
        + element("callActivity", "CA-0009", calledElement=f"task-template:{template.pk}")
        + element("endEvent", "EE-0013")
        + element("endEvent", "EE-0014", '<bpmn:errorEventDefinition id="ED_1" errorRef="ERR-0051" />')
        + flow("SF-0010", "SE-0001", "UT-0002")
        + flow("SF-0011", "UT-0002", "GX-0004")
        + flow("SF-0015", "GX-0004", "GP-0005", "amount &gt; 10")
        + flow("SF-0012", "GX-0004", "CA-0009")
        + flow("SF-0016", "GP-0005", "ST-0006")
        + flow("SF-0017", "GP-0005", "SP-0007")
        + flow("SF-0018", "ST-0006", "GP-0008")
        + flow("SF-0019", "SP-0007", "GP-0008")
        + flow("SF-0020", "GP-0008", "EE-0013")
        + flow("SF-0024", "CA-0009", "EE-0013")
        + flow("SF-0025", "BE-0003", "EE-0014")
    )
    graph = compile_model(definitions(body, root=MESSAGE + ERROR), unit=unit)
    nodes = graph["nodes"]
    assert graph["starts"] == ["SE-0001"]
    assert graph["messages"] == {"MSG-0050": "Request received"}
    assert graph["errors"] == {"ERR-0051": "REFUSED"}
    assert graph["lanes"] == {"LN-0091": {"name": "Desk", "performer": "starter", "unit": None}}
    assert graph["boundaries"] == {"UT-0002": ["BE-0003"]}
    assert graph["flows"]["SF-0015"] == {"src": "GX-0004", "dst": "GP-0005", "cond": "amount > 10"}
    assert nodes["SE-0001"]["event"] == {
        "type": "conditional",
        "message": None,
        "correlation": None,
        "timer": None,
        "condition": None,
        "error_code": None,
        "trigger": "created",
        "object_type": "work.task",
        "filter": str(template.pk),
    }
    assert nodes["UT-0002"] == {
        "kind": "userTask",
        "name": "Check",
        "doc": "Check the request",
        "scope": None,
        "lane": "LN-0091",
        "in": ["SF-0010"],
        "out": ["SF-0011"],
        "attached": None,
        "cancel": None,
        "event": None,
        "task": {
            "performer": "starter",
            "unit": None,
            "template": str(template.pk),
            "due_in": "P2D",
            "presets": {"priority": "HIGH"},
        },
        "separate_from": [],
        "decision": None,
        "evidence_required": False,
        "duration": None,
        "action": None,
        "call": None,
        "send": None,
        "default": None,
        "form": None,
    }
    assert nodes["BE-0003"]["attached"] == "UT-0002" and nodes["BE-0003"]["cancel"] is True
    assert nodes["BE-0003"]["event"]["timer"] == {"kind": "duration", "value": "P3D"}
    assert nodes["GX-0004"]["default"] == "SF-0012"
    assert nodes["ST-0006"]["action"] == {
        "type": "notify",
        "params": {"to": "starter", "title": "{request.subject}"},
        "connector": None,
        "path": None,
        "method": None,
        "result": None,
    }
    assert nodes["T-0022"]["scope"] == "SP-0007" and nodes["SE-0021"]["scope"] == "SP-0007"
    assert nodes["CA-0009"]["call"] == {"task_template": str(template.pk)}
    assert nodes["EE-0014"]["event"]["error_code"] == "REFUSED"
    json.dumps(graph)


@pytest.mark.parametrize(
    ("snippet", "message"),
    [
        (
            element("userTask", "UT-0002", govtic__performer="starter", govtic__dueIn="P999999999W"),
            "100 years",
        ),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("P3000000D")), "100 years"),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("PT0S")), "at least one minute"),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("PT30S")), "at least one minute"),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("P101Y")), "100 years"),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("P0M")), "at least one minute"),
        (element("intermediateCatchEvent", "IC-0002", TIMER.format("P1M2Y")), "Enter a duration"),
        (element("userTask", "UT-0002", govtic__performer="starter", govtic__dueIn="P1201M"), "100 years"),
    ],
)
def test_out_of_range_timers_are_reported_under_the_element_code(snippet, message):
    problems = errors(simple(snippet))
    assert len(problems) == 1 and problems[0].startswith(snippet.split('id="')[1][:7] + ": ")
    assert message in problems[0]


@pytest.mark.parametrize(
    ("timer", "value"),
    [("timeDate", "2020-01-01T09:00:00Z"), ("timeCycle", "R2/2020-01-01T09:00:00Z/P1D")],
)
def test_a_timer_start_must_still_fire(timer, value):
    definition = TIMER.replace("timeDuration", timer).format(value)
    xml = definitions(chain(element("startEvent", "SE-0001", definition), ("endEvent", "EE-0099")))
    assert errors(xml) == ["SE-0001: The start date has passed."]
    future = TIMER.replace("timeDuration", "timeDate").format("2999-01-01T09:00:00Z")
    compile_model(
        definitions(chain(element("startEvent", "SE-0001", future), ("endEvent", "EE-0099"))), unit=None
    )


def test_a_timer_start_is_counted_from_its_arming_by_one_helper():
    """A duration and a cycle without a start count from the moment the version went live, before that from
    the creation of the deployment, or from now when a model is only being checked; every repetition is that
    moment plus that many steps."""

    def at(*args):
        return datetime(*args, tzinfo=UTC)

    deployment = SimpleNamespace(created_at=at(2025, 12, 1), adopted_at=at(2026, 1, 31, 12))
    cycle, duration = {"kind": "cycle", "value": "R3/P1M"}, {"kind": "duration", "value": "P1M"}
    with timezone.override(UTC):
        approved = SimpleNamespace(created_at=at(2026, 1, 31, 12), adopted_at=None)  # not live yet
        assert start_due(cycle, approved) == (at(2026, 2, 28, 12), None)
        assert start_due(cycle, deployment) == (at(2026, 2, 28, 12), None)
        assert start_due(cycle, deployment, at(2026, 2, 28, 12)) == (at(2026, 3, 31, 12), None)
        assert start_due(cycle, deployment, at(2026, 3, 31, 12)) == (at(2026, 4, 30, 12), None)
        assert start_due(cycle, deployment, at(2026, 4, 30, 12)) == (None, "The start date has passed.")
        assert start_due(duration, deployment) == (at(2026, 2, 28, 12), None)
        assert start_due(duration, deployment, at(2026, 2, 28, 12)) == (None, "The start date has passed.")
        with patch("django.utils.timezone.now", return_value=at(2026, 5, 31, 8)):
            assert start_due(cycle) == (at(2026, 6, 30, 8), None)  # checking a model: from now
        beyond = {"kind": "duration", "value": "P12M"}
        assert start_due(beyond, SimpleNamespace(created_at=at(9999, 6, 1), adopted_at=None))[0] is None


@pytest.mark.parametrize("value", ["=wait", "{wait}", "P{months}M"])
def test_a_timer_start_takes_no_expression_or_placeholder(value):
    definition = TIMER.format(value)
    xml = definitions(chain(element("startEvent", "SE-0001", definition), ("endEvent", "EE-0099")))
    assert errors(xml) == [
        "SE-0001: A timer start takes a date, a duration or a cycle, not an expression or a placeholder."
    ]


@pytest.mark.parametrize("value", ["P1M", "P1Y", "P1Y2M10D", "PT1M"])
def test_a_timer_start_takes_months_and_years(value):
    definition = TIMER.format(value)
    compile_model(
        definitions(chain(element("startEvent", "SE-0001", definition), ("endEvent", "EE-0099"))), unit=None
    )


TASK_START = element(
    "startEvent", "SE-0001", CONDITIONAL, govtic__objectType="work.task", govtic__trigger="created"
)


def started_by(start, *middle):
    """``start`` → ``middle`` → the end EE-0099."""
    return definitions(chain(start, *middle, ("endEvent", "EE-0099")))


def service(action=None, /, **params):
    """A service task ST-0020 with the action and its govtic:param entries."""
    entries = "".join(f"<govtic:param name={quoteattr(n)} value={quoteattr(v)} />" for n, v in params.items())
    inner = f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>" if params else ""
    attributes = {"govtic__action": action} if action else {}
    return element("serviceTask", "ST-0020", inner, **attributes)


ACTION_LIST = "Choose the task action."
BAD_PLACEHOLDER = "is not a valid placeholder"


@pytest.mark.parametrize(
    ("snippet", "problem"),
    [
        (service("set", total="=amount * 2"), None),
        (service("set", total="{amount}", label="Case {business_key}", plain="done"), None),
        (service("set"), "Set at least one variable"),
        (service("set", total="=a ** b"), "ST-0020: "),
        (service("set", total="{a b}"), BAD_PLACEHOLDER),
        (service("set", total="{amount + 1}"), BAD_PLACEHOLDER),
        (service("notify", to="starter", title="Approved", message="Case {business_key}"), None),
        (service("notify", to="=reviewer", title="{subject}"), None),
        (service("notify", to="starter"), "Fill in: Title."),
        (service("notify", title="Hi"), "Fill in: Recipient."),
        (service("notify", to="anyone", title="Hi"), "Choose the recipient."),
        (service("notify", to="starter", title="Hi", message="=a ** b"), "ST-0020: "),
        (service("notify", to="starter", title="Hi {1}"), BAD_PLACEHOLDER),
        (service("createTask", title="Follow up", to="owner", due_in="P2D", description="note"), None),
        (service("createTask", title="Follow up", to="owner", due_in="=wait"), None),
        (service("createTask", title="Follow up", to="owner", due_in="{wait}"), None),
        (service("createTask", title="Follow up", to="owner", due_in="P1M"), None),
        (service("createTask", title="Follow up", to="owner", due_in="P1Y2M10D"), None),
        (service("createTask", title="Follow up", to="owner", due_in="P101Y"), "100 years"),
        (service("createTask", title="Follow up", to="owner", due_in="P1Q"), "Enter a duration"),
        (service("createTask", title="Follow up", to="owner", due_in="{a b}"), "Enter a duration"),
        (service("createTask", title="Follow up"), "Fill in: Performer."),
        (service("updateRecord", action="done", justification="Closed"), None),
        (service("updateRecord", action="reopen"), None),
        (service("updateRecord", action="=lower(decision)"), None),
        (service("updateRecord", action="{decision}"), None),
        (service("updateRecord"), "Fill in: Task action."),
        (service("updateRecord", action="finish"), ACTION_LIST),
        (service("updateRecord", action="Done"), ACTION_LIST),
        (service("updateRecord", action="'done'"), ACTION_LIST),  # quotes are part of a plain text
        (service("updateRecord", action=" done "), ACTION_LIST),
        (service("updateRecord", action="done", justification="{1}"), BAD_PLACEHOLDER),
    ],
)
def test_each_service_action_checks_its_parameters(snippet, problem):
    xml = started_by(TASK_START, snippet)  # an update record moves the task a task event starts on
    if problem is None:
        compile_model(xml, unit=None)
    else:
        assert any(m.startswith("ST-0020: ") and problem in m for m in errors(xml))


def test_a_literal_task_action_is_one_of_the_task_actions():
    update = service("updateRecord", action="finish")
    assert errors(started_by(TASK_START, update)) == [f"ST-0020: {ACTION_LIST}"]
    for action in ("start", "wait", "block", "done", "cancel", "reopen"):
        compile_model(started_by(TASK_START, service("updateRecord", action=action)), unit=None)


def test_values_reach_the_graph_as_written():
    graph = compile_model(
        simple(service("set", total="=amount * 2", label="Case {business_key}", state="done", n="{amount}")),
        unit=None,
    )
    assert graph["nodes"]["ST-0020"]["action"]["params"] == {
        "total": "=amount * 2",
        "label": "Case {business_key}",
        "state": "done",
        "n": "{amount}",
    }


@pytest.mark.django_db
def test_a_preset_follows_the_value_rule():
    from work.models import TaskFieldDefinition, TaskTemplate

    template = TaskTemplate.objects.create(name="Intake")
    for key in ("risk", "owner", "n"):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title())

    def user_task(**presets):
        entries = "".join(
            f"<govtic:preset name={quoteattr(n)} value={quoteattr(v)} />" for n, v in presets.items()
        )
        return simple(
            element(
                "userTask",
                "UT-0002",
                f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>",
                govtic__performer="starter",
                govtic__template=str(template.pk),
            )
        )

    graph = compile_model(user_task(risk="High", owner="{record.label}", n="=amount * 2"), unit=None)
    assert graph["nodes"]["UT-0002"]["task"]["presets"] == {
        "risk": "High",
        "owner": "{record.label}",
        "n": "=amount * 2",
    }
    assert errors(user_task(risk="{a b}")) == [
        "UT-0002: “{a b}” is not a valid placeholder; write the name of a case value, such as {amount} or {record.label}."
    ]
    assert errors(user_task(risk="=a ** b"))[0].startswith("UT-0002: ")


@pytest.mark.parametrize("due", ["P1M", "P1Y", "{deadline}", "=deadline", "P{n}D"])
def test_a_due_time_takes_months_years_placeholders_and_expressions(due):
    compile_model(
        simple(("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__dueIn": due})), unit=None
    )


def test_a_due_time_that_is_neither_a_duration_nor_a_value_is_refused():
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__dueIn": "next week"}))
    assert errors(xml) == ["UT-0002: Enter a duration such as P3D, PT4H or P2W."]
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__dueIn": "={a b}"}))
    assert errors(xml)[0].startswith("UT-0002: ")


@pytest.mark.parametrize(
    "value",
    ["{deadline}", "=deadline", "P{n}D", "P1M", "P1Y"],
)
def test_a_timer_event_takes_months_years_placeholders_and_expressions(value):
    compile_model(simple(element("intermediateCatchEvent", "IC-0002", TIMER.format(value))), unit=None)


@pytest.mark.django_db
def test_connector_calls_check_connector_method_and_path(unit, other_unit, settings):
    from core.models import OrganizationUnit
    from governance.bpms_models import ProcessConnector
    from work.models import TaskTemplate

    settings.BPMS_ALLOWED_ORIGINS = {"https://api.example"}
    ProcessConnector.objects.create(
        code="crm", name="CRM", unit=unit, base_url="https://api.example", secret="s" * 32
    )
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    ProcessConnector.objects.create(
        code="hq", name="HQ", unit=root, base_url="https://api.example", secret="s" * 32
    )
    ProcessConnector.objects.create(
        code="adm", name="ADM", unit=other_unit, base_url="https://api.example", secret="s" * 32
    )
    ProcessConnector.objects.create(
        code="old", name="Old", unit=unit, base_url="https://api.example", secret="s" * 32, enabled=False
    )

    def call(kind="serviceTask", **attributes):
        action = {"govtic__action": "http"} if kind == "serviceTask" else {}
        return element(kind, "ST-0020", **action, **attributes)

    accepted = [
        call(govtic__connector="crm"),
        call(govtic__connector="crm", govtic__method="GET", govtic__path="/cases?status=open"),
        call(govtic__connector="crm", govtic__path="cases/2026"),
        call("sendTask", govtic__connector="crm", govtic__path="/inbox"),
        call("intermediateThrowEvent", govtic__connector="crm").replace(
            "></bpmn:intermediateThrowEvent>",
            '><bpmn:messageEventDefinition id="MD_1" /></bpmn:intermediateThrowEvent>',
        ),
    ]
    for snippet in accepted:
        compile_model(simple(snippet), unit=unit)
    rejected = {
        call(): "Choose an enabled connector of the process unit.",
        call(govtic__connector="nope"): "Choose an enabled connector of the process unit.",
        call(govtic__connector="old"): "Choose an enabled connector of the process unit.",
        call(govtic__connector="adm"): "Choose an enabled connector of the process unit.",
        call(govtic__connector="hq"): "Choose an enabled connector of the process unit.",  # the unit above's
        call("sendTask", govtic__connector="old"): "Choose an enabled connector of the process unit.",
        call(govtic__connector="crm", govtic__method="TRACE"): "Choose the method",
        **{
            call(govtic__connector="crm", govtic__path=path): "Enter a path relative to the connector"
            for path in (
                "https://evil.example/x",
                "//evil.example/x",
                "/a/../admin",
                "/a/%2e%2e/admin",
                "/a#frag",
                "/a?b=1?c=2",
                "/a b",
                "\\\\evil",
            )
        },
    }
    for snippet, problem in rejected.items():
        assert any(m.startswith("ST-0020: ") and problem in m for m in errors(simple(snippet), unit)), snippet
    template = TaskTemplate.objects.create(name="Intake", active=False)
    unknown = service("createTask", title="T", to="owner", template=str(template.pk), unit="nope")
    found = errors(simple(unknown), unit)
    assert "ST-0020: No active task template has this id." in found
    assert "ST-0020: No active organization unit has this id." in found


RESERVED = "These variable names are reserved by the platform: {}."


def with_result(snippet, name):
    return snippet.replace("<bpmn:serviceTask ", f'<bpmn:serviceTask govtic:result="{name}" ', 1)


@pytest.mark.parametrize(
    ("snippet", "names"),
    [
        (service("set", record="1"), "record"),
        (service("set", total="1", starter="2", business_key="3"), "business_key, starter"),
        (with_result(service("createTask", title="T", to="owner"), "record"), "record"),
        (with_result(service("set", total="1"), "starter"), "starter"),
    ],
    ids=["set", "several", "result", "result of set"],
)
def test_a_service_task_cannot_write_a_reserved_variable(snippet, names):
    assert errors(simple(snippet)) == [f"ST-0020: {RESERVED.format(names)}"]


def params(**values):
    entries = "".join(f"<govtic:param name={quoteattr(n)} value={quoteattr(v)} />" for n, v in values.items())
    return f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>"


def message_to(code, inner=""):
    """A send task SD-0002 messaging the process ``code``."""
    node = element("sendTask", "SD-0002", inner, messageRef="MSG-0001", govtic__targetProcess=code)
    return definitions(
        chain(("startEvent", "SE-0001"), node, ("endEvent", "EE-0099")),
        root='<bpmn:message id="MSG-0001" name="paid" />',
    )


@pytest.mark.django_db
def test_a_call_activity_declares_its_parameters_and_one_result(actors, process):
    callee = another(process, "CAL")

    def call(inner="", **attributes):
        return simple(element("callActivity", "CA-0002", inner, calledElement="CAL", **attributes))

    declared = compile_model(
        call(
            params(amount="=total * 2", label="Case {business_key}", copy="{total}"), govtic__result="answer"
        ),
        unit=process.unit,
    )
    assert declared["nodes"]["CA-0002"]["call"] == {
        "process": str(callee.pk),
        "params": {"amount": "=total * 2", "label": "Case {business_key}", "copy": "{total}"},
        "result": "answer",
    }
    assert errors(call(params(amount="=a ** b")), process.unit)[0].startswith("CA-0002: ")
    assert BAD_PLACEHOLDER in errors(call(params(amount="{total.}")), process.unit)[0]
    assert errors(call(params(**{" ": "1"})), process.unit) == ["CA-0002: Name every parameter."]
    assert errors(call(params(record="1", starter="2")), process.unit) == [
        f"CA-0002: {RESERVED.format('record, starter')}"
    ]
    assert errors(call(govtic__result="business_key"), process.unit) == [
        f"CA-0002: {RESERVED.format('business_key')}"
    ]


@pytest.mark.django_db
def test_a_send_to_a_process_cannot_put_a_reserved_name_in_the_target_payload(actors, process):
    another(process, "CAL")
    compile_model(message_to("CAL", params(amount="{total}")), unit=process.unit)
    assert errors(message_to("CAL", params(amount="{total}", record="1")), process.unit) == [
        f"SD-0002: {RESERVED.format('record')}"
    ]


@pytest.mark.django_db
def test_reserved_names_are_listed_with_the_other_problems_when_the_target_does_not_resolve(actors, process):
    call = element(
        "callActivity", "CA-0002", params(record="1"), calledElement="MISSING", govtic__result="starter"
    )
    assert errors(simple(call), process.unit) == [
        "CA-0002: No process has the code MISSING.",
        f"CA-0002: {RESERVED.format('record, starter')}",
    ]
    assert errors(message_to("MISSING", params(business_key="1")), process.unit) == [
        "SD-0002: No process has the code MISSING.",
        f"SD-0002: {RESERVED.format('business_key')}",
    ]


@pytest.mark.django_db
def test_a_task_template_call_takes_no_parameters_or_result():
    from work.models import TaskTemplate

    template = TaskTemplate.objects.create(name="Intake")

    def call(inner="", **attributes):
        called = f"task-template:{template.pk}"
        return in_lane(element("callActivity", "CA-0002", inner, calledElement=called, **attributes))

    assert compile_model(call(), unit=None)
    refusal = ["CA-0002: A call of a task template takes no parameters or result."]
    assert errors(call(params(amount="{total}"))) == refusal
    assert errors(call(govtic__result="answer")) == refusal


@pytest.mark.django_db
def test_a_task_template_with_a_reserved_field_key_is_refused_for_a_task_a_call_and_a_start_form():
    from work.models import TaskFieldDefinition, TaskTemplate

    template = TaskTemplate.objects.create(name="Intake")
    for key in ("record", "starter"):
        TaskFieldDefinition.objects.create(template=template, key=key, label=key.title())
    TaskFieldDefinition.objects.create(template=template, key="business_key", label="Key", active=False)
    task = simple(
        ("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__template": str(template.pk)})
    )
    call = in_lane(element("callActivity", "CA-0002", calledElement=f"task-template:{template.pk}"))
    form = definitions(
        chain(("startEvent", "SE-0001", {"govtic__template": str(template.pk)}), ("endEvent", "EE-0099"))
    )

    def rename(key):
        return f"Rename the field “{key}” of the template “Intake”: the name is reserved."

    assert errors(task) == [f"UT-0002: {rename('record')}", f"UT-0002: {rename('starter')}"]
    assert errors(call) == [f"CA-0002: {rename('record')}", f"CA-0002: {rename('starter')}"]
    assert errors(form) == [f"SE-0001: {rename('record')}", f"SE-0001: {rename('starter')}"]
    TaskFieldDefinition.objects.filter(template=template).update(active=False)  # kept values only
    assert (
        compile_model(task, unit=None) and compile_model(call, unit=None) and compile_model(form, unit=None)
    )


@pytest.mark.django_db
def test_a_process_acts_only_on_processes_its_owner_can_operate(actors, process, user_factory):
    from core.models import OrganizationUnit
    from governance import models as m

    unit, owner = process.unit, process.owner
    root = OrganizationUnit.objects.create(code="ROOT", name="Root")
    unit.parent = root
    unit.save()
    above, stranger = another(process, "ABOVE"), user_factory(role=None)
    m.ITProcess.objects.filter(pk=above.pk).update(unit=root, owner=stranger)
    another(process, "SIBLING")  # the same unit and owner
    refusal = "The owner of this process can't operate the process “ABOVE”."

    def call(code):
        return simple(element("callActivity", "CA-0002", calledElement=code))

    assert errors(call("ABOVE"), unit, owner) == [f"CA-0002: {refusal}"]
    assert errors(message_to("ABOVE"), unit, owner) == [f"SD-0002: {refusal}"]
    assert compile_model(call("ABOVE"), unit=unit)  # an unknown owner is not checked
    assert compile_model(call("ABOVE"), unit=unit, owner=stranger)  # its own owner operates it
    assert compile_model(call("SIBLING"), unit=unit, owner=owner)
    assert compile_model(message_to("SIBLING"), unit=unit, owner=owner)


def test_problems_are_collected_and_labelled_with_the_element_name_and_code():
    xml = simple(("userTask", "UT-0002", {"name": "Review&#10;request"}), ("serviceTask", "ST-0003"))
    expected = [
        {"element": "UT-0002", "text": "Review request (UT-0002): Choose who performs this task."},
        {"element": "ST-0003", "text": "ST-0003: Choose the action of this service task."},
    ]
    assert problems(xml, unit=None) == expected
    assert errors(xml) == [problem["text"] for problem in expected]  # approval reads the same labels
    assert problems(simple(), unit=None) == []


@pytest.mark.parametrize(
    ("snippet", "message"),
    [
        (("userTask", "UT-0020", {"govtic__performer": "role:"}), "Choose who performs this task."),
        (element("serviceTask", "ST-0020"), "Choose the action of this service task."),
        (service("notify"), "Fill in: Recipient, Title."),
        (service("notify", to="user:", title="Hi"), "Choose the recipient."),
        (service("createTask"), "Fill in: Title, Performer."),
        (service("updateRecord"), "Fill in: Task action."),
        (
            element("inclusiveGateway", "GI-0020"),
            "An inclusive gateway can't run on the platform; use exclusive or parallel gateways.",
        ),
        (
            element("subProcess", "SP-0020", triggeredByEvent="true"),
            "An event subprocess can't run on the platform; use boundary events.",
        ),
        (
            element("userTask", "UT-0020", "<bpmn:standardLoopCharacteristics />", govtic__performer="owner"),
            "A loop marker can't run on the platform; draw the loop with a gateway.",
        ),
        (element("transaction", "A-0020"), "“transaction” is not supported in an executable process."),
    ],
)
def test_problems_use_the_words_of_the_panel(snippet, message):
    code = snippet[1] if isinstance(snippet, tuple) else snippet.split('id="', 1)[1].split('"', 1)[0]
    assert f"{code}: {message}" in errors(started_by(TASK_START, snippet))


@pytest.mark.django_db
def test_a_person_who_performs_a_task_carries_out_tasks_in_its_unit(user_factory, unit, other_unit):
    from core.forms import person_label
    from core.models import OrganizationUnit, Role
    from work.models import TaskTemplate

    worker, reader = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), user_factory(unit=unit)
    other_unit.parent = unit  # below the process unit: in its line
    other_unit.save()

    def task(person=None, **attributes):
        performer = {"govtic__performer": f"user:{person.pk}"} if person else {}
        return simple(("userTask", "UT-0002", {"name": "Review", **performer, **attributes}))

    compile_model(task(worker), unit=unit)
    assert errors(task(reader), unit) == [
        f"Review (UT-0002): {person_label(reader)} cannot carry out tasks in {unit}."
    ]
    # The task's own unit counts, and so does the performer it takes from its lane.
    assert errors(task(worker, govtic__unit=str(other_unit.pk)), unit) == [
        f"Review (UT-0002): {person_label(worker)} cannot carry out tasks in {other_unit}."
    ]
    lane = (
        f'<bpmn:laneSet id="LS_1"><bpmn:lane id="LN-0003" govtic:performer="user:{reader.pk}">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    laned = definitions(
        lane + chain(("startEvent", "SE-0001"), ("userTask", "UT-0002"), ("endEvent", "EE-0099"))
    )
    assert errors(laned, unit) == [f"UT-0002: {person_label(reader)} cannot carry out tasks in {unit}."]
    # A lane's refused unit is the lane's problem alone: nobody is checked against it.
    outside = OrganizationUnit.objects.create(code="OUT", name="Outside")
    refused = laned.replace('govtic:performer="user:', f'govtic:unit="{outside.pk}" govtic:performer="user:')
    assert errors(refused, unit) == ["LN-0003: Choose the process unit, a unit above it or a unit below it."]
    # A call of a task template is a task its lane's person performs: they carry out tasks there too.
    template = TaskTemplate.objects.create(name="Intake")
    called = ("callActivity", "CA-0002", {"calledElement": f"task-template:{template.pk}"})
    call = definitions(
        lane.replace("UT-0002", "CA-0002") + chain(("startEvent", "SE-0001"), called, ("endEvent", "EE-0099"))
    )
    assert errors(call, unit) == [f"CA-0002: {person_label(reader)} cannot carry out tasks in {unit}."]
    assert compile_model(call.replace(f"user:{reader.pk}", f"user:{worker.pk}"), unit=unit)


@pytest.mark.django_db
def test_a_role_that_performs_a_task_carries_out_tasks_and_so_does_the_person_of_create_task(
    user_factory, unit
):
    """Reader, Auditor and Administrator hold no right to carry out tasks: a pool of theirs would wait for ever.
    A notice may go to any role; Create task's person is checked as a task's."""
    from core.forms import person_label
    from core.models import AccessRole, Role
    from work.models import TaskTemplate

    reader, editor = (AccessRole.objects.get(code=code) for code in (Role.VIEWER, Role.EDITOR))
    auditor = AccessRole.objects.get(code=Role.AUDITOR)
    refusal = "The role {} cannot carry out tasks: choose a role that can."

    def task(role):
        return simple(("userTask", "UT-0002", {"name": "Review", "govtic__performer": f"role:{role.id}"}))

    assert compile_model(task(editor), unit=unit)
    assert errors(task(reader), unit) == [f"Review (UT-0002): {refusal.format(reader.display_name)}"]
    # A lane's role, for the task in it and for a call of a task template.
    template = TaskTemplate.objects.create(name="Intake")
    lane = (
        f'<bpmn:laneSet id="LS_1"><bpmn:lane id="LN-0003" govtic:performer="role:{auditor.id}">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef><bpmn:flowNodeRef>CA-0004</bpmn:flowNodeRef>"
        "</bpmn:lane></bpmn:laneSet>"
    )
    called = ("callActivity", "CA-0004", {"calledElement": f"task-template:{template.pk}"})
    laned = definitions(
        lane + chain(("startEvent", "SE-0001"), ("userTask", "UT-0002"), called, ("endEvent", "EE-0099"))
    )
    assert errors(laned, unit) == [
        f"{code}: {refusal.format(auditor.display_name)}" for code in ("UT-0002", "CA-0004")
    ]
    admin = AccessRole.objects.get(code=Role.ADMIN)
    clerk = user_factory(unit=unit)  # a reader of the unit

    def action(kind, to):
        params = f'<govtic:param name="to" value="{to}" /><govtic:param name="title" value="T" />'
        return simple(
            element(
                "serviceTask",
                "ST-0002",
                f"<bpmn:extensionElements>{params}</bpmn:extensionElements>",
                govtic__action=kind,
            )
        )

    assert compile_model(action("notify", f"role:{admin.id}"), unit=unit)  # told, not given work
    assert errors(action("createTask", f"role:{admin.id}"), unit) == [
        f"ST-0002: {refusal.format(admin.display_name)}"
    ]
    assert errors(action("createTask", f"user:{clerk.pk}"), unit) == [
        f"ST-0002: {person_label(clerk)} cannot carry out tasks in {unit}."
    ]
    assert compile_model(action("createTask", f"role:{editor.id}"), unit=unit)


@pytest.mark.django_db
def test_initial_values_fill_the_active_fields_of_the_task_template():
    from work.models import TaskFieldDefinition, TaskTemplate

    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="risk", label="Risk")
    TaskFieldDefinition.objects.create(template=template, key="old", label="Old", active=False)

    def user_task(template=None, **presets):
        entries = "".join(
            f"<govtic:preset name={quoteattr(n)} value={quoteattr(v)} />" for n, v in presets.items()
        )
        chosen = {"govtic__template": str(template.pk)} if template else {}
        return simple(
            element(
                "userTask",
                "UT-0002",
                f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>",
                govtic__performer="starter",
                **chosen,
            )
        )

    assert compile_model(user_task(template, risk="High"), unit=None)["nodes"]["UT-0002"]["task"][
        "presets"
    ] == {"risk": "High"}
    # A field deactivated or removed after the value was set leaves it in the model: approval names it.
    assert errors(user_task(template, risk="High", old="x", gone="y")) == [
        "UT-0002: Remove the initial value “old”: the template has no such active field.",
        "UT-0002: Remove the initial value “gone”: the template has no such active field.",
    ]
    assert errors(user_task(risk="High")) == [
        "UT-0002: Initial values need a task template: choose one or remove them."
    ]
    assert errors(user_task(template, **{"": "x"})) == ["UT-0002: Name every initial value."]


def test_update_record_needs_a_start_from_a_task_event():
    update = service("updateRecord", action="done")
    refusal = "ST-0020: Update record needs the process to start from a task event."
    assert errors(simple(update)) == [refusal]
    contract = element(
        "startEvent",
        "SE-0001",
        CONDITIONAL,
        govtic__objectType="governance.contract",
        govtic__trigger="state:renewal_decision:RENEW",
    )
    assert errors(started_by(contract, update)) == [refusal]  # its instances are about a contract
    assert compile_model(started_by(TASK_START, update), unit=None)


@pytest.mark.django_db
def test_a_send_to_a_deployed_process_names_a_message_it_waits_for(actors, process):
    from tests.support.bpms import implement

    target = another(process, "TGT")

    def send(message):
        return started_by(
            ("startEvent", "SE-0001"),
            element(
                "sendTask", "SD-0002", name="Notify", govtic__targetProcess="TGT", govtic__message=message
            ),
        )

    # Not deployed yet: the two processes are designed together.
    assert compile_model(send("shipped"), unit=process.unit, owner=process.owner)
    receive = element("receiveTask", "RC-0011", messageRef="MSG-0010")
    implement(
        actors,
        target,
        definitions(
            chain(("startEvent", "SE-0010"), receive, ("endEvent", "EE-0019")),
            root='<bpmn:message id="MSG-0010" name="paid" />',
        ),
    )
    assert compile_model(send("paid"), unit=process.unit, owner=process.owner)
    assert errors(send("shipped"), process.unit, process.owner) == [
        "Notify (SD-0002): The process “TGT” doesn't wait for the message “shipped”."
    ]
    # A send to the process itself reaches this model once in force: the model's own waits count, not those
    # of its version in force (which waits for nothing).
    implement(actors, process, definitions(chain(("startEvent", "SE-0020"), ("endEvent", "EE-0029"))))

    def again(message):
        body = chain(
            ("startEvent", "SE-0001"),
            element(
                "sendTask",
                "SD-0002",
                name="Notify",
                govtic__targetProcess=process.code,
                govtic__message=message,
            ),
            element("receiveTask", "RC-0003", messageRef="MSG-0010"),
            ("endEvent", "EE-0099"),
        )
        return definitions(body, root='<bpmn:message id="MSG-0010" name="again" />')

    options = {"unit": process.unit, "owner": process.owner, "process_id": process.pk}
    assert compile_model(again("again"), **options)
    assert errors(again("later"), **options) == [
        f"Notify (SD-0002): The process “{process.code}” doesn't wait for the message “later”."
    ]


@pytest.mark.django_db
def test_the_run_summary_says_what_each_step_does_in_the_words_of_the_panel(
    actors, process, settings, django_assert_num_queries
):
    from core.forms import person_label
    from core.models import AccessRole, Capability
    from governance.bpms_models import ProcessConnector
    from governance.services.bpms_summary import describe
    from tests.support.bpms import timer, wait
    from work.models import TaskFieldDefinition, TaskTemplate

    owner, unit = actors[0], process.unit
    settings.BPMS_ALLOWED_ORIGINS = {"https://api.example"}
    ProcessConnector.objects.create(
        code="crm", name="CRM", unit=unit, base_url="https://api.example", secret="s" * 32
    )
    template = TaskTemplate.objects.create(name="Intake")
    TaskFieldDefinition.objects.create(template=template, key="priority", label="Priority")
    desk = AccessRole.objects.create(code="DESK", name="Desk team")
    desk.capabilities.add(*Capability.objects.filter(code__in=TASK_WORK))
    another(process, "PAY")
    lanes = (
        '<bpmn:laneSet id="LS-0090"><bpmn:lane id="LN-0092" name="Front" govtic:performer="starter">'
        "<bpmn:flowNodeRef>CA-0014</bpmn:flowNodeRef></bpmn:lane>"
        f'<bpmn:lane id="LN-0091" name="Desk" govtic:performer="role:{desk.id}">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    body = (
        lanes
        + element(
            "startEvent",
            "SE-0001",
            '<bpmn:conditionalEventDefinition id="CD_1" />',
            govtic__trigger="created",
            govtic__objectType="work.task",
            govtic__filter=str(template.pk),
        )
        + element(
            "userTask",
            "UT-0002",
            '<bpmn:extensionElements><govtic:preset name="priority" value="HIGH" /></bpmn:extensionElements>',
            name="Check",
            govtic__dueIn="P3D",
            govtic__template=str(template.pk),
            govtic__unit=str(unit.pk),
        )
        + element(
            "boundaryEvent", "BE-0003", TIMER.format("P2D"), attachedToRef="UT-0002", cancelActivity="false"
        )
        + element("exclusiveGateway", "GX-0004", default="SF-0012")
        + element(
            "serviceTask",
            "ST-0005",
            params(amount="{amount}", status="open"),
            name="Register",
            govtic__action="http",
            govtic__connector="crm",
            govtic__path="/cases",
            govtic__result="case",
        )
        + element(
            "serviceTask",
            "ST-0006",
            params(to=f"user:{owner.pk}", title="Request {business_key} received"),
            name="Tell",
            govtic__action="notify",
        )
        + element(
            "sendTask",
            "SD-0007",
            params(order="{business_key}"),
            messageRef="MSG-0050",
            govtic__targetProcess="PAY",
        )
        + wait("IC-0008", "work.task", "state:status:DONE", govtic__correlation="case")
        + element("intermediateCatchEvent", "IC-0009", timer("IC-0009", "cycle", "R12/P1M"))
        + element("endEvent", "EE-0013")
        + element("callActivity", "CA-0014", name="Collect", calledElement=f"task-template:{template.pk}")
        + element("startEvent", "SE-0023", name="Asked", govtic__template=str(template.pk))
        + flow("SF-0010", "SE-0001", "UT-0002")
        + flow("SF-0024", "SE-0023", "UT-0002")
        + flow("SF-0011", "UT-0002", "GX-0004")
        + flow("SF-0012", "GX-0004", "ST-0006")  # the default, listed last as it is tried
        + flow("SF-0015", "GX-0004", "ST-0005", "amount &gt; 10")
        + flow("SF-0016", "ST-0005", "SD-0007")
        + flow("SF-0017", "SD-0007", "IC-0008")
        + flow("SF-0018", "IC-0008", "IC-0009")
        + flow("SF-0019", "IC-0009", "CA-0014")
        + flow("SF-0022", "CA-0014", "EE-0013")
        + flow("SF-0020", "ST-0006", "EE-0013")
        + flow("SF-0021", "BE-0003", "EE-0013")
    )
    graph = compile_model(definitions(body, root=MESSAGE), unit=unit, owner=owner)
    # One query per kind of record named: people, roles, units, task templates, their fields, processes and
    # connectors.
    with django_assert_num_queries(7):
        rows = describe(graph, unit=unit)
    # In flow order, breadth-first from the starts: the boundary event after its task, the gateway's paths
    # in the order they are tried.
    assert [(row["code"], row["kind"], row["settings"]) for row in rows] == [
        (
            "SE-0001",
            "Conditional Start Event",
            [("Starts on", "Task · created"), ("Task template", "Intake")],
        ),
        ("SE-0023", "Start Event", [("Starts on", "A person or the API"), ("Start form", "Intake")]),
        (
            "UT-0002",
            "User Task",
            [
                ("Performer", "Role · Desk team, from the lane Desk"),
                ("Unit", str(unit)),
                ("Task template", "Intake"),
                ("Due in", "3 working days"),
                ("Initial values", "Priority: HIGH"),
            ],
        ),
        (
            "BE-0003",
            "Timer Boundary Event (Non Interrupting)",
            [("Attached to", "Check (UT-0002)"), ("When", "After 2 days")],
        ),
        (
            "GX-0004",
            "Exclusive Gateway",
            [("→ Register (ST-0005)", "amount > 10"), ("→ Tell (ST-0006)", "otherwise")],
        ),
        ("EE-0013", "End Event", []),
        (
            "ST-0005",
            "Service Task · HTTP call",
            [
                ("Connector", "CRM"),
                ("Method", "POST"),
                ("Path", "/cases"),
                ("Request body", "amount, status"),  # the names it sends, never their values
                ("Result variable", "case"),
            ],
        ),
        (
            "ST-0006",
            "Service Task · Notify",
            [("Recipient", person_label(owner)), ("Title", "Request {business_key} received")],
        ),
        (
            "SD-0007",
            "Send Task",
            [
                ("Target process", "PAY — PAY handling"),
                ("Message", "Request received"),
                ("Parameters", "order"),
            ],
        ),
        (
            "IC-0008",
            "Conditional Intermediate Catch Event",
            [("Event", "Task · Status becomes · Completed"), ("Record", "case")],
        ),
        ("IC-0009", "Timer Intermediate Catch Event", [("When", "Every 1 month, 12 times")]),
        (
            "CA-0014",
            "Call Activity",
            [
                ("Calls", "Task template · Intake"),
                ("Performer", "Starter, from the lane Front"),
                ("Unit", str(unit)),
            ],
        ),
    ]
    assert rows[2]["name"] == "Check"


@pytest.mark.django_db
def test_the_run_summary_follows_the_flow_whatever_the_codes_say():
    """Change element recodes an element on save, so codes need not follow the flow: the rows go breadth-first
    from the starts, a subprocess's steps and then an activity's boundary events right after it, and what no
    path reaches last, by code."""
    from governance.services.bpms_summary import describe

    inner = chain(("startEvent", "SE-0002"), ("task", "T-0001"), ("endEvent", "EE-0003"))
    body = (
        element("startEvent", "SE-0010")
        + element("subProcess", "SP-0020", inner)
        + element("userTask", "UT-0005", govtic__performer="starter")
        + element("boundaryEvent", "BE-0006", TIMER.format("P2D"), attachedToRef="UT-0005")
        + element("endEvent", "EE-0004")
        + element("endEvent", "EE-0007")
        + element("task", "T-0099")  # reached by nothing, which approval refuses
        + flow("SF-0011", "SE-0010", "SP-0020")
        + flow("SF-0012", "SP-0020", "UT-0005")
        + flow("SF-0013", "UT-0005", "EE-0004")
        + flow("SF-0014", "BE-0006", "EE-0007")
    )
    graph, found = compiled(definitions(body), unit=None)
    assert [problem["element"] for problem in found] == ["T-0099"]
    assert [row["code"] for row in describe(graph, unit=None)] == [
        *("SE-0010", "SP-0020", "SE-0002", "T-0001", "EE-0003"),
        *("UT-0005", "BE-0006", "EE-0004", "EE-0007", "T-0099"),
    ]


@pytest.mark.django_db
def test_the_run_summary_names_a_task_template_that_no_longer_exists_by_its_id(actors, process):
    from governance.services.bpms_summary import describe
    from work.models import TaskTemplate

    owner, unit = actors[0], process.unit
    template = TaskTemplate.objects.create(name="Intake")
    ident = str(template.pk)
    steps = (
        element(
            "startEvent",
            "SE-0001",
            '<bpmn:conditionalEventDefinition id="CD_1" />',
            govtic__trigger="created",
            govtic__objectType="work.task",
            govtic__filter=ident,
        ),
        element("userTask", "UT-0002", govtic__performer="owner", govtic__template=ident),
        element("callActivity", "CA-0003", calledElement=f"task-template:{ident}"),
        service("createTask", title="Follow up", to="owner", template=ident),
        ("endEvent", "EE-0099"),
    )
    lane = (
        '<bpmn:laneSet id="LS-0091"><bpmn:lane id="LN-0090" govtic:performer="owner">'
        "<bpmn:flowNodeRef>CA-0003</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    form = element("startEvent", "SE-0004", govtic__template=ident) + flow("SF-0005", "SE-0004", "EE-0099")
    graph = compile_model(definitions(lane + chain(*steps) + form), unit=unit, owner=owner)
    template.delete()  # removed after the model was approved
    rows = {row["code"]: dict(row["settings"]) for row in describe(graph, unit=unit)}
    # Each row says which template, never a start that reads as taking every task or a step with no form.
    assert [rows[code]["Task template"] for code in ("SE-0001", "UT-0002", "ST-0020")] == [ident] * 3
    assert rows["CA-0003"]["Calls"] == f"Task template · {ident}"
    assert rows["SE-0004"]["Start form"] == ident


@pytest.mark.parametrize(
    ("text", "working", "words"),
    [
        ("P3D", True, "3 working days"),
        ("P1D", False, "1 day"),
        ("P1Y2M10D", False, "1 year, 2 months, 10 days"),
        ("PT1H30M", False, "1 hour, 30 minutes"),
        ("P2W", True, "2 weeks"),
        ("{deadline}", True, "{deadline}"),  # a value, worked out when the task is created
        ("=days(record.due_date, 3)", False, "=days(record.due_date, 3)"),
    ],
)
def test_a_duration_is_said_in_words(text, working, words):
    from governance.services.bpms_summary import duration_text

    assert duration_text(text, working) == words


def declared(*responsibilities, body=None):
    """``simple``'s process (or ``body``) declaring the (key, name, default) ``responsibilities``."""
    entries = "".join(
        "<govtic:responsibility"
        + "".join(
            f" {attr}={quoteattr(value)}"
            for attr, value in zip(("key", "name", "default"), item, strict=False)
            if value is not None
        )
        + " />"
        for item in responsibilities
    )
    body = body or chain(
        ("startEvent", "SE-0001"),
        ("userTask", "UT-0002", {"govtic__performer": "starter", "name": "Review"}),
        ("endEvent", "EE-0099"),
    )
    return definitions(f"<bpmn:extensionElements>{entries}</bpmn:extensionElements>{body}")


@pytest.mark.django_db
def test_a_process_declares_the_responsibilities_set_when_starting(unit):
    from core.models import AccessRole, Capability, Role
    from governance.services.bpms_summary import describe

    desk = AccessRole.objects.create(code="DESK", name="Desk")
    desk.capabilities.add(*Capability.objects.filter(code__in=TASK_WORK))
    reader = AccessRole.objects.get(code=Role.VIEWER)
    bound = chain(
        ("startEvent", "SE-0001"),
        ("userTask", "UT-0002", {"govtic__performer": "binding:executor", "name": "Do"}),
        ("endEvent", "EE-0099"),
    )
    graph = compile_model(
        declared(("executor", "Executor", f"role:{desk.id}"), ("checker", "Checker", None), body=bound),
        unit=unit,
    )
    assert graph["responsibilities"] == [
        {"key": "executor", "name": "Executor", "default": f"role:{desk.id}"},
        {"key": "checker", "name": "Checker", "default": None},
    ]
    assert graph["nodes"]["UT-0002"]["task"]["performer"] == "binding:executor"
    rows = {row["code"]: dict(row["settings"]) for row in describe(graph, unit=unit)}
    assert rows["UT-0002"]["Performer"] == "Set when starting: Executor"
    assert compile_model(simple(), unit=None)["responsibilities"] == []
    # A lane's binding too.
    lane = (
        '<bpmn:laneSet id="LS-0005"><bpmn:lane id="LN-0006" govtic:performer="binding:checker">'
        "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
    )
    laned = lane + chain(("startEvent", "SE-0001"), ("userTask", "UT-0002"), ("endEvent", "EE-0099"))
    assert compile_model(declared(("checker", "Checker", None), body=laned), unit=unit)
    assert errors(definitions(laned), unit) == ["LN-0006: The process declares no responsibility “checker”."]
    assert errors(definitions(bound), unit) == [
        "Do (UT-0002): The process declares no responsibility “executor”."
    ]
    for item, problem in (
        (
            ("Executor", "Executor", None),
            "Write the responsibility key “Executor” in lowercase letters, digits and underscores, starting with a letter.",
        ),
        (
            ("1st", "First", None),
            "Write the responsibility key “1st” in lowercase letters, digits and underscores, starting with a letter.",
        ),
        (("executor", None, None), "Name the responsibility “executor”."),
        (
            ("executor", "Executor", "starter"),
            "The default of the responsibility “executor” is a role or a capability.",
        ),
        (
            ("executor", "Executor", "user:1"),
            "The default of the responsibility “executor” is a role or a capability.",
        ),
        (("executor", "Executor", "role:not-a-uuid"), "No active access role has this id."),
        (
            ("executor", "Executor", f"role:{reader.id}"),
            f"The role {reader.display_name} cannot carry out tasks: choose a role that can.",
        ),
    ):
        assert errors(declared(item), unit) == [f"P-0001: {problem}"]
    twice = declared(("executor", "Executor", None), ("executor", "Doer", None))
    assert errors(twice, unit) == ["P-0001: Use each responsibility key once: “executor”."]


@pytest.mark.django_db
def test_separation_decision_and_evidence_of_a_task():
    from governance.services.bpms_summary import describe
    from work.models import TaskFieldDefinition, TaskTemplate

    template = TaskTemplate.objects.create(name="Review")
    TaskFieldDefinition.objects.create(
        template=template, key="verdict", label="Verdict", field_type="CHOICE", options="Yes\nNo"
    )
    TaskFieldDefinition.objects.create(template=template, key="note", label="Note")
    TaskFieldDefinition.objects.create(
        template=template, key="old", label="Old", field_type="CHOICE", active=False
    )

    def model(**attributes):
        return definitions(
            chain(
                ("startEvent", "SE-0001"),
                ("userTask", "UT-0002", {"govtic__performer": "starter", "name": "Prepare"}),
                ("manualTask", "MT-0003", {"govtic__performer": "starter", "name": "Sign"}),
                element(
                    "userTask",
                    "UT-0004",
                    name="Approve",
                    govtic__performer="owner",
                    govtic__template=template.pk,
                    **attributes,
                ),
                service("set", n="1"),
                ("endEvent", "EE-0099"),
            )
        )

    graph = compile_model(
        model(
            govtic__separateFrom=" UT-0002, MT-0003 ",
            govtic__decision="verdict",
            govtic__evidenceRequired="true",
        ),
        unit=None,
    )
    nodes = graph["nodes"]
    settings = dict(next(row for row in describe(graph, unit=None) if row["code"] == "UT-0004")["settings"])
    assert (settings["Separation"], settings["Decision field"], settings["Evidence"]) == (
        "Must be someone other than who performed Prepare (UT-0002), Sign (MT-0003)",
        "Verdict",
        "Required",
    )
    assert (
        nodes["UT-0004"]["separate_from"],
        nodes["UT-0004"]["decision"],
        nodes["UT-0004"]["evidence_required"],
    ) == (
        ["UT-0002", "MT-0003"],
        "verdict",
        True,
    )
    assert (
        nodes["UT-0002"]["separate_from"],
        nodes["UT-0002"]["decision"],
        nodes["UT-0002"]["evidence_required"],
    ) == ([], None, False)
    assert (
        compile_model(model(govtic__evidenceRequired="false"), unit=None)["nodes"]["UT-0004"][
            "evidence_required"
        ]
        is False
    )
    label = "Approve (UT-0004): "
    for attributes, problem in (
        ({"govtic__separateFrom": "UT-0004"}, "A task can't be separated from itself."),
        ({"govtic__separateFrom": "UT-0009"}, "“UT-0009” is not a user or manual task of this process."),
        ({"govtic__separateFrom": "ST-0020"}, "“ST-0020” is not a user or manual task of this process."),
        (
            {"govtic__decision": "note"},
            "The decision field “note” is not an active choice field of the template.",
        ),
        (
            {"govtic__decision": "old"},
            "The decision field “old” is not an active choice field of the template.",
        ),
        (
            {"govtic__decision": "nothing"},
            "The decision field “nothing” is not an active choice field of the template.",
        ),
        ({"govtic__evidenceRequired": "yes"}, "Set evidence required to true or false."),
    ):
        assert errors(model(**attributes)) == [label + problem]
    untemplated = simple(
        ("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__decision": "verdict"})
    )
    assert errors(untemplated) == [
        "UT-0002: A decision field needs a task template: choose one or remove it."
    ]


def test_project_problems_name_what_cannot_run_in_a_project():
    from governance.services.bpms_compile import project_problems

    assert project_problems(compile_model(simple(), unit=None)) == []
    graph = compile_model(started_by(TASK_START, service("updateRecord", action="done")), unit=None)
    # Calls and created tasks stay in the project; a record update needs a record a project instance lacks.
    assert project_problems(graph) == [
        "ST-0020: Update record needs a record the instance is about; a project instance has none.",
        "The process can run in a project only with a start by a person or on a project event.",
    ]
    create = simple(
        element(
            "serviceTask",
            "ST-0020",
            '<bpmn:extensionElements><govtic:param name="title" value="T" /><govtic:param name="to" value="owner" /></bpmn:extensionElements>',
            name="Follow up",
            govtic__action="createTask",
        )
    )
    assert project_problems(compile_model(create, unit=None)) == []
    graph = compile_model(simple(service("notify", to="starter", title="Hi")), unit=None)
    assert project_problems(graph) == []
    graph = {
        "nodes": {"CA-0002": {"kind": "callActivity", "name": "Pay", "action": None, "event": None}},
        "starts": ["SE-0001"],
    }
    graph["nodes"]["SE-0001"] = {"kind": "startEvent", "name": "", "action": None, "event": None}
    assert project_problems(graph) == []
    timed = definitions(chain(element("startEvent", "SE-0001", TIMER.format("P1D")), ("endEvent", "EE-0099")))
    assert project_problems(compile_model(timed, unit=None)) == [
        "The process can run in a project only with a start by a person or on a project event."
    ]


@pytest.mark.parametrize(
    ("duration", "expected"), [("1", 1), ("5", 5), (" 12 ", 12), ("3650", 3650), (None, None)]
)
def test_a_task_takes_a_planned_duration_in_working_days(duration, expected):
    attributes = {"govtic__performer": "starter"} | ({"govtic__duration": duration} if duration else {})
    graph = compile_model(simple(("manualTask", "MT-0002", attributes)), unit=None)
    assert graph["nodes"]["MT-0002"]["duration"] == expected
    assert graph["nodes"]["SE-0001"]["duration"] is None


@pytest.mark.parametrize("duration", ["-1", "2.5", "P3D", "five", "²"])
def test_a_planned_duration_that_is_not_a_whole_number_of_days_is_refused(duration):
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__duration": duration}))
    assert errors(xml) == ["UT-0002: Enter the planned duration as a whole number of working days."]


@pytest.mark.parametrize("duration", ["0", "3651"])
def test_a_planned_duration_outside_bounds_is_refused(duration):
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "starter", "govtic__duration": duration}))
    assert errors(xml) == ["UT-0002: Enter the planned duration between 1 and 3,650 working days."]


def test_safety_margin_bounds_are_enforced():
    base = definitions(chain(("startEvent", "SE-0001"), ("endEvent", "EE-0099")))

    def with_margin(value):
        return base.replace('isExecutable="true"', f'isExecutable="true" govtic:safetyMargin="{value}"', 1)

    assert compile_model(with_margin("3650"), unit=None)["margin"] == 3650
    assert compile_model(with_margin("0"), unit=None)["margin"] == 0
    assert errors(with_margin("3651")) == [
        "P-0001: Enter the safety margin between 0 and 3,650 working days."
    ]


def test_the_summary_says_the_planned_duration():
    from governance.services.bpms_summary import describe

    graph = compile_model(
        simple(("manualTask", "MT-0002", {"govtic__performer": "starter", "govtic__duration": "5"})),
        unit=None,
    )
    settings = {row["code"]: row["settings"] for row in describe(graph, unit=None)}["MT-0002"]
    assert ("Planned duration", "5 working days") in settings


STEP = {"govtic__performer": "starter"}


def test_a_list_of_steps_is_in_the_steps_profile():
    from governance.services.bpms_compile import profile

    body = (
        element("startEvent", "SE-0001")
        + element("userTask", "UT-0002", name="Draft", **STEP)
        + element("parallelGateway", "GP-0003")
        + element("manualTask", "MT-0004", name="Sign", **STEP, govtic__duration="2")
        + element("userTask", "UT-0005", name="Publish", **STEP)
        + element("parallelGateway", "GP-0006")
        + element("endEvent", "EE-0007")
        + flow("SF-1", "SE-0001", "UT-0002")
        + flow("SF-2", "UT-0002", "GP-0003")
        + flow("SF-3", "GP-0003", "MT-0004")
        + flow("SF-4", "GP-0003", "UT-0005")
        + flow("SF-5", "MT-0004", "GP-0006")
        + flow("SF-6", "UT-0005", "GP-0006")
        + flow("SF-7", "GP-0006", "EE-0007")
    )
    assert profile(compile_model(definitions(body), unit=None)) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("xml", "expected"),
    [
        (
            simple(
                ("userTask", "UT-0002", STEP),
                element("exclusiveGateway", "GX-0007", name="Approved?"),
                ("userTask", "UT-0003", STEP),
            ),
            ["Uses Exclusive Gateway Approved? (GX-0007)."],
        ),
        (simple(("serviceTask", "ST-0002", {"govtic__action": "set"})), ["Uses Service Task ST-0002."]),
        (
            simple(element("intermediateCatchEvent", "IC-0002", TIMER.format("P1D"))),
            ["Uses Timer Intermediate Catch Event IC-0002."],
        ),
        (
            definitions(
                chain(element("startEvent", "SE-0001", TIMER.format("P1D")), ("endEvent", "EE-0099"))
            ),
            ["Uses Timer Start Event SE-0001."],
        ),
        (
            definitions(chain(("startEvent", "SE-0001", {"govtic__template": "1"}), ("endEvent", "EE-0099"))),
            ["Uses a start form on SE-0001."],
        ),
        (
            definitions(
                element("startEvent", "SE-0001")
                + element("startEvent", "SE-0002")
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "EE-0099")
                + flow("SF-2", "SE-0002", "EE-0099")
            ),
            [
                "A list of steps has exactly one start event and one end event.",
                "EE-0099 is reached by several flows without a gateway.",
            ],
        ),
        (
            definitions(
                element("startEvent", "SE-0001")
                + element("parallelGateway", "GP-0002")
                + element("endEvent", "EE-0098")
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "GP-0002")
                + flow("SF-2", "GP-0002", "EE-0098")
                + flow("SF-3", "GP-0002", "EE-0099")
            ),
            ["A list of steps has exactly one start event and one end event."],
        ),
        (
            definitions(
                element("startEvent", "SE-0001")
                + element("userTask", "UT-0002", **STEP)
                + element("userTask", "UT-0003", **STEP)
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "UT-0002")
                + flow("SF-2", "UT-0002", "UT-0003")
                + flow("SF-3", "UT-0002", "EE-0099", "amount &gt; 1")
                + flow("SF-4", "UT-0003", "EE-0099")
            ),
            [
                "UT-0002 leads to several flows without a gateway.",
                "EE-0099 is reached by several flows without a gateway.",
                "Uses a condition on SF-3.",
            ],
        ),
        (
            definitions(
                '<bpmn:laneSet id="LS-0010"><bpmn:lane id="LN-0011" name="Desk">'
                "<bpmn:flowNodeRef>UT-0002</bpmn:flowNodeRef></bpmn:lane></bpmn:laneSet>"
                + chain(("startEvent", "SE-0001"), ("userTask", "UT-0002", STEP), ("endEvent", "EE-0099"))
            ),
            ["Uses Lane Desk (LN-0011)."],
        ),
        (
            definitions(
                element("startEvent", "SE-0001")
                + element("userTask", "UT-0002", **STEP)
                + element("userTask", "UT-0003", **STEP)
                + element("parallelGateway", "GP-0004")
                + element("userTask", "UT-0005", **STEP)
                + element("userTask", "UT-0006", **STEP)
                + element("parallelGateway", "GP-0007")
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "UT-0002")
                + flow("SF-2", "SE-0001", "UT-0003")
                + flow("SF-3", "UT-0002", "GP-0004")
                + flow("SF-4", "UT-0003", "GP-0004")
                + flow("SF-5", "GP-0004", "UT-0005")
                + flow("SF-6", "GP-0004", "UT-0006")
                + flow("SF-7", "UT-0005", "GP-0007")
                + flow("SF-8", "UT-0006", "GP-0007")
                + flow("SF-9", "GP-0007", "EE-0099")
            ),
            ["SE-0001 leads to several flows without a gateway.", "GP-0004 both joins and splits the flow."],
        ),
        (
            definitions(
                element("startEvent", "SE-0001")
                + element("parallelGateway", "GP-0002")
                + element("userTask", "UT-0003", name="Fix", **STEP)
                + element("parallelGateway", "GP-0004")
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "GP-0002")
                + flow("SF-2", "GP-0002", "UT-0003")
                + flow("SF-3", "UT-0003", "GP-0004")
                + flow("SF-4", "GP-0004", "GP-0002")
                + flow("SF-5", "GP-0004", "EE-0099")
            ),
            ["The flow loops back to GP-0002."],
        ),
        (  # a plain merge: written back as steps, it would wait for both
            definitions(
                element("startEvent", "SE-0001")
                + element("parallelGateway", "GP-0002")
                + element("userTask", "UT-0003", **STEP)
                + element("userTask", "UT-0004", **STEP)
                + element("userTask", "UT-0005", name="Merge", **STEP)
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "GP-0002")
                + flow("SF-2", "GP-0002", "UT-0003")
                + flow("SF-3", "GP-0002", "UT-0004")
                + flow("SF-4", "UT-0003", "UT-0005")
                + flow("SF-5", "UT-0004", "UT-0005")
                + flow("SF-6", "UT-0005", "EE-0099")
            ),
            ["Merge (UT-0005) is reached by several flows without a gateway."],
        ),
        (  # a plain split, and the plain merge into the end
            definitions(
                element("startEvent", "SE-0001")
                + element("userTask", "UT-0002", **STEP)
                + element("userTask", "UT-0003", **STEP)
                + element("userTask", "UT-0004", **STEP)
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "UT-0002")
                + flow("SF-2", "UT-0002", "UT-0003")
                + flow("SF-3", "UT-0002", "UT-0004")
                + flow("SF-4", "UT-0003", "EE-0099")
                + flow("SF-5", "UT-0004", "EE-0099")
            ),
            [
                "UT-0002 leads to several flows without a gateway.",
                "EE-0099 is reached by several flows without a gateway.",
            ],
        ),
        (  # only the top level counts its start and end events
            definitions(
                element("startEvent", "SE-0001")
                + element(
                    "subProcess",
                    "SP-0002",
                    element("startEvent", "SE-0011")
                    + element("endEvent", "EE-0012")
                    + flow("SF-9", "SE-0011", "EE-0012"),
                )
                + element("endEvent", "EE-0099")
                + flow("SF-1", "SE-0001", "SP-0002")
                + flow("SF-2", "SP-0002", "EE-0099")
            ),
            ["Uses Subprocess SP-0002."],
        ),
    ],
)
def test_the_steps_profile_names_what_a_list_of_steps_cannot_hold(xml, expected):
    from governance.services.bpms_compile import profile

    assert profile(compiled(xml, unit=None)[0]) == expected


def test_topology_and_identifier_hardening_rejects_broken_models():
    # Empty process (no top-level start event)
    assert any(
        "at least one start event" in msg for msg in errors(definitions(element("endEvent", "EE-0099")))
    )

    # Missing/blank element id
    blank_id = definitions('<bpmn:startEvent id=" " /><bpmn:endEvent id="EE-0099" />')
    assert any("Every BPMN element must have an id." in msg for msg in errors(blank_id))

    # Duplicate element id
    dup_id = definitions(
        element("startEvent", "SE-0001") + element("endEvent", "SE-0001") + flow("SF-1", "SE-0001", "SE-0001")
    )
    assert any("Use each element id once." in msg for msg in errors(dup_id))

    # Dangling sequence flow endpoints
    dangling = definitions(
        element("startEvent", "SE-0001") + element("endEvent", "EE-0099") + flow("SF-1", "SE-0001", "MISSING")
    )
    assert any("Connect this flow to two elements of the process." in msg for msg in errors(dangling))

    # Cross-subprocess-scope sequence flow
    cross_scope = definitions(
        element("startEvent", "SE-0001")
        + element(
            "subProcess",
            "SP-0002",
            element("startEvent", "SE-0011")
            + element("endEvent", "EE-0012")
            + flow("SF-9", "SE-0011", "EE-0012"),
        )
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "SP-0002")
        + flow("SF-2", "SP-0002", "EE-0099")
        + flow("SF-3", "SE-0001", "EE-0012")
    )
    assert any("cannot cross a subprocess boundary" in msg for msg in errors(cross_scope))

    # Incoming flow on startEvent and outgoing flow on endEvent
    bad_ends = definitions(
        element("startEvent", "SE-0001")
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "EE-0099")
        + flow("SF-2", "EE-0099", "SE-0001")
    )
    found = errors(bad_ends)
    assert any("A start or boundary event takes no incoming flow." in msg for msg in found)
    assert any("An end event takes no outgoing flow." in msg for msg in found)

    # Event-based gateway with zero outgoing flows
    empty_ebg = definitions(
        element("startEvent", "SE-0001")
        + element("eventBasedGateway", "GE-0002")
        + flow("SF-1", "SE-0001", "GE-0002")
    )
    assert any("at least one event or receive task" in msg for msg in errors(empty_ebg))

    # Duplicate top-level message start names
    msg_def = '<bpmn:messageEventDefinition id="MED_1" messageRef="M_1" />'
    msg_def2 = '<bpmn:messageEventDefinition id="MED_2" messageRef="M_2" />'
    dup_msg = definitions(
        element("startEvent", "SE-0001", msg_def)
        + element("startEvent", "SE-0002", msg_def2)
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "EE-0099")
        + flow("SF-2", "SE-0002", "EE-0099"),
        root='<bpmn:message id="M_1" name="order.created" /><bpmn:message id="M_2" name="order.created" />',
    )
    assert any("different message name" in msg for msg in errors(dup_msg))

    # Invalid variable names in set task (leading underscore / not an identifier)
    for bad in ("_secret", "bad-name"):
        bad_var = simple(
            element(
                "serviceTask",
                "ST-0002",
                f'<bpmn:extensionElements><govtic:param name="{bad}" value="1" /></bpmn:extensionElements>',
                govtic__action="set",
            )
        )
        assert any("does not start with a digit or underscore" in msg for msg in errors(bad_var)), bad
