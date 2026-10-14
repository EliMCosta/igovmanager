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
