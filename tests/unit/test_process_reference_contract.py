"""Artifact parity and review triggers, alongside the domain's behavioral tests."""

import json
from collections import Counter
from xml.etree import ElementTree as ET

import pytest

from governance import process_reference as reference
from tests.support.process_reference import REVIEWED, source_digest

NS = {"b": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
PROCESSES = [entry for entry in reference.entries().values() if entry["level"] == "PROCESS"]


def element_id(node):
    prefix = (
        "Activity"
        if node["type"].endswith("Task")
        else ("Gateway" if node["type"] == "exclusiveGateway" else "Event")
    )
    return f"{prefix}_{node['id']}"


def assert_graph(key, nodes, flows):
    process = ET.fromstring(reference.diagram(key)).find("b:process", NS)
    actors = {
        ref.text: lane.get("name")
        for lane in process.findall("b:laneSet/b:lane", NS)
        for ref in lane.findall("b:flowNodeRef", NS)
    }
    assert len({node["id"] for node in nodes}) == len(nodes)
    ids = {node["id"]: element_id(node) for node in nodes}
    assert set(actors) == set(ids.values())
    for node in nodes:
        rendered = process.find(f"*[@id='{ids[node['id']]}']")
        child_key = f"{key}-{node['id']}"
        tasks = reference.children(child_key)
        call = len(tasks) > 1
        assert rendered.tag == f"{{{NS['b']}}}" + ("callActivity" if call else node["type"])
        assert rendered.get("name") == node["name"]
        assert actors[rendered.get("id")] == node["actor"]
        assert rendered.find("b:documentation", NS).text == "\n".join(node.get("tasks", [node["name"]]))
        if call:
            assert rendered.get("calledElement") == f"Process_{child_key}"
    actual = Counter(
        (flow.get("sourceRef"), flow.get("targetRef"), flow.get("name", ""))
        for flow in process.findall("b:sequenceFlow", NS)
    )
    expected = Counter((ids[f["source"]], ids[f["target"]], f["label"]) for f in flows)
    assert actual == expected
    for node in nodes:
        outgoing = [f for f in flows if f["source"] == node["id"]]
        if node["type"] == "exclusiveGateway":
            assert len(outgoing) >= 2
            assert all(f["label"] for f in outgoing)
            assert len({f["label"] for f in outgoing}) == len(outgoing)


@pytest.mark.parametrize("entry", PROCESSES, ids=lambda entry: entry["key"])
def test_diagram_and_classification_match_catalog(entry):
    key = entry["key"]
    assert_graph(key, entry["nodes"], entry["flows"])
    activities = {child["key"]: child for child in reference.children(key)}
    task_nodes = [node for node in entry["nodes"] if node["type"].endswith("Task")]
    assert set(activities) == {f"{key}-{node['id']}" for node in task_nodes}
    for node in task_nodes:
        activity = activities[f"{key}-{node['id']}"]
        tasks = reference.children(activity["key"])
        assert activity["name"] == node["name"]
        assert activity["description"] == " ".join(node["tasks"])
        assert [task["description"] for task in tasks] == node["tasks"]
        for row in [activity, *tasks]:
            assert row["actor"] == node["actor"]
            assert row["element_id"] == element_id(node)
            assert row["sources"] == entry["sources"]
        if len(tasks) > 1:
            detailed = [dict(id="start", type="startEvent", actor=node["actor"], name="Activity ready")]
            detailed += [
                dict(
                    id=f"task_{i}",
                    type="userTask",
                    actor=node["actor"],
                    name=task["name"]
                    if len(task["name"]) <= 80
                    else " ".join(task["name"].split(" ")[:10]) + "…",
                    tasks=[task["description"]],
                )
                for i, task in enumerate(tasks, 1)
            ]
            detailed.append(dict(id="end", type="endEvent", actor=node["actor"], name="Activity completed"))
            flows = [
                dict(source=a["id"], target=b["id"], label="")
                for a, b in zip(detailed, detailed[1:], strict=False)
            ]
            assert_graph(activity["key"], detailed, flows)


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
