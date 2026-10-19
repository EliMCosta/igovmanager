import pytest
from defusedxml.ElementTree import fromstring
from django.core.exceptions import ValidationError

from core.models import AccessRole
from governance.services import bpm, bpmn_ids
from governance.services.bpm_steps import steps_from_xml, xml_from_steps
from governance.services.bpms_compile import compile_model, problems, profile
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpmn import definitions, element, flow

actors = _fixture_actors

DI = "{http://www.omg.org/spec/BPMN/20100524/DI}"


def step(code, predecessors=(), **fields):
    return {
        "code": code,
        "name": fields.pop("name", code),
        "performer": "starter",
        "unit": "",
        "duration": None,
        "due_in": "",
        "template": "",
        "presets": {},
        "predecessors": list(predecessors),
        "description": "",
        "decision": "",
        "separate_from": [],
        "evidence_required": False,
        "manual": False,
        "legacy_code": "",
    } | fields


def generate(steps, responsibilities=()):
    return xml_from_steps(steps, list(responsibilities), process_code="PRC", name="Purchase")


def read(xml):
    steps, responsibilities, issues, _frame = steps_from_xml(xml)
    assert issues == []
    return steps, responsibilities


def edges(graph):
    """{(task, task)} of the graph, through its gateways: what the steps depend on."""
    nodes, flows = graph["nodes"], graph["flows"]

    def after(ident):
        found = set()
        for flow_id in nodes[ident]["out"]:
            target = flows[flow_id]["dst"]
            kind = nodes[target]["kind"]
            found |= after(target) if kind == "parallelGateway" else {target if kind != "endEvent" else "end"}
        return found

    return {
        (ident, target)
        for ident, node in nodes.items()
        for target in after(ident)
        if node["kind"] != "parallelGateway"
    }


LINEAR = [step("UT-0002", name="Draft", duration=3), step("MT-0003", ["UT-0002"], name="Sign", manual=True)]
FORK = [
    step("UT-0002", name="Draft"),
    step("UT-0003", ["UT-0002"], name="Legal review", due_in="P2D"),
    step("UT-0004", ["UT-0002"], name="Budget review", duration=0, evidence_required=True),
    step(
        "UT-0005", ["UT-0003", "UT-0004"], name="Approve", separate_from=["UT-0002"], description="Check both"
    ),
]
ENDS = [step("UT-0002"), step("UT-0003"), step("UT-0004", ["UT-0002"]), step("UT-0005", ["UT-0002"])]


@pytest.mark.parametrize("steps", [LINEAR, FORK, ENDS], ids=["linear", "fork-join", "several-ends"])
def test_generated_model_is_a_valid_list_of_steps_that_reads_back_the_same(steps):
    xml = generate(steps)
    bpm.parse_xml(xml, complete=True)
    graph = compile_model(xml, unit=None)
    assert profile(graph) == []
    assert read(xml) == (steps, [])
    assert generate(steps) == xml  # deterministic


def test_fork_and_join_use_parallel_gateways_named_after_their_ends():
    graph = compile_model(generate(FORK), unit=None)
    gateways = {ident for ident, node in graph["nodes"].items() if node["kind"] == "parallelGateway"}
    assert gateways == {"split_UT-0002", "join_UT-0005"}
    assert edges(graph) == {
        ("Start_1", "UT-0002"),
        ("UT-0002", "UT-0003"),
        ("UT-0002", "UT-0004"),
        ("UT-0003", "UT-0005"),
        ("UT-0004", "UT-0005"),
        ("UT-0005", "end"),
    }
    assert graph["nodes"]["UT-0004"]["duration"] == 0
    assert graph["nodes"]["UT-0005"]["separate_from"] == ["UT-0002"]


def test_several_starting_and_final_steps_split_from_the_start_and_join_into_the_end():
    graph = compile_model(generate(ENDS), unit=None)
    gateways = {ident for ident, node in graph["nodes"].items() if node["kind"] == "parallelGateway"}
    assert gateways == {"split_Start_1", "split_UT-0002", "join_End_1"}
    assert {(a, b) for a, b in edges(graph) if b == "end"} == {
        ("UT-0003", "end"),
        ("UT-0004", "end"),
        ("UT-0005", "end"),
    }


def test_columns_follow_the_longest_path_and_rows_the_order_within_it():
    root = fromstring(generate(FORK))
    bounds = {
        shape.get("bpmnElement"): shape.find("{http://www.omg.org/spec/DD/20100524/DC}Bounds")
        for shape in root.iter(f"{DI}BPMNShape")
    }
    left = {ident: int(b.get("x")) + int(b.get("width")) // 2 for ident, b in bounds.items()}
    middle = {ident: int(b.get("y")) + int(b.get("height")) // 2 for ident, b in bounds.items()}
    # start, Draft, split, the two reviews, join, Approve, end: one column each.
    assert [
        left[i]
        for i in ("Start_1", "UT-0002", "split_UT-0002", "UT-0003", "join_UT-0005", "UT-0005", "End_1")
    ] == [
        200,
        380,
        560,
        740,
        920,
        1100,
        1280,
    ]
    assert left["UT-0004"] == left["UT-0003"] and middle["UT-0004"] - middle["UT-0003"] == 120
    for edge in root.iter(f"{DI}BPMNEdge"):  # orthogonal
        points = [(int(p.get("x")), int(p.get("y"))) for p in edge]
        assert all(a[0] == b[0] or a[1] == b[1] for a, b in zip(points, points[1:], strict=False))


def test_new_steps_get_temporary_ids_and_their_details_are_written():
    steps = [
        step(
            "",
            name="Collect",
            presets={"priority": "HIGH"},
            template="",
            due_in="P1D",
            performer="binding:clerk",
        ),
        step("", name="Check", duration=5, decision="", performer="owner"),
    ]
    responsibilities = [{"key": "clerk", "name": "Clerk", "default": None}]
    xml = generate(steps, responsibilities)
    read_steps, read_responsibilities = steps_from_xml(xml)[:2]
    assert [s["code"] for s in read_steps] == ["Step_1", "Step_2"]
    assert read_responsibilities == responsibilities
    assert [s["performer"] for s in read_steps] == ["binding:clerk", "owner"]
    assert read_steps[0]["presets"] == {"priority": "HIGH"}
    # A new step without predecessors starts the process: both run in parallel.
    assert [s["predecessors"] for s in read_steps] == [[], []]


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([step("UT-0002", ["UT-0009"])], "Step UT-0002 depends on unknown step UT-0009."),
        ([step("UT-0002", ["UT-0002"])], "Step UT-0002 cannot depend on itself."),
        (
            [step("UT-0002", ["UT-0003"]), step("UT-0003", ["UT-0002"])],
            "The steps UT-0002, UT-0003 form a dependency cycle.",
        ),
        ([step("UT-0002"), step("UT-0002")], "Step code UT-0002 is repeated."),
        ([], "A flow needs at least one step."),
    ],
)
def test_predecessors_that_cannot_run_are_refused(steps, message):
    with pytest.raises(ValidationError) as caught:
        generate(steps)
    assert caught.value.messages == [message]


def test_a_model_in_the_profile_converts_to_steps_and_back_to_the_same_graph():
    body = (
        element("startEvent", "SE-0001", name="Requested")
        + element(
            "userTask",
            "UT-0002",
            "<bpmn:documentation>Write it</bpmn:documentation>",
            name="Draft",
            govtic__performer="starter",
            govtic__duration="2",
        )
        + element("parallelGateway", "GP-0003")
        + element("manualTask", "MT-0004", name="Sign", govtic__performer="owner")
        + element(
            "userTask", "UT-0005", name="Publish", govtic__performer="starter", govtic__separateFrom="UT-0002"
        )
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
    original = compile_model(definitions(body), unit=None)
    steps, responsibilities = read(definitions(body))
    assert [s["code"] for s in steps] == ["UT-0002", "MT-0004", "UT-0005"]  # no DI: ties by id
    assert steps[0]["description"] == "Write it" and steps[0]["duration"] == 2
    again = compile_model(generate(steps, responsibilities), unit=None)
    tasks = {"userTask", "manualTask"}

    def same(graph):
        keep = ("kind", "name", "doc", "task", "separate_from", "decision", "evidence_required", "duration")
        return {i: {k: n[k] for k in keep} for i, n in graph["nodes"].items() if n["kind"] in tasks}

    assert same(again) == same(original)
    assert {e for e in edges(again) if e[0] in same(again)} == {
        e for e in edges(original) if e[0] in same(original)
    }


def test_a_model_outside_the_profile_reads_its_steps_with_the_reasons():
    body = (
        element("startEvent", "SE-0001")
        + element("userTask", "UT-0002", name="Draft", govtic__performer="starter")
        + element("exclusiveGateway", "GX-0007")
        + element("endEvent", "EE-0099")
        + flow("SF-1", "SE-0001", "UT-0002")
        + flow("SF-2", "UT-0002", "GX-0007")
        + flow("SF-3", "GX-0007", "EE-0099")
    )
    steps, _responsibilities, issues, _frame = steps_from_xml(definitions(body))
    assert [s["code"] for s in steps] == ["UT-0002"]
    assert issues == ["Uses Exclusive Gateway GX-0007."]


def test_steps_are_ordered_by_dependency_then_by_their_place_in_the_diagram():
    xml = generate(
        [step("UT-0009", name="Upper"), step("UT-0002", name="Lower"), step("UT-0003", ["UT-0002"])]
    )
    assert [s["code"] for s in read(xml)[0]] == ["UT-0009", "UT-0002", "UT-0003"]


def test_a_migrated_step_keeps_its_flow_template_code_through_compile_read_and_coding():
    xml = generate([step("", name="Consult", legacy_code="Step_2"), step("", ["Step_1"], legacy_code="7")])
    assert [
        n.get("legacy_code")
        for n in compile_model(xml, unit=None)["nodes"].values()
        if n["kind"] == "userTask"
    ] == ["Step_2", "7"]
    coded = bpmn_ids.assign(xml, counter=10, known=set())[0]  # a code like a temporary id is not an id
    assert [s["legacy_code"] for s in read(coded)[0]] == ["Step_2", "7"]


def test_saving_codes_the_temporary_ids_and_keeps_the_profile():
    xml = generate([step(""), step("UT-0002", ["Step_1"]), step("UT-0003", ["Step_1"])])
    coded = bpmn_ids.assign(xml, counter=10, known=set())[0]
    assert "Step_1" not in coded and "join_" not in coded and "split_" not in coded
    assert profile(compile_model(coded, unit=None)) == []
    first, *others = read(coded)[0]
    assert first["code"].startswith("UT-") and [s["predecessors"] for s in others] == [[first["code"]]] * 2


@pytest.mark.django_db
def test_generated_model_compiles_with_a_unit_and_people_who_carry_out_tasks(actors, unit):
    role = AccessRole.objects.get(code="BPM_TEST")
    steps = [
        step("UT-0002", performer=f"user:{actors[0].pk}", unit=str(unit.pk), duration=2),
        step("UT-0003", ["UT-0002"], performer=f"role:{role.id}"),
    ]
    xml = generate(steps, [{"key": "clerk", "name": "Clerk", "default": f"role:{role.id}"}])
    assert problems(xml, unit=unit) == []
    assert read(xml) == (steps, [{"key": "clerk", "name": "Clerk", "default": f"role:{role.id}"}])


def saved(xml, counter=1, known=frozenset()):
    """The model as the server saves it: (xml, counter, id map)."""
    return bpmn_ids.assign(xml, counter=counter, known=set(known))


def again(xml, steps=None):
    """The steps of a saved model written back with its frame, as the steps editor saves them."""
    read_steps, responsibilities, _issues, frame = steps_from_xml(xml)
    process = compile_model(xml, unit=None)["process"]
    return xml_from_steps(
        read_steps if steps is None else steps,
        responsibilities,
        process_code=process,
        name="Purchase",
        frame=frame,
    )


@pytest.mark.parametrize("steps", [LINEAR, FORK, ENDS], ids=["linear", "fork-join", "several-ends"])
def test_saving_the_same_steps_again_recodes_nothing(steps):
    first, counter, _map = saved(generate(steps))
    frame = steps_from_xml(first)[3]
    assert frame["start"].startswith("SE-") and frame["end"].startswith("EE-")
    second = again(first)
    assert bpmn_ids.ids(second) == bpmn_ids.ids(first)
    assert saved(second, counter, bpmn_ids.ids(first))[1:] == (counter, {})


def test_frame_names_the_gateways_by_the_steps_they_split_from_or_join_into():
    first = saved(generate(FORK))[0]
    graph = compile_model(first, unit=None)
    frame = steps_from_xml(first)[3]
    gateways = {ident for ident, node in graph["nodes"].items() if node["kind"] == "parallelGateway"}
    assert {frame["split:UT-0002"], frame["join:UT-0005"]} == gateways
    assert {key for key in frame if not key.startswith("flow:")} == {
        "start",
        "end",
        "split:UT-0002",
        "join:UT-0005",
        "name:start",
        "name:end",
        "margin",  # the process's safety margin, none here
    }
    assert frame["margin"] == 0


def test_a_changed_list_keeps_the_ids_of_what_remains_and_gives_new_parts_temporary_ids():
    first, counter, _map = saved(generate(FORK))
    read_steps = steps_from_xml(first)[0]
    # Approve no longer waits for the budget review: the join goes, the rest stays.
    changed = [*read_steps[:3], read_steps[3] | {"predecessors": [read_steps[1]["code"]]}]
    second = again(first, changed)
    kept = bpmn_ids.ids(first) & bpmn_ids.ids(second)
    frame = steps_from_xml(first)[3]
    assert {frame["start"], frame["end"], frame["split:UT-0002"]} <= kept
    assert frame["join:UT-0005"] not in bpmn_ids.ids(second)
    _coded, _counter, id_map = saved(second, counter, bpmn_ids.ids(first))
    assert all(not bpmn_ids.CODE.match(old) for old in id_map)  # only the new parts are coded


def test_frame_ids_that_clash_with_temporary_ones_are_not_given_twice():
    xml = generate(FORK)  # never saved: its ids are the temporary ones
    frame = steps_from_xml(xml)[3]
    second = xml_from_steps(
        [*steps_from_xml(xml)[0], step("UT-0009", ["UT-0005"])], [], process_code="PRC", name="P", frame=frame
    )
    ids = [e.get("id") for e in fromstring(second).iter() if e.get("id")]
    assert len(ids) == len(set(ids))


def test_start_and_end_keep_their_names_and_new_ones_get_a_default():
    renamed = generate(LINEAR).replace('name="Start"', 'name="Requested"').replace('name="End"', 'name=""')
    names = {n["kind"]: n["name"] for n in compile_model(again(renamed), unit=None)["nodes"].values()}
    assert (names["startEvent"], names["endEvent"]) == ("Requested", "")
    names = {n["kind"]: n["name"] for n in compile_model(generate(LINEAR), unit=None)["nodes"].values()}
    assert (names["startEvent"], names["endEvent"]) == ("Start", "End")


def test_a_new_step_skips_the_temporary_ids_already_in_use():
    xml = generate([step("Step_2"), step(""), step("", ["Step_2"])])
    assert [s["code"] for s in read(xml)[0]] == ["Step_2", "Step_3", "Step_4"]
