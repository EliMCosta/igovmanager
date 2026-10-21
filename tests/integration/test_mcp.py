import json

import pytest
from django.urls import reverse

from core.models import AuditEvent, GovernanceSettings, Role
from tests.support.access_tokens import bearer, mcp_key, rpc

pytestmark = pytest.mark.django_db


def call(client, raw, name, **arguments):
    response = rpc(client, raw, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.content
    return response.json()["result"]


def test_initialize_and_tool_list_follow_the_key(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    _key, raw = mcp_key(user)
    init = rpc(client, raw, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert init.json()["result"]["protocolVersion"] == "2025-06-18"
    assert rpc(client, raw, "notifications/initialized", message_id=None).status_code == 202
    tools = {tool["name"] for tool in rpc(client, raw, "tools/list").json()["result"]["tools"]}
    assert tools == {"list_collections", "describe_collection", "get"}
    _key, writer = mcp_key(user, allow_write=True)
    assert "write" in {tool["name"] for tool in rpc(client, writer, "tools/list").json()["result"]["tools"]}
    assert (
        rpc(client, raw, "tools/call", {"name": "write", "arguments": {}}).json()["error"]["code"] == -32602
    )


def test_tools_read_with_the_users_permissions(client, user_factory):
    _key, raw = mcp_key(user_factory(role=Role.CONTRACT_MANAGER))
    collections = call(client, raw, "list_collections")
    assert not collections["isError"] and "portfolio/suppliers" in collections["content"][0]["text"]
    assert not call(client, raw, "get", path="portfolio/suppliers", query={"page": 1})["isError"]
    assert (
        "legal_name"
        in call(client, raw, "describe_collection", collection="portfolio/suppliers")["content"][0]["text"]
    )
    _key, nobody = mcp_key(user_factory(role=None))
    denied = call(client, nobody, "get", path="portfolio/suppliers")
    assert denied["isError"] or '"results":[]' in denied["content"][0]["text"]


def test_an_oversized_description_stays_json_and_is_described_path_by_path(client, user_factory, monkeypatch):
    monkeypatch.setattr("core.mcp.MAX_RESULT_CHARS", 2000)
    _key, raw = mcp_key(user_factory(role=Role.CONTRACT_MANAGER))
    index = json.loads(
        call(client, raw, "describe_collection", collection="portfolio/suppliers")["content"][0]["text"]
    )
    assert "schemas" not in index and "/api/v1/portfolio/suppliers/{id}/" in index["paths"]
    monkeypatch.setattr("core.mcp.MAX_RESULT_CHARS", 100_000)
    one = json.loads(
        call(
            client,
            raw,
            "describe_collection",
            collection="portfolio/suppliers",
            path="/api/v1/portfolio/suppliers/{id}/",
        )["content"][0]["text"]
    )
    assert list(one["paths"]) == ["/api/v1/portfolio/suppliers/{id}/"] and "Supplier" in one["schemas"]


@pytest.mark.parametrize(
    "path",
    ["settings/users", "integrations/glpi", "../admin", "Tasks", "settings:users", "integrations:glpi/x"],
)
def test_settings_integrations_and_odd_paths_are_refused(client, user_factory, path):
    _key, raw = mcp_key(user_factory(role=Role.ADMIN), allow_write=True)
    assert call(client, raw, "get", path=path)["isError"]


def test_write_creates_records_audited_as_mcp(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    key, raw = mcp_key(user, allow_write=True)
    data = {"legal_name": "Agent supplier", "tax_id": "AB-9", "tax_country": "US"}
    result = call(client, raw, "write", method="POST", path="portfolio/suppliers", data=data)
    assert not result["isError"], result
    created = json.loads(result["content"][0]["text"].split("\n", 1)[1])
    event = AuditEvent.objects.get(object_id=created["id"], action="CREATE")
    assert (event.actor, event.source, event.metadata["access_key"]) == (user, "MCP", key.key_id)
    assert call(client, raw, "write", method="DELETE", path=f"portfolio/suppliers/{created['id']}")["isError"]


def test_kill_switch_origin_and_transport_rules(client, user_factory):
    _key, raw = mcp_key(user_factory(role=Role.VIEWER))
    assert rpc(client, raw, "ping", HTTP_ORIGIN="https://evil.example").status_code == 403
    assert client.get(reverse("mcp"), **bearer(raw)).status_code == 405
    assert (
        client.post(reverse("mcp"), "[]", content_type="application/json", **bearer(raw)).status_code == 400
    )
    assert rpc(client, raw, "nope").json()["error"]["code"] == -32601
    assert client.post(reverse("mcp"), "{}", content_type="application/json").status_code == 401
    GovernanceSettings.objects.filter(singleton=1).update(mcp_enabled=False)
    assert rpc(client, raw, "ping").status_code == 403


def test_tools_offer_only_what_the_key_can_reach(client, user_factory):
    user = user_factory(role=Role.CONTRACT_MANAGER)
    _key, reader = mcp_key(user)
    _key, writer = mcp_key(user, allow_write=True)
    index = json.loads(call(client, reader, "list_collections")["content"][0]["text"].partition("\n")[2])
    assert "portfolio/suppliers" in index
    assert not any(name.startswith(("settings/", "integrations/")) for name in index)

    def methods(raw):
        text = call(client, raw, "describe_collection", collection="portfolio/suppliers")["content"][0][
            "text"
        ]
        return {method for operations in json.loads(text)["paths"].values() for method in operations}

    assert methods(reader) == {"get"}
    assert methods(writer) >= {"get", "post"} and "delete" not in methods(writer)

    filtered = call(client, reader, "get", path="portfolio/suppliers", query={"page": 1, "colour": "blue"})
    assert len(filtered["content"]) == 2 and "colour" in filtered["content"][1]["text"]
    assert len(call(client, reader, "get", path="portfolio/suppliers", query={"page": 1})["content"]) == 1


def test_downloads_come_back_as_embedded_files_up_to_the_result_size(
    client, user_factory, tmp_path, settings
):
    import base64

    from django.core.files.uploadedfile import SimpleUploadedFile

    from tests.support.work import grant_work_management

    settings.PRIVATE_MEDIA_ROOT = tmp_path
    owner = user_factory(role=Role.ADMIN)
    grant_work_management(owner)
    client.force_login(owner)
    task = client.post("/api/v1/tasks/", {"title": "Delivery", "assignee": owner.pk}).json()["id"]
    files = {}
    for name, content in (("evidence.txt", b"Result confirmed"), ("big.txt", b"x" * 80_000)):
        upload = SimpleUploadedFile(name, content, content_type="text/plain")
        files[name] = client.post(f"/api/v1/tasks/{task}/attachments/", {"file": upload}).json()["id"]
    client.logout()
    _key, raw = mcp_key(owner)

    result = call(client, raw, "get", path=f"tasks/{task}/attachments/{files['evidence.txt']}/download")
    assert not result["isError"] and "evidence.txt" in result["content"][0]["text"]
    resource = result["content"][1]["resource"]
    assert base64.b64decode(resource["blob"]) == b"Result confirmed"
    assert resource["uri"].endswith(f"/api/v1/tasks/{task}/attachments/{files['evidence.txt']}/download/")

    too_big = call(client, raw, "get", path=f"tasks/{task}/attachments/{files['big.txt']}/download")
    assert too_big["isError"] and len(too_big["content"]) == 1 and "big.txt" in too_big["content"][0]["text"]


def test_a_record_key_with_a_colon_reaches_the_api():
    from core.mcp import _api_path

    key = "portfolio/processes/monitoring/itprocess:6c9e3fd3-7693-4995-b51f-e0c674459b00"
    assert _api_path(key) == f"/api/v1/{key}/"
