"""Page downloads through the API at the page's path: MCP returns the file the person downloads, or the same refusal."""

import base64
import io
import uuid

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from core.models import Role
from governance import process_reference as reference
from governance.process_links import documentation_allowed
from tests.support.access_tokens import mcp_key, rpc
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def cells(workbook: bytes) -> list:
    """A spreadsheet's values: each generation stamps its own creation time, so the bytes differ."""
    book = load_workbook(io.BytesIO(workbook), read_only=True)
    return [list(sheet.iter_rows(values_only=True)) for sheet in book.worksheets]


def same_as_page(client, user, page_url, **query):
    """The page's response and MCP's result for the mirrored API path agree: the same file, or the same status."""
    client.force_login(user)
    page = client.get(page_url, query)
    client.logout()
    _key, raw = mcp_key(user)
    path = page_url.removeprefix("/manage/").strip("/")
    result = rpc(client, raw, "tools/call", {"name": "get", "arguments": {"path": path, "query": query}})
    assert "result" in result.json(), result.content[:300]
    content = result.json()["result"]["content"]
    assert content[0]["text"].startswith(f"HTTP {page.status_code}"), (page_url, content[0]["text"][:200])
    if page.status_code == 200:
        body = b"".join(page.streaming_content) if page.streaming else page.content
        resource = content[1]["resource"]
        received = resource["text"].encode() if "text" in resource else base64.b64decode(resource["blob"])
        assert cells(received) == cells(body) if body.startswith(b"PK") else received == body
    return page.status_code


def test_plan_spreadsheets_and_missing_plan_files(client, planning_case, user_factory):
    *_rest, revision, _action = planning_case
    manager = user_factory(
        role=Role.GOVERNANCE_MANAGER
    )  # the case's manager is a superuser, who has no MCP keys
    url = reverse("management:planning-revision-spreadsheet", args=[revision.pk, "actions"])
    assert same_as_page(client, manager, url) == 200
    for name in ("planning-artifact-download", "publication-plan-preview-download"):
        assert same_as_page(client, manager, reverse(f"management:{name}", args=[uuid.uuid4()])) == 404


def test_finance_spreadsheets(client, user_factory):
    budget = user_factory(role=Role.BUDGET_MANAGER)
    assert same_as_page(client, budget, reverse("management:finance-export-appropriations"), year=2026) == 200
    assert (
        same_as_page(client, budget, reverse("management:finance-export-projection"), year=2026, basis="cash")
        == 200
    )
    reader = user_factory(role=Role.CONTRACT_MANAGER)
    assert same_as_page(client, reader, reverse("management:finance-export-projection")) == 403


def test_topology_matrix_csv(client, user_factory):
    assert (
        same_as_page(
            client, user_factory(role=Role.SERVICE_ARCHITECT), reverse("management:topology-matrix-export")
        )
        == 200
    )
    assert (
        same_as_page(client, user_factory(role=Role.VIEWER), reverse("management:topology-matrix-export"))
        == 403
    )


def test_process_diagrams(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    key = next(
        key
        for key, row in reference.entries().items()
        if documentation_allowed(manager, row) and 0 < len(reference.diagram(key) or "") < 60_000
    )
    assert same_as_page(client, manager, reverse("management:process-reference-diagram", args=[key])) == 200
    assert (
        same_as_page(client, manager, reverse("management:process-reference-snapshot", args=[uuid.uuid4()]))
        == 404
    )
