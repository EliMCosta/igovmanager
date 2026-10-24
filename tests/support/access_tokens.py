import json

from django.urls import reverse

from core.models import AccessToken, AccessTokenKind, GovernanceSettings, Role, RoleAssignment, ServiceAccount


def service_token(owner, *, role=Role.CONTRACT_MANAGER, allow_write=False, days=30):
    account = ServiceAccount.provision(owner=owner, username="svc-erp", display_name="ERP", purpose="Sync")
    if role:
        RoleAssignment.objects.create(user=account.user, role=role)
    return AccessToken.issue(
        user=account.user,
        kind=AccessTokenKind.SERVICE,
        name="erp",
        days=days,
        allow_write=allow_write,
        created_by=owner,
    )


def mcp_key(user, *, allow_write=False):
    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"mcp_enabled": True})
    return AccessToken.issue(
        user=user, kind=AccessTokenKind.MCP, name="laptop", days=7, allow_write=allow_write, created_by=user
    )


def bearer(raw):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


def rpc(client, raw, method, params=None, *, message_id=1, **headers):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if message_id is not None:
        message["id"] = message_id
    return client.post(
        reverse("mcp"), json.dumps(message), content_type="application/json", **bearer(raw), **headers
    )


def tool_request(client, raw, method, path, data=None):
    arguments = {"path": path}
    if method != "GET":
        arguments.update(method=method, data=data or {})
    response = rpc(
        client, raw, "tools/call", {"name": "get" if method == "GET" else "write", "arguments": arguments}
    )
    assert response.status_code == 200
    result = response.json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    status = int(status.removeprefix("HTTP "))
    assert result["isError"] == (status >= 400)
    return status, json.loads(body)
