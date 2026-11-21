"""Semantic catalog, independent workflow coverage and rendered BPMN parity."""

import ast
import json
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from governance import process_reference as reference
from tests.support.process_reference import REVIEWED, source_digest

NS = {"b": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
PROCESSES = [entry for entry in reference.entries().values() if entry["level"] == "PROCESS"]
DRAWINGS = [entry for entry in reference.entries().values() if entry["level"] in {"PROCESS", "ACTIVITY"}]
INVENTORY = json.loads((reference.ROOT / "coverage.json").read_text())


def element_id(node):
    prefix = (
        "Activity"
        if node["type"].endswith("Task")
        else "Gateway"
        if node["type"].endswith("Gateway")
        else "Event"
    )
    return node.get("element_id", f"{prefix}_{node['id']}")


def reachable(seeds, edges):
    seen = set(seeds)
    while True:
        expanded = seen | {b for a, b in edges if a in seen}
        if expanded == seen:
            return seen
        seen = expanded


def past_merges(flows, target):
    """Follow a flow through pure XOR merges, which join paths and never decide."""
    while True:
        merge = [f["target"] for f in flows if f["source"] == target and target.startswith("join_")]
        if len(merge) != 1:
            return target
        target = merge[0]


def rendered_past_merges(process, target):
    """The same for a rendered process: an exclusive gateway with one outgoing flow only merges."""
    while process.find(f"b:exclusiveGateway[@id='{target}']", NS) is not None:
        outgoing = [f for f in process.findall("b:sequenceFlow", NS) if f.get("sourceRef") == target]
        if len(outgoing) != 1:
            return target
        target = outgoing[0].get("targetRef")
    return target


def graph_of(key):
    """Resolve canonical task content like resolveCatalogGraph in process-diagram-builder.mjs."""
    entry = reference.get(key)
    for node in entry.get("nodes", []):
        if task_key := node.get("task_key"):
            task = reference.get(task_key)
            node.update(
                name=task["name"],
                actor=task["actor"],
                type=task["bpmn_type"],
                element_id=task["element_id"],
                documentation=task["instructions"],
            )
        elif entry["level"] == "PROCESS" and node["type"].endswith("Task"):
            activity = reference.get(f"{key}-{node['id']}")
            node.update(
                name=activity["name"], documentation=activity["description"], call_target=activity["key"]
            )
    return entry


def test_catalog_summaries_match_their_children():
    # Parent descriptions, sources and node names are stored, so hand edits must keep them in sync.
    rows = reference.entries()
    for row in rows.values():
        kids = reference.children(row["key"])
        if row["level"] == "TASK":
            assert row["description"] == row["instructions"], row["key"]
        elif row["level"] == "ACTIVITY":
            assert row["description"] == " ".join(task["instructions"] for task in kids), row["key"]
        if row["level"] in {"ACTIVITY", "PROCESS"}:
            assert row["sources"] == sorted({s for kid in kids for s in kid["sources"]}), row["key"]
        if row["level"] == "PROCESS":
            for node in row["nodes"]:
                if node["type"].endswith("Task"):
                    assert node["name"] == rows[f"{row['key']}-{node['id']}"]["name"], row["key"]


@pytest.mark.parametrize("entry", DRAWINGS, ids=lambda entry: entry["key"])
def test_diagram_and_classification_match_catalog(entry):
    graph = graph_of(entry["key"])
    nodes, flows = graph["nodes"], graph["flows"]
    process = ET.fromstring(reference.diagram(entry["key"])).find("b:process", NS)
    actors = {
        ref.text: lane.get("name")
        for lane in process.findall("b:laneSet/b:lane", NS)
        for ref in lane.findall("b:flowNodeRef", NS)
    }
    ids = {node["id"]: element_id(node) for node in nodes}
    assert len(ids) == len(nodes) == len(set(ids.values()))
    assert set(actors) == set(ids.values())
    for node in nodes:
        rendered = process.find(f"*[@id='{ids[node['id']]}']")
        assert rendered.tag == f"{{{NS['b']}}}" + (
            "callActivity" if node.get("call_target") else node["type"]
        )
        assert rendered.get("name", "") == node["name"]
        assert actors[rendered.get("id")] == node["actor"]
        assert (rendered.find("b:documentation", NS).text or "") == (
            node.get("documentation") or node["name"]
        )
        if target := node.get("call_target"):
            assert reference.get(target)["level"] == "ACTIVITY"
            assert rendered.get("calledElement") == f"Process_{target}"
            assert reference.diagram(target)
        labels = [f["label"] for f in flows if f["source"] == node["id"]]
        entering = sum(f["target"] == node["id"] for f in flows)
        if node["type"] == "exclusiveGateway" and len(labels) > 1:
            assert all(labels) and len(set(labels)) == len(labels) and entering == 1
        elif node["type"].endswith("Gateway") and node["type"] != "eventBasedGateway":
            # A merge joins exclusive paths explicitly: unnamed, at least two entries, one unlabelled exit.
            assert node["name"] == "" and entering > 1 and labels == [""], node["id"]
        else:
            assert entering <= 1, f"{node['id']} merges {entering} flows without a gateway"
    assert (
        sum(n["type"] == "startEvent" and not n.get("timer") and not n.get("event_kind") for n in nodes) <= 1
    )
    actual = Counter(
        (f.get("sourceRef"), f.get("targetRef"), f.get("name", ""))
        for f in process.findall("b:sequenceFlow", NS)
    )
    assert actual == Counter((ids[f["source"]], ids[f["target"]], f["label"]) for f in flows)
    edges = [(f["source"], f["target"]) for f in flows]
    starts = {n["id"] for n in nodes if n["type"] == "startEvent"}
    ends = {n["id"] for n in nodes if n["type"] == "endEvent"}
    assert set(ids) == reachable(starts, edges) == reachable(ends, [(b, a) for a, b in edges])
    children = reference.children(entry["key"])
    if entry["level"] == "PROCESS":
        assert {n["call_target"] for n in nodes if n.get("call_target")} == {a["key"] for a in children}
    else:
        assert {n["task_key"] for n in nodes if n.get("task_key")} == {t["key"] for t in children}
        assert entry["description"] == " ".join(t["instructions"] for t in children)
        for task in children:
            for field in (
                "instructions",
                "actor",
                "task_type",
                "trigger",
                "inputs",
                "outputs",
                "prerequisites",
                "completion_evidence",
                "destinations",
                "sources",
            ):
                assert task[field], (task["key"], field)
            assert task["task_type"] in {"human", "automated"}
            assert task["bpmn_type"] == ("serviceTask" if task["task_type"] == "automated" else "userTask")
    assert set(entry["sources"]) == {s for child in children for s in child["sources"]}


def test_independent_business_and_registry_coverage():
    from governance.services.grc_work import PENDING
    from work.adapters import _REGISTRY
    from work.flow_types import flow_types

    assert reference.catalog()["schema_version"] == 2
    assert reference.catalog()["version"] == "2.5.10"
    assert {r["workflow"] for r in INVENTORY["business_operations"]} == {p["key"] for p in PROCESSES}
    for operation in INVENTORY["business_operations"]:
        task = reference.get(operation["task"])
        assert reference.get(task["parent"])["parent"] == operation["workflow"]
        assert operation["implementation"] in task["sources"]
        source_digest(operation["implementation"])
    assert set(INVENTORY["flow_types"]) == set(flow_types())
    for code, registered in flow_types().items():
        assert registered.reference_process_key == INVENTORY["flow_types"][code]
    assert set(INVENTORY["task_adapters"]) == set(_REGISTRY)
    assert set(INVENTORY["pending_task_families"]) == set(PENDING)
    tree = ast.parse(Path("governance/services/responsibilities.py").read_text())
    families = {
        n.slice.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Subscript)
        and isinstance(n.value, ast.Name)
        and n.value.id == "records"
        and isinstance(n.slice, ast.Constant)
    }
    assert set(INVENTORY["responsibility_families"]) == families
    handlers = {}
    for app in ("core", "work", "governance", "compliance", "integrations"):
        for path in Path(app).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.FunctionDef):
                    continue
                for decorator in node.decorator_list:
                    if (
                        isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Name)
                        and decorator.func.id == "job_handler"
                    ):
                        handlers[decorator.args[0].value] = f"{path}#{node.name}"
    assert set(INVENTORY["workflow_handlers"]) | set(INVENTORY["excluded_handlers"]) == set(handlers)
    for handler, key in INVENTORY["workflow_handlers"].items():
        assert handlers[handler] in reference.get(key)["sources"]
    from governance.models import FinancialEntryType

    assert set(INVENTORY["financial_entry_types"]) == set(FinancialEntryType.values)
    assert all(INVENTORY["excluded_handlers"].values())
    for family in ("task_adapters", "pending_task_families", "responsibility_families", "workflow_handlers"):
        for key in INVENTORY[family].values():
            assert reference.get(key)["level"] == "TASK"


def test_stable_identity_and_legacy_composite_references():
    previous = json.loads(Path("tests/support/process_reference_v1_identities.json").read_text())
    legacy = reference.catalog()["legacy_references"]
    for key, identity in previous.items():
        if key in legacy:
            assert identity["level"] == "TASK"
            assert key not in reference.entries()
            assert legacy[key]["code"] == identity["code"]
            assert legacy[key]["activity"] == identity["parent"]
            assert all(reference.get(t)["parent"] == identity["parent"] for t in legacy[key]["replacements"])
        else:
            current = reference.get(key)
            assert {f: current[f] for f in identity} == identity


def test_separate_actors_and_semantic_operations():
    def task(key):
        return reference.get(key)

    assignment = task("task-execution-assign-assign")
    claim = task("task-execution-assign-claim")
    assert assignment["actor"] != claim["actor"]
    assert assignment["sources"] == ["work/services.py#assign_task"]
    assert claim["sources"] == ["work/services.py#claim_task"]
    route = graph_of("demand-solutions-route")
    assert {n["actor"] for n in route["nodes"] if n.get("task_key")} >= {
        "Planning manager",
        "Authorized decision recorder",
        "Authorized approver",
    }
    assert any(
        f["label"] == "Returned" and past_merges(route["flows"], f["target"]) == "derive"
        for f in route["flows"]
    )
    assert task("routine-lifecycle-generate-generate")["task_type"] == "automated"
    assert "without backfilling" in task("routine-lifecycle-resume-resume")["instructions"]
    assert "versioned" in task("routine-lifecycle-generate-generate")["inputs"]
    assert "COMMITMENT" in task("financial-ledger-commit-commit")["outputs"]
    assert "net commitment" in task("financial-ledger-recognize-recognize")["instructions"]
    assert "net recognized" in task("financial-ledger-pay-pay")["instructions"]
    assert "downstream" in task("financial-ledger-reverse-reverse")["instructions"]
    procedure = task("control-test-procedures-review-review")
    assert "author cannot approve" in procedure["instructions"]
    assert procedure["actor"] != task("control-test-procedures-draft-draft")["actor"]
    assert (
        task("release-delivery-versions-approve")["actor"] != task("release-delivery-versions-draft")["actor"]
    )
    withdrawal = task("control-exception-close-withdraw")
    revocation = task("control-exception-close-revoke")
    assert withdrawal["actor"] != revocation["actor"]
    assert "REQUESTED" in withdrawal["prerequisites"]
    assert "APPROVED" in revocation["prerequisites"]
    assert "requester cannot" in revocation["instructions"]
    assert task("supplier-evaluation-complete-complete")["task_type"] == "human"
    assert "planned exercises" in task("continuity-plans-retire-retire")["prerequisites"]
    assert task("publication-withdraw-withdraw")["actor"] != task("publication-publish-1")["actor"]
    assert "superseded" in task("risk-assessment-policy-approve")["outputs"]


def test_paused_routine_resumes_or_closes_exclusively():
    process = ET.fromstring(reference.diagram("routine-lifecycle")).find("b:process", NS)
    flows = process.findall("b:sequenceFlow", NS)
    outgoing = [flow for flow in flows if flow.get("sourceRef") == "Activity_pause"]
    assert len(outgoing) == 1
    decision = process.find(f"b:exclusiveGateway[@id='{outgoing[0].get('targetRef')}']", NS)
    assert decision is not None
    assert {
        (rendered_past_merges(process, flow.get("targetRef")), flow.get("name"))
        for flow in flows
        if flow.get("sourceRef") == decision.get("id")
    } == {("Activity_resume", "Resume"), ("Activity_close", "Close while paused")}


def test_implementation_changes_require_process_review():
    reviewed = json.loads(REVIEWED.read_text())
    assert set(reviewed) == {entry["key"] for entry in PROCESSES}
    current = {source: source_digest(source) for entry in PROCESSES for source in entry["sources"]}
    changed = {}
    for entry in PROCESSES:
        recorded = reviewed[entry["key"]]
        assert set(recorded) == set(entry["sources"]), f"Review source inventory for {entry['key']}."
        stale = [source for source, digest in recorded.items() if current[source] != digest]
        if stale:
            changed[entry["key"]] = stale
    assert not changed, f"Review BPMN behavior against changed implementation: {changed}"


@pytest.mark.parametrize("entry", DRAWINGS, ids=lambda entry: entry["key"])
def test_diagram_labels_do_not_cover_flow_nodes(entry):
    root = ET.fromstring(reference.diagram(entry["key"]))
    di = "{http://www.omg.org/spec/BPMN/20100524/DI}"
    bounds_tag = "{http://www.omg.org/spec/DD/20100524/DC}Bounds"

    def box(element):
        return tuple(float(element.get(key)) for key in ("x", "y", "width", "height"))

    def overlaps(a, b):
        x, y, w, h = a
        xx, yy, ww, hh = b
        return x < xx + ww and x + w > xx and y < yy + hh and y + h > yy

    by_id = {element.get("id"): element for element in root.iter() if element.get("id")}
    for plane in root.iter(di + "BPMNPlane"):
        # A self-contained export has several diagrams, each with its own coordinate space.
        nodes = [
            box(shape.find(bounds_tag))
            for shape in plane.findall(di + "BPMNShape")
            if by_id[shape.get("bpmnElement")].tag.rsplit("}", 1)[-1] not in {"lane", "participant"}
        ]
        for label in plane.iter(di + "BPMNLabel"):
            assert not any(overlaps(box(label.find(bounds_tag)), node) for node in nodes)
            x, y, w, h = box(label.find(bounds_tag))
            for edge in plane.findall(di + "BPMNEdge"):
                points = [
                    (float(point.get("x")), float(point.get("y")))
                    for point in edge.findall("{http://www.omg.org/spec/DD/20100524/DI}waypoint")
                ]
                for (ax, ay), (bx, by) in zip(points, points[1:], strict=False):
                    if abs(ay - by) < 0.01:
                        crosses = y + 1 < ay < y + h - 1 and min(max(ax, bx), x + w - 1) > max(
                            min(ax, bx), x + 1
                        )
                    elif abs(ax - bx) < 0.01:
                        crosses = x + 1 < ax < x + w - 1 and min(max(ay, by), y + h - 1) > max(
                            min(ay, by), y + 1
                        )
                    else:
                        crosses = False
                    assert not crosses, "A sequence flow must not run through a label."
    edge_points = {
        edge.get("bpmnElement"): [
            (float(point.get("x")), float(point.get("y")))
            for point in edge.findall("{http://www.omg.org/spec/DD/20100524/DI}waypoint")
        ]
        for edge in root.iter(di + "BPMNEdge")
    }
    for task in root.findall("b:process/*", NS):
        if not task.tag.endswith(("Task", "callActivity")):
            continue
        incoming = {edge_points[flow.text][-1] for flow in task.findall("b:incoming", NS)}
        outgoing = {edge_points[flow.text][0] for flow in task.findall("b:outgoing", NS)}
        assert incoming.isdisjoint(outgoing), "Task input/output arrows must not obscure one another."


@pytest.mark.parametrize("entry", DRAWINGS, ids=lambda entry: entry["key"])
def test_bpmn_documentary_conditions_timers_and_self_contained_calls(entry):
    graph = graph_of(entry["key"])
    root = ET.fromstring(reference.diagram(entry["key"]))
    by_id = {element.get("id"): element for element in root.iter() if element.get("id")}
    assert len(by_id) == sum(bool(element.get("id")) for element in root.iter())
    process = root.find("b:process", NS)
    for node in graph["nodes"]:
        rendered = by_id[element_id(node)]
        if timer := node.get("timer"):
            definition = rendered.find("b:timerEventDefinition", NS)
            assert definition is not None
            assert {child.tag.rsplit("}", 1)[-1]: child.text for child in definition} == timer
        if node.get("event_kind") == "message":
            assert rendered.find("b:messageEventDefinition", NS) is not None
        if node.get("event_kind") == "conditional":
            assert rendered.find("b:conditionalEventDefinition/b:condition", NS).text == node["name"]
    flows = process.findall("b:sequenceFlow", NS)
    for flow in flows:
        source = by_id[flow.get("sourceRef")]
        condition = flow.find("b:conditionExpression", NS)
        diverging = sum(other.get("sourceRef") == flow.get("sourceRef") for other in flows) > 1
        if source.tag.endswith(("exclusiveGateway", "inclusiveGateway")) and diverging:
            assert condition is not None and condition.text.strip()
        elif source.tag.endswith(("exclusiveGateway", "inclusiveGateway")):
            assert condition is None
        elif source.tag.endswith("eventBasedGateway"):
            assert condition is None
            assert by_id[flow.get("targetRef")].tag.endswith("intermediateCatchEvent")
    assert not root.findall("b:import", NS)
    for call in root.iter(f"{{{NS['b']}}}callActivity"):
        target = by_id[call.get("calledElement")]
        assert target.tag == f"{{{NS['b']}}}process"
        assert target.find("b:startEvent", NS) is not None
        assert target.find("b:endEvent", NS) is not None


def test_callback_waits_for_executor_or_its_configured_deadline():
    root = ET.fromstring(reference.diagram("release-delivery-activate"))
    process = root.find("b:process", NS)
    wait = process.find("b:eventBasedGateway[@id='Gateway_wait_result']", NS)
    assert wait is not None
    targets = {
        flow.get("targetRef")
        for flow in process.findall("b:sequenceFlow", NS)
        if flow.get("sourceRef") == wait.get("id")
    }
    assert targets == {"Event_callback", "Event_deadline"}
    timer = process.find("b:intermediateCatchEvent[@id='Event_deadline']/b:timerEventDefinition", NS)
    assert timer.find("b:timeDate", NS).text == "$operation/deadline"


def test_routine_waits_for_the_next_eligible_local_date_before_generating():
    process = ET.fromstring(reference.diagram("routine-lifecycle")).find("b:process", NS)
    wait = process.find("b:intermediateCatchEvent[@id='Event_due']", NS)
    assert wait.find("b:timerEventDefinition/b:timeDate", NS).text == "$routine/nextEligibleDate"
    assert {
        flow.get("sourceRef")
        for flow in process.findall("b:sequenceFlow", NS)
        if flow.get("targetRef") == "Activity_generate"
    } == {"Event_due"}


def test_disposition_results_keep_without_an_action_and_replan_with_a_baseline():
    process = ET.fromstring(reference.diagram("finding-dispositions-apply")).find("b:process", NS)
    flows = process.findall("b:sequenceFlow", NS)
    assert {
        flow.get("name"): flow.get("targetRef")
        for flow in flows
        if flow.get("sourceRef") == "Gateway_outcome"
    } == {"CORRECT": "Event_end_correct", "REPLAN": "Event_end_replan", "KEEP": "Event_end_keep"}
    assert (
        process.find("b:endEvent[@id='Event_end_keep']", NS).get("name") == "Control retained with rationale"
    )


def test_unfinished_occurrences_do_not_block_recurring_emission():
    process = ET.fromstring(reference.diagram("routine-lifecycle")).find("b:process", NS)
    flows = process.findall("b:sequenceFlow", NS)
    assert {f.get("sourceRef") for f in flows if f.get("targetRef") == "Activity_execute"} == {
        "Event_occurrence_start"
    }
    assert {
        rendered_past_merges(process, f.get("targetRef"))
        for f in flows
        if f.get("sourceRef") == "Activity_generate"
    } == {"Gateway_operation"}
    assert {f.get("targetRef") for f in flows if f.get("sourceRef") == "Activity_execute"} == {
        "Event_occurrence_end"
    }


def steps_before_wait(process, start, decisions=None):
    """Follow a scenario until an external event must arrive, without firing that event."""
    decisions = decisions or {}
    waiting = {node.get("id") for node in process.findall("b:intermediateCatchEvent", NS)}
    edges = [
        (flow.get("sourceRef"), flow.get("targetRef"))
        for flow in process.findall("b:sequenceFlow", NS)
        if flow.get("sourceRef") not in waiting
        and (flow.get("sourceRef") not in decisions or flow.get("name") == decisions[flow.get("sourceRef")])
    ]
    return reachable({start}, edges)


def test_collection_reminders_do_not_start_manual_collection_or_triage():
    process = ET.fromstring(reference.diagram("needs-inventory-prepare")).find("b:process", NS)
    reminded = steps_before_wait(process, "Event_daily")
    assert "Activity_needs_inventory_prepare_alerts" in reminded
    assert reminded.isdisjoint(node.get("id") for node in process.findall("b:userTask", NS))
    assert any(node.get("id") in reminded for node in process.findall("b:endEvent", NS))


def test_external_acceptance_waits_for_the_current_documented_decision_instead_of_second_line():
    process = ET.fromstring(reference.diagram("risk-assessment")).find("b:process", NS)
    pending = steps_before_wait(
        process,
        "Activity_history",
        {
            "Gateway_external": "Yes",
            "Gateway_current_external": "No; obtain or renew the external decision",
        },
    )
    assert "Event_external_decision" in pending
    assert {"Activity_monitor", "Activity_approval", "Activity_close"}.isdisjoint(pending)
    assert (
        process.find(
            "b:intermediateCatchEvent[@id='Event_external_decision']/b:conditionalEventDefinition", NS
        )
        is not None
    )
    authorized = steps_before_wait(
        process,
        "Activity_history",
        {
            "Gateway_external": "Yes",
            "Gateway_current_external": "Yes; current treatment and attached decision",
            "Gateway_route": "Acceptance with all required decisions satisfied",
            "Gateway_review": "Close the risk",
        },
    )
    assert "Activity_monitor" in authorized
    assert "Activity_approval" not in authorized


def test_finding_reply_and_correction_do_not_depend_on_each_other():
    process = ET.fromstring(reference.diagram("finding-response")).find("b:process", NS)
    response = steps_before_wait(process, "Event_response_start")
    correction = steps_before_wait(process, "Event_correct_start")
    assert {"Activity_respond", "Activity_review", "Activity_send"} <= response
    assert {"Activity_correct", "Activity_verify", "Activity_confirm"}.isdisjoint(response)
    assert {"Activity_correct", "Activity_verify", "Activity_confirm"} <= correction
    assert {"Activity_respond", "Activity_review", "Activity_send"}.isdisjoint(correction)


def test_keep_without_open_actions_can_wait_for_reassessment_without_creating_an_action():
    process = ET.fromstring(reference.diagram("finding-response")).find("b:process", NS)
    steps = steps_before_wait(
        process,
        "Gateway_disposition",
        {
            "Gateway_disposition": "KEEP; no new action required",
            "Gateway_actions": "No",
            "Gateway_verified": "Awaiting evidence, controls or review",
        },
    )
    assert {"Activity_confirm", "Event_wait_assessment"} <= steps
    assert {"Activity_correct", "Activity_verify", "Activity_respond", "Event_end"}.isdisjoint(steps)
    assert (
        process.find("b:intermediateCatchEvent[@id='Event_wait_assessment']/b:conditionalEventDefinition", NS)
        is not None
    )


def test_verified_correction_keeps_other_followup_obligations_open():
    process = ET.fromstring(reference.diagram("finding-response")).find("b:process", NS)
    steps = steps_before_wait(
        process,
        "Gateway_verified",
        {"Gateway_verified": "Verified", "Gateway_complete": "No"},
    )
    assert "Event_wait_obligations" in steps
    assert {"Event_end", "Activity_correct", "Activity_send"}.isdisjoint(steps)


def test_correction_confirmation_is_an_independent_human_decision_on_existing_evidence():
    process = ET.fromstring(reference.diagram("finding-response-confirm")).find("b:process", NS)
    ready = steps_before_wait(process, "Event_start", {"Gateway_ready": "Yes"})
    pending = steps_before_wait(process, "Event_start", {"Gateway_ready": "No"})
    review = "Activity_finding_response_confirm_review"
    projection = "Activity_finding_response_confirm_confirm"
    assert review in ready and review not in pending
    assert projection in ready and projection in pending
    assert process.find(f"b:userTask[@id='{review}']", NS) is not None
    assert process.find(f"b:serviceTask[@id='{projection}']", NS) is not None
    assert all("assessment" not in step for step in ready)


def test_returned_correction_requires_new_work_before_confirmation():
    process = ET.fromstring(reference.diagram("finding-response")).find("b:process", NS)
    steps = steps_before_wait(
        process,
        "Gateway_verified",
        {"Gateway_verified": "Returned for correction", "Gateway_actions": "Yes"},
    )
    assert {"Activity_correct", "Activity_verify", "Activity_confirm"} <= steps
    assert {"Event_end", "Activity_send"}.isdisjoint(steps)


def test_automatic_finding_treatment_links_do_not_require_manual_planning():
    process = ET.fromstring(reference.diagram("risk-treatment-plan")).find("b:process", NS)
    automatic = steps_before_wait(process, "Event_sync_start")
    assert "Activity_risk_treatment_plan_sync" in automatic
    assert "Activity_risk_treatment_plan_1" not in automatic
    assert process.find("b:serviceTask[@id='Activity_risk_treatment_plan_sync']", NS) is not None
