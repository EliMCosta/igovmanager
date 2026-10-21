"""Read APIs of the flow, assignee and process catalog pages: MCP reads what the person reads on each page."""

import json

import pytest
from django.urls import reverse

from core.models import Role
from governance import process_reference as reference
from governance.bpms_models import ProcessConnector
from governance.process_links import documentation_allowed
from tests.support.access_tokens import mcp_key, rpc
from tests.support.bpm import actors, process  # noqa: F401 (fixtures)
from tests.support.contracts import contract, supplier  # noqa: F401 (fixtures)
from tests.support.flows import RENEWAL, start
from tests.support.flows import renewal as _fixture_renewal
from tests.support.flows import serving as _fixture_serving
from work.flow_views import filter_flow_runs

renewal, serving = _fixture_renewal, _fixture_serving

pytestmark = pytest.mark.django_db


def get(client, user, path, **query):
    _key, raw = mcp_key(user)
    result = rpc(client, raw, "tools/call", {"name": "get", "arguments": {"path": path, "query": query}})
    status, _, body = result.json()["result"]["content"][0]["text"].partition("\n")
    return int(status.removeprefix("HTTP ")), json.loads(body) if body.startswith(("{", "[")) else body


def test_flow_runs_read_like_their_page(client, user_factory, unit, other_unit, serving, renewal):  # noqa: F811
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    instance = start(manager, renewal)
    status, page = get(client, manager, "tasks/flows", state="")
    assert status == 200
    expected = [str(pk) for pk in filter_flow_runs(manager, {"state": ""})[0].values_list("pk", flat=True)]
    assert [row["id"] for row in page["results"]] == expected == [str(instance.pk)]
    row = page["results"][0]
    assert row["record_url"] == reverse("management:contract-detail", args=[renewal.pk])
    assert (row["flow_type"], row["state"], row["template"]) == (RENEWAL, "RUNNING", serving.name)
    assert "overdue_starts" in page
    # The page's filters apply: no cancelled run here.
    assert get(client, manager, "tasks/flows", state="CANCELLED")[1]["results"] == []
    # Who does not read the contract sees no run, on the page as through MCP.
    outsider = user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit)
    client.force_login(outsider)
    assert (
        row["record_url"]
        not in client.get(reverse("management:flow-run-list"), {"state": ""}).content.decode()
    )
    assert get(client, outsider, "tasks/flows", state="")[1]["results"] == []


def test_assignee_options_read_like_their_page(client, user_factory, unit, actors):  # noqa: F811
    creator = actors[0]
    status, page = get(client, creator, "tasks/assignees", unit=str(unit.pk))
    assert status == 200
    client.force_login(creator)
    html = client.get(reverse("management:task-assignee-options"), {"unit": str(unit.pk)}).content.decode()
    assert {row["id"] for row in page["results"]} == {str(actor.pk) for actor in actors}
    assert all(row["id"] in html and row["label"] in html for row in page["results"])
    assert {row["username"] for row in page["results"]} == {actor.username for actor in actors}
    # Who may not create tasks is refused both.
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(reader)
    assert client.get(reverse("management:task-assignee-options")).status_code == 403
    assert get(client, reader, "tasks/assignees")[0] == 403


def test_process_monitoring_reads_like_its_page(client, user_factory, actors):  # noqa: F811
    reader = actors[0]
    client.force_login(reader)
    context = client.get(reverse("management:process-monitoring"), {"health": "quiet"}).context
    status, page = get(client, reader, "portfolio/processes/monitoring", health="quiet")
    assert status == 200
    shown = [row["entry"]["key"] for group in context["groups"] for row in group["rows"]]
    assert [row["key"] for row in page["results"]] == shown and shown
    assert {row["health"] for row in page["results"]} == {"quiet"}
    assert page["observed_as_counts"] == context["matrix_counts"]
    nobody = user_factory(role=None)
    client.force_login(nobody)
    assert client.get(reverse("management:process-monitoring")).status_code == 403
    assert get(client, nobody, "portfolio/processes/monitoring")[0] == 403


def test_process_connectors_read_like_their_pages(client, user_factory, unit, actors):  # noqa: F811
    connector = ProcessConnector.objects.create(
        code="crm", name="CRM", unit=unit, base_url="https://api.example/v1", secret="s" * 32
    )
    ProcessConnector.objects.create(
        code="old", name="Old", unit=unit, base_url="https://api.example/v0", secret="s" * 32, enabled=False
    )
    manager = user_factory(role="BPM_TEST", unit=None)  # the pages need a global grant
    status, page = get(client, manager, "portfolio/processes/connectors", status="enabled")
    assert status == 200 and [row["code"] for row in page["results"]] == ["crm"]
    assert "secret" not in page["results"][0]
    status, row = get(client, manager, f"portfolio/processes/connectors/{connector.pk}")
    assert status == 200 and (row["base_url"], row["unit_name"]) == (connector.base_url, unit.name)
    assert "s" * 32 not in json.dumps(row)
    # A grant at one unit opens neither the pages nor the API.
    local = actors[0]
    client.force_login(local)
    assert client.get(reverse("management:process-connector-list")).status_code == 403
    assert get(client, local, "portfolio/processes/connectors")[0] == 403
    assert get(client, local, f"portfolio/processes/connectors/{connector.pk}")[0] == 403


def test_process_reference_reads_like_its_pages(client, user_factory, unit, actors):  # noqa: F811
    # Outside the process catalog: the workflows of the records the person works on.
    contracts = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    client.force_login(contracts)
    context = client.get(reverse("management:process-reference-list")).context
    status, page = get(client, contracts, "portfolio/processes/reference")
    assert status == 200
    shown = [row["key"] for group in context["groups"] for row in group["processes"]]
    assert [row["key"] for row in page["results"]] == shown and shown
    key = shown[0]
    detail = client.get(reverse("management:process-reference-detail", args=[key])).context
    status, entry = get(client, contracts, f"portfolio/processes/reference/{key}")
    assert status == 200 and (entry["code"], entry["name"]) == (
        detail["entry"]["code"],
        detail["entry"]["name"],
    )
    assert [row["key"] for row in entry["children"]] == [row["key"] for row in detail["children"]]
    assert "xml" not in entry and entry["outline"]
    hidden = next(
        key
        for key, row in reference.entries().items()
        if row["level"] == "PROCESS" and not documentation_allowed(contracts, row)
    )
    assert client.get(reverse("management:process-reference-detail", args=[hidden])).status_code == 403
    assert get(client, contracts, f"portfolio/processes/reference/{hidden}")[0] == 403
    assert get(client, contracts, "portfolio/processes/reference/no-such-workflow")[0] == 404

    # A catalog reader is sent to the platform section of the process list: the API lists the same workflows.
    reader = actors[0]
    client.force_login(reader)
    platform = client.get(reverse("management:process-list"), {"origin": "platform"}).context[
        "platform_groups"
    ]
    status, page = get(client, reader, "portfolio/processes/reference")
    assert status == 200
    assert (
        [row["key"] for row in page["results"]] == [p["key"] for g in platform for p in g["processes"]] != []
    )

    nobody = user_factory(role=None)
    client.force_login(nobody)
    assert client.get(reverse("management:process-reference-list")).status_code == 403
    assert get(client, nobody, "portfolio/processes/reference")[0] == 403
