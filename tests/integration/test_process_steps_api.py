"""Drafting a process as a list of steps through the API, as an MCP client does: the model and its diagram are
generated, the forms of the steps editor check what may be chosen, and publishing stays on the process page."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import AuditEvent, Role
from governance import models as m
from governance.bpm_models import ProcessCycle
from governance.services import bpm, bpm_steps
from tests.support.access_tokens import mcp_key, rpc
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


def steps_url(process):
    return f"/api/v1/portfolio/processes/{process.pk}/steps/"


def write(client, raw, path, data):
    message = {"name": "write", "arguments": {"method": "POST", "path": path, "data": data}}
    result = rpc(client, raw, "tools/call", message).json()["result"]
    status, body = result["content"][0]["text"].split("\n", 1)
    return status, json.loads(body)


def test_an_mcp_client_creates_a_process_and_drafts_its_steps(client, actors, process):
    owner, _author = actors
    key, raw = mcp_key(owner, allow_write=True)
    status, created = write(
        client,
        raw,
        "portfolio/processes",
        {
            "code": "ONB",
            "name": "Onboarding",
            "description": "New staff get accounts and equipment",
            "purpose": "Ready on the first day",
            "inputs": "Hiring decision",
            "outputs": "Working accounts",
            "unit": str(process.unit_id),
            "owner": owner.pk,
            "category": str(process.category_id),
            "next_review": str(timezone.localdate() + timedelta(days=90)),
        },
    )
    assert status == "HTTP 201", created
    path = f"portfolio/processes/{created['id']}/steps"
    status, drafted = write(
        client,
        raw,
        path,
        {
            "steps": [
                {"name": "Register", "performer": "starter", "predecessors": [], "duration": 1},
                {"name": "Create accounts", "performer": "binding:admin", "due_days": 2},
                {"name": "Hand over laptop", "performer": "owner", "predecessors": ["1"]},
                {"name": "Confirm", "performer": "owner", "predecessors": ["2", "3"]},
            ],
            "responsibilities": [{"name": "Administrator", "key": "admin"}],
            "margin": 3,
        },
    )
    assert status == "HTTP 200", drafted

    steps = {step["name"]: step for step in drafted["steps"]}
    register = steps["Register"]["code"]
    assert register.startswith("UT-") and steps["Register"]["display_code"] == f"ONB.{register}"
    assert steps["Create accounts"]["predecessors"] == [register] == steps["Hand over laptop"]["predecessors"]
    assert sorted(steps["Confirm"]["predecessors"]) == sorted(
        [steps["Create accounts"]["code"], steps["Hand over laptop"]["code"]]
    )
    assert (
        steps["Create accounts"]["performer"] == "binding:admin" and steps["Create accounts"]["due_days"] == 2
    )
    assert drafted["responsibilities"] == [{"key": "admin", "name": "Administrator", "default": None}]
    assert (drafted["margin"], drafted["problems"], drafted["publish_blockers"]) == (3, [], [])
    assert drafted["in_force"] is None and drafted["draft"]["url"].endswith(f"/{created['id']}/steps/")
    xml = (
        ProcessCycle.objects.get(process_id=created["id"]).revisions.get().xml
    )  # generated, with its diagram
    assert "BPMNShape" in xml and bpm_steps.steps_from_xml(xml)[2] == []
    assert AuditEvent.objects.filter(source="MCP", metadata__access_key=key.key_id).exists()

    # Saving again by code keeps the steps' codes; the draft's version refuses an outdated edit.
    kept = [{"code": step["code"], "name": step["name"], "performer": "owner"} for step in drafted["steps"]]
    data = {"steps": kept, "version": drafted["draft"]["version"]}
    status, again = write(client, raw, path, data)
    assert status == "HTTP 200", again
    assert [step["code"] for step in again["steps"]] == [step["code"] for step in drafted["steps"]]
    status, stale = write(client, raw, path, data)
    assert status == "HTTP 400" and "Another editor saved this model" in str(stale)


def test_refused_steps_name_their_row_and_open_no_draft(client, actors, process, user_factory):
    owner, _author = actors
    client.force_login(owner)
    url = steps_url(process)
    assert client.get(url).json()["draft"] is None

    outsider = user_factory(role=Role.ADMIN)
    response = client.post(
        url,
        {
            "steps": [
                {"name": "Receive", "performer": "owner"},
                {"name": "Check", "performer": f"user:{outsider.pk}", "predecessors": ["7"]},
                {"code": "UT-9999", "name": "Ghost", "performer": "owner"},
            ]
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    rows = response.json()["error"]["detail"]["steps"]
    assert rows[0] == {} and "Unknown step UT-9999." in rows[2]["code"]
    # A refused value and an unknown predecessor are named in the same answer.
    assert "performer" in rows[1] and rows[1]["predecessors"] == ["Step 2 depends on unknown step 7."]
    assert not ProcessCycle.objects.filter(process=process).exists()

    loop = client.post(
        url,
        {
            "steps": [
                {"name": "A", "performer": "owner", "predecessors": ["2"]},
                {"name": "B", "performer": "owner"},
            ]
        },
        content_type="application/json",
    )
    assert loop.status_code == 400 and "dependency cycle" in str(loop.json())
    assert not ProcessCycle.objects.filter(process=process).exists()

    client.force_login(user_factory(role=Role.VIEWER, unit=process.unit))
    assert client.get(url).status_code == 200
    one = {"steps": [{"name": "Receive", "performer": "owner"}]}
    assert client.post(url, one, content_type="application/json").status_code == 403

    client.force_login(owner)
    m.ITProcess.objects.filter(pk=process.pk).update(
        classification_level=m.ITProcess.ClassificationLevel.CATEGORY
    )
    grouping = client.post(url, one, content_type="application/json")
    assert grouping.status_code == 400 and "have no steps" in str(grouping.json())


def test_a_predecessor_in_non_ascii_digits_is_an_unknown_step(client, actors, process):
    client.force_login(actors[0])
    steps = [{"name": "A", "performer": "owner"}, {"name": "B", "performer": "owner", "predecessors": ["²"]}]
    response = client.post(steps_url(process), {"steps": steps}, content_type="application/json")
    assert response.status_code == 400  # isdigit() is true for "²", int() refuses it
    rows = response.json()["error"]["detail"]["steps"]
    assert rows[1]["predecessors"] == ["Step 2 depends on unknown step ²."]


def test_steps_show_the_version_in_force_without_a_draft(client, actors, process):
    owner, _author = actors
    revision = bpm.steps_draft(owner, process)
    bpm.publish(owner, revision, version=revision.version)
    client.force_login(owner)
    shown = client.get(steps_url(process)).json()
    assert (
        shown["draft"] is None and shown["in_force"] and [s["name"] for s in shown["steps"]] == [process.name]
    )


def test_an_mcp_client_learns_who_it_is_and_what_it_may_choose(client, actors, process, user_factory):
    owner, _author = actors
    _key, raw = mcp_key(owner, allow_write=True)
    init = rpc(client, raw, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert f"username {owner.username}, user id {owner.pk}" in init.json()["result"]["instructions"]

    client.force_login(owner)
    offered = client.get("/api/v1/portfolio/processes/choices/").json()
    assert {"id": str(process.unit_id), "label": str(process.unit)} in offered["units"]
    assert str(process.category_id) in {row["id"] for row in offered["categories"]}
    assert str(process.pk) in {row["id"] for row in offered["parents"]}

    shown = client.get(steps_url(process), {"choices": "true"}).json()["choices"]
    performers = {row["value"] for row in shown["performers"]}
    assert {"starter", "owner", f"user:{owner.pk}"} <= performers
    assert str(process.unit_id) in {row["value"] for row in shown["units"]}
    assert shown["capability_pools"] and not any(value.startswith("capability:") for value in performers)
    assert "choices" not in client.get(steps_url(process)).json()

    reader = user_factory(role=Role.VIEWER, unit=process.unit)
    client.force_login(reader)
    assert "choices" not in client.get(steps_url(process), {"choices": "true"}).json()
    assert client.get("/api/v1/portfolio/processes/choices/").status_code == 403
