"""Read APIs of the flow, assignee and process catalog pages: MCP reads what the person reads on each page."""

import json

import pytest
from django.urls import reverse

from core.models import Role
from governance import process_reference as reference
from governance.bpms_models import ProcessConnector
from governance.models import GuidingDocument, GuidingDocumentVisibility
from governance.process_links import documentation_allowed
from governance.services import process_execution as monitoring
from governance.services.guiding_documents import approve_revision, return_revision, submit_revision
from tests.support.access_tokens import mcp_key, rpc
from tests.support.bpm import actors, process  # noqa: F401 (fixtures)
from tests.support.contracts import contract, supplier  # noqa: F401 (fixtures)
from tests.support.flows import RENEWAL, start
from tests.support.flows import renewal as _fixture_renewal
from tests.support.flows import serving as _fixture_serving
from tests.support.grc_governance import _catalog, _draft_revision
from work.flow_views import filter_flow_runs

renewal, serving = _fixture_renewal, _fixture_serving

pytestmark = pytest.mark.django_db


@pytest.fixture
def document_case(unit, user_factory):
    """A guiding document whose revisions the guiding-documents workflow observes."""
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(author, "71")
    document = GuidingDocument.objects.create(
        code="POL-MON",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    return author, reviewer, release, control, document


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
    assert {row["id"] for row in page["results"]} == {actor.pk for actor in actors}
    assert all(str(row["id"]) in html and row["label"] in html for row in page["results"])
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


def test_workflow_monitoring_pages_read_like_their_pages(client, user_factory, document_case):
    author, reviewer, release, control, document = document_case
    returned = _draft_revision(document, release, control, author)
    submit_revision(returned, author, reviewer)
    return_revision(returned, reviewer, reason="Adjust the scope.")
    returned.refresh_from_db()
    submit_revision(returned, author, reviewer)
    approve_revision(returned, reviewer)
    key = "guiding-documents"
    client.force_login(author)

    # The workflow's page: figures, stays, series and targets.
    page = client.get(reverse("management:process-monitoring-detail", args=[key])).context
    status, data = get(client, author, f"portfolio/processes/monitoring/{key}")
    assert status == 200 and not data["counted_by_volume"]
    assert (data["summary"]["running"], data["summary"]["open_at"]) == (
        page["summary"]["running"],
        page["summary"]["open_at"],
    )
    assert {row["measure"]: row["value"] for row in data["summary"]["measures"]} == {
        code: row["value"] for code, row in page["summary"]["measures"].items()
    }
    assert (
        [(row["name"], row["finished"], row["queue"]) for row in data["stays"]]
        == [(row["name"], row["finished"], row["queue"]) for row in page["stays"]]
        != []
    )
    assert [row["completed"] for row in data["series"]] == [row["completed"] for row in page["series"]]
    assert data["targets"] == page["target_fields"] and data["unobserved"] == page["unobserved"]
    assert "xml" not in json.dumps(data)

    # Its executions, with the page's filters and each one's current activity.
    listing = client.get(reverse("management:process-execution-list", args=[key]), {"attention": "rework"})
    status, rows = get(client, author, f"portfolio/processes/monitoring/{key}/executions", attention="rework")
    assert status == 200 and rows["filters"] == {"attention": "rework"}
    assert [(row["id"], row["current_activity"]) for row in rows["results"]] == [
        (str(execution.pk), execution.current) for execution in listing.context["page"]
    ]
    execution_id = rows["results"][0]["id"]
    assert rows["results"][0]["rework_count"] == 1

    # One execution: its stays and events, as the page names them.
    detail = client.get(reverse("management:process-execution-detail", args=[execution_id])).context
    status, execution = get(client, author, f"portfolio/processes/executions/{execution_id}")
    assert status == 200 and execution["process_key"] == key
    assert [event["label"] for event in execution["events"]] == [event.label for event in detail["events"]]
    assert [row["name"] for row in execution["occurrences"]] == [row.name for row in detail["occurrences"]]

    # Who does not read the workflow's executions is refused as by the pages.
    nobody = user_factory(role=None)
    client.force_login(nobody)
    for path, url in (
        (
            f"portfolio/processes/monitoring/{key}",
            reverse("management:process-monitoring-detail", args=[key]),
        ),
        (
            f"portfolio/processes/monitoring/{key}/executions",
            reverse("management:process-execution-list", args=[key]),
        ),
        (
            f"portfolio/processes/executions/{execution_id}",
            reverse("management:process-execution-detail", args=[execution_id]),
        ),
    ):
        assert client.get(url).status_code == 403
        assert get(client, nobody, path)[0] == 403
    assert get(client, author, "portfolio/processes/monitoring/no-such-workflow")[0] == 404


def test_volume_workflow_monitoring_reads_like_its_page(client, actors):  # noqa: F811
    reader = actors[0]
    key = next(key for key in monitoring.readable_processes(reader) if monitoring.counted_by_volume(key))
    client.force_login(reader)
    page = client.get(reverse("management:process-monitoring-detail", args=[key])).context
    status, data = get(client, reader, f"portfolio/processes/monitoring/{key}")
    assert status == 200 and data["counted_by_volume"]
    assert data["tasks"] == page["tasks"] and data["volume"]["total"] == page["volume"]["total"]
    # No cases to list, on the page as through the API.
    assert client.get(reverse("management:process-execution-list", args=[key])).status_code == 404
    assert get(client, reader, f"portfolio/processes/monitoring/{key}/executions")[0] == 404


def test_monitoring_period_accepts_single_bound_start_or_end(client, document_case):
    from datetime import date, timedelta

    from django.test import RequestFactory
    from django.utils import timezone

    from governance.management_views.process_execution import _period

    author, _reviewer, _release, _control, _document = document_case
    key = "guiding-documents"
    today = timezone.localdate()
    default_start = today - timedelta(days=89)
    mid_date = today - timedelta(days=10)
    mid_window_start = mid_date - timedelta(days=89)
    historical_end = date(2026, 1, 31)
    historical_start = historical_end - timedelta(days=89)

    status, only_start = get(
        client, author, f"portfolio/processes/monitoring/{key}", start=mid_date.isoformat()
    )
    assert status == 200
    assert (only_start["start"], only_start["end"]) == (mid_date.isoformat(), today.isoformat())

    status, only_end = get(client, author, f"portfolio/processes/monitoring/{key}", end=mid_date.isoformat())
    assert status == 200
    assert (only_end["start"], only_end["end"]) == (mid_window_start.isoformat(), mid_date.isoformat())

    p_start, p_end, p_form = _period(RequestFactory().get("/", {"end": historical_end.isoformat()}))
    assert (p_start, p_end, p_form.is_valid()) == (historical_start, historical_end, True)

    status, hist_api = get(
        client, author, f"portfolio/processes/monitoring/{key}", end=historical_end.isoformat()
    )
    assert status == 200
    assert (hist_api["start"], hist_api["end"]) == (historical_start.isoformat(), historical_end.isoformat())

    status, invalid = get(client, author, f"portfolio/processes/monitoring/{key}", start="not-a-date")
    assert status == 200
    assert (invalid["start"], invalid["end"]) == (default_start.isoformat(), today.isoformat())

    status, inverted = get(
        client,
        author,
        f"portfolio/processes/monitoring/{key}",
        start="2026-02-15",
        end=historical_end.isoformat(),
    )
    assert status == 200
    assert (inverted["start"], inverted["end"]) == (default_start.isoformat(), today.isoformat())

    client.force_login(author)
    html_only_end = client.get(
        reverse("management:process-monitoring-detail", args=[key]), {"end": mid_date.isoformat()}
    )
    assert html_only_end.status_code == 200
    assert (html_only_end.context["start"], html_only_end.context["end"]) == (mid_window_start, mid_date)

    html_historical = client.get(
        reverse("management:process-monitoring-detail", args=[key]), {"end": historical_end.isoformat()}
    )
    assert html_historical.status_code == 200
    assert (html_historical.context["start"], html_historical.context["end"]) == (
        historical_start,
        historical_end,
    )


def test_monitoring_period_early_end_date_falls_back_without_overflow_error(client, document_case):
    from datetime import timedelta

    from django.test import RequestFactory
    from django.utils import timezone

    from governance.management_views.process_execution import _period

    author, _reviewer, _release, _control, _document = document_case
    key = "guiding-documents"
    today = timezone.localdate()
    default_start = today - timedelta(days=89)

    p_start, p_end, p_form = _period(RequestFactory().get("/", {"end": "0001-01-01"}))
    assert (p_start, p_end, p_form.is_valid()) == (default_start, today, False)

    status, api_payload = get(client, author, f"portfolio/processes/monitoring/{key}", end="0001-01-01")
    assert status == 200
    assert (api_payload["start"], api_payload["end"]) == (default_start.isoformat(), today.isoformat())

    client.force_login(author)
    html_resp = client.get(reverse("management:process-monitoring-detail", args=[key]), {"end": "0001-01-01"})
    assert html_resp.status_code == 200
    assert (html_resp.context["start"], html_resp.context["end"]) == (default_start, today)
