from __future__ import annotations

import pytest
from django.test import RequestFactory
from django.urls import resolve

from core.context_processors import navigation_context
from core.models import AuditEvent, CapabilityCode, Role
from core.permissions import (
    CapabilityGrants,
    globally_scoped,
    has_any_capability,
    read_capability_snapshot,
)
from governance.forms import GLPIConnectionForm
from integrations.api import GLPIConnectionViewSet
from integrations.models import GLPIConnection, GLPIVersion
from tests.support.access_tokens import bearer, service_token

pytestmark = pytest.mark.django_db


def _nav_context_for(user):
    path = "/manage/"
    request = RequestFactory().get(path)
    request.user = user
    request.resolver_match = resolve(path)
    return navigation_context(request)


def test_navigation_context_aliases_match_granular_capability_actions(user_factory):
    # Read-only roles must not receive write/publish/execute aliases in template context.
    for role in (Role.VIEWER, Role.AUDITOR):
        ctx = _nav_context_for(user_factory(role=role))
        for forbidden in (
            CapabilityCode.ACQUISITION_CATALOG_PUBLISH,
            CapabilityCode.ACQUISITION_CATALOG_RECONCILE,
            CapabilityCode.ACQUISITION_CONDITIONS,
            CapabilityCode.ACQUISITION_CONSUMPTION,
            CapabilityCode.ACQUISITION_OPERATIONS,
            CapabilityCode.ACQUISITION_REVERSALS,
            CapabilityCode.COMPLIANCE_VIEW,
        ):
            assert forbidden not in ctx["capabilities"], f"{role} leaked {forbidden}"
            assert forbidden not in ctx["global_capabilities"], f"{role} leaked global {forbidden}"
        assert ctx["show_compliance_navigation"] is True

    # Contract manager must not receive inspector-only consumption or catalog publish/execute aliases.
    cm_ctx = _nav_context_for(user_factory(role=Role.CONTRACT_MANAGER))
    for forbidden in (
        CapabilityCode.ACQUISITION_CONSUMPTION,
        CapabilityCode.ACQUISITION_CATALOG_PUBLISH,
        CapabilityCode.ACQUISITION_CATALOG_RECONCILE,
    ):
        assert forbidden not in cm_ctx["capabilities"]
        assert forbidden not in cm_ctx["global_capabilities"]

    # Specialized roles must retain the legacy aliases mapped in LEGACY_CAPABILITY_ACTIONS.
    fe_ctx = _nav_context_for(user_factory(role=Role.FINANCIAL_EXECUTOR))
    assert CapabilityCode.FINANCIAL_EXECUTE in fe_ctx["capabilities"]
    assert CapabilityCode.FINANCIAL_EXECUTE in fe_ctx["global_capabilities"]

    po_ctx = _nav_context_for(user_factory(role=Role.PAYMENT_OFFICER))
    assert CapabilityCode.FINANCIAL_PAY in po_ctx["capabilities"]
    assert CapabilityCode.FINANCIAL_PAY in po_ctx["global_capabilities"]

    gm_ctx = _nav_context_for(user_factory(role=Role.GOVERNANCE_MANAGER))
    assert CapabilityCode.SCF_CATALOG_TRANSLATIONS in gm_ctx["capabilities"]
    assert CapabilityCode.SCF_CATALOG_TRANSLATIONS in gm_ctx["global_capabilities"]


def test_access_token_touch_skips_audit_events_and_handles_non_ip_peer(client, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import AccessToken

    owner = user_factory(role=Role.ADMIN)
    token, raw = service_token(owner)
    assert token.last_used_at is None

    before_updates = AuditEvent.objects.filter(
        object_type="core.accesstoken", object_id=str(token.pk), action="UPDATE"
    ).count()

    # Read request with valid IP updates telemetry without emitting a spurious UPDATE AuditEvent.
    response = client.get("/api/v1/portfolio/suppliers/", REMOTE_ADDR="127.0.0.1", **bearer(raw))
    assert response.status_code == 200
    token.refresh_from_db()
    assert token.last_used_at is not None
    assert token.last_used_ip == "127.0.0.1"
    assert (
        AuditEvent.objects.filter(
            object_type="core.accesstoken", object_id=str(token.pk), action="UPDATE"
        ).count()
        == before_updates
    )

    # Reset debounce window and send a request with a non-IP peer (e.g. testclient / unix socket).
    AccessToken.objects.filter(pk=token.pk).update(last_used_at=timezone.now() - timedelta(minutes=5))
    mid_updates = AuditEvent.objects.filter(
        object_type="core.accesstoken", object_id=str(token.pk), action="UPDATE"
    ).count()
    response = client.get("/api/v1/portfolio/suppliers/", REMOTE_ADDR="testclient", **bearer(raw))
    assert response.status_code == 200
    token.refresh_from_db()
    assert token.last_used_ip is None
    assert (
        AuditEvent.objects.filter(
            object_type="core.accesstoken", object_id=str(token.pk), action="UPDATE"
        ).count()
        == mid_updates
    )

    # Lifecycle mutations (e.g. revocation) remain audited.
    token.revoke(owner)
    assert (
        AuditEvent.objects.filter(
            object_type="core.accesstoken", object_id=str(token.pk), action="UPDATE"
        ).count()
        == mid_updates + 1
    )


def test_has_any_capability_allows_admin_for_mixed_config_and_business_checks(user_factory):
    admin = user_factory(role=Role.ADMIN)

    # Live ORM path:
    assert has_any_capability(admin, "settings.users.read")
    assert not has_any_capability(admin, "governance.strategy.read")
    assert has_any_capability(admin, "settings.users.read", "governance.strategy.read")
    assert globally_scoped(admin, roles=("settings.users.read", "governance.strategy.read"))
    assert not globally_scoped(admin, roles=("governance.strategy.read",))

    # Cached read-request snapshot path:
    with read_capability_snapshot(admin, enabled=True):
        assert has_any_capability(admin, "settings.users.read")
        assert not has_any_capability(admin, "governance.strategy.read")
        assert has_any_capability(admin, "settings.users.read", "governance.strategy.read")
        assert globally_scoped(admin, roles=("settings.users.read", "governance.strategy.read"))
        assert not globally_scoped(admin, roles=("governance.strategy.read",))

    # CapabilityGrants retains configuration access while denying business access.
    grants = CapabilityGrants(admin)
    assert grants.allows(CapabilityCode.SETTINGS_USERS_MANAGE, "read")
    assert not grants.allows(CapabilityCode.GOVERNANCE_MANAGE, "read")


def test_glpi_connection_api_and_form_report_supplier_tax_country_errors(client, user_factory, settings):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi.example.gov"}
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    payload = {
        "name": "GLPI Tax Check",
        "base_url": "https://glpi.example.gov/apirest.php",
        "supplier_tax_country": "ZZ",
        "version": GLPIVersion.V10,
        "app_token": "app-token-secret",
        "user_token": "user-token-secret",
    }
    response = client.post("/api/v1/settings/integrations/glpi/", payload, content_type="application/json")
    assert response.status_code == 400
    detail = response.json()["error"]["detail"]
    assert "supplier_tax_country" in detail
    assert "tax_country" not in detail

    form = GLPIConnectionForm(
        data={
            **payload,
            "api_version": "v2.3",
            "direction": "READ_ONLY",
            "sync_interval_minutes": 15,
        }
    )
    assert not form.is_valid()
    assert "supplier_tax_country" in form.errors
    assert "__all__" not in form.errors


def test_glpi_connection_perform_update_revalidates_against_locked_row(
    client, user_factory, unit, settings, monkeypatch
):
    settings.GLPI_ALLOWED_ORIGINS = {"https://glpi-a.example.gov", "https://glpi-b.example.gov"}
    admin = user_factory(role=Role.ADMIN)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(admin)

    connection = GLPIConnection.objects.create(
        name="GLPI Race",
        base_url="https://glpi-a.example.gov/apirest.php",
        supplier_tax_country="BR",
        version=GLPIVersion.V10,
        app_token="secret-app-1",
        user_token="secret-user-1",
    )

    # Case 1: Concurrent transaction sets operational_unit + operational_owner after get_object()
    # and before perform_update() acquires select_for_update(). A stale PATCH setting
    # operational_owner=None must fail validation instead of saving an invalid half-configured row.
    original_perform_update = GLPIConnectionViewSet.perform_update

    def race_set_operational(self, serializer):
        GLPIConnection.objects.filter(pk=connection.pk).update(
            operational_unit=unit,
            operational_owner=owner,
        )
        return original_perform_update(self, serializer)

    monkeypatch.setattr(GLPIConnectionViewSet, "perform_update", race_set_operational)
    patch_response = client.patch(
        f"/api/v1/settings/integrations/glpi/{connection.pk}/",
        {"operational_owner": None},
        content_type="application/json",
    )
    assert patch_response.status_code == 400
    connection.refresh_from_db()
    assert connection.operational_unit_id == unit.pk
    assert connection.operational_owner_id == owner.pk

    # Case 2: Concurrent transaction changes base_url + secrets after get_object() and before
    # perform_update(). A stale PUT carrying the old base_url without secrets must fail
    # endpoint_identity_changed retyping instead of redirecting the new secrets back to the old URL.
    def race_change_endpoint(self, serializer):
        GLPIConnection.objects.filter(pk=connection.pk).update(
            base_url="https://glpi-b.example.gov/apirest.php",
            app_token="secret-app-2",
            user_token="secret-user-2",
        )
        return original_perform_update(self, serializer)

    monkeypatch.setattr(GLPIConnectionViewSet, "perform_update", race_change_endpoint)
    put_response = client.put(
        f"/api/v1/settings/integrations/glpi/{connection.pk}/",
        {
            "name": "GLPI Race",
            "base_url": "https://glpi-a.example.gov/apirest.php",
            "supplier_tax_country": "BR",
            "version": GLPIVersion.V10,
            "api_version": "v2.3",
            "direction": "READ_ONLY",
            "enabled": True,
            "verify_tls": True,
            "sync_interval_minutes": 15,
            "operational_unit": str(unit.pk),
            "operational_owner": owner.pk,
        },
        content_type="application/json",
    )
    assert put_response.status_code == 400
    connection.refresh_from_db()
    assert connection.base_url == "https://glpi-b.example.gov/apirest.php"
