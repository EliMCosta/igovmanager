"""Read APIs of pages that had none: they answer whoever reads the page, so MCP reads what the person reads."""

import json

import pytest

from core.models import Role
from tests.support.access_tokens import mcp_key, rpc

pytestmark = pytest.mark.django_db


def call(client, raw, name, **arguments):
    result = rpc(client, raw, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    return status, json.loads(body) if body.startswith(("{", "[")) else body


def test_audit_trail_reads_like_its_page(client, user_factory):
    writer = user_factory(role=Role.CONTRACT_MANAGER)
    key, raw = mcp_key(writer, allow_write=True)
    supplier = {"legal_name": "Agent supplier", "tax_id": "AB-9", "tax_country": "US"}
    _status, created = call(client, raw, "write", method="POST", path="portfolio/suppliers", data=supplier)

    _key, auditor = mcp_key(user_factory(role=Role.AUDITOR))
    status, page = call(
        client, auditor, "get", path="operation/audit", query={"source": "MCP", "q": created["id"]}
    )
    assert status == "HTTP 200" and page["count"] >= 1
    assert {row["source"] for row in page["results"]} == {"MCP"}
    row = next(row for row in page["results"] if row["object_type"] == "governance.supplier")
    assert (row["action"], row["object_name"]) == ("CREATE", "Agent supplier")
    status, event = call(client, auditor, "get", path=f"operation/audit/{row['id']}")
    assert status == "HTTP 200" and event["is_creation"]
    assert key.key_id in json.dumps(event["metadata"])
    assert any(change["after"] == "Agent supplier" for change in event["changes"])

    # Whoever does not read the page does not read its API either.
    status, _ = call(client, raw, "get", path="operation/audit")
    assert status == "HTTP 403"
