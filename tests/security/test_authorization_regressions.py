"""Regressions for the 2026-09-26 authorization review."""

from uuid import UUID

import pytest
from django.urls import reverse

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.models import ConfigurationItem, RelationKind, Service, ServiceType, TopologyEdge
from tests.support.project_workspace import make_project_setup
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from tests.support.releases import release_setup as _fixture_release_setup

release_actor = _fixture_release_actor
release_reviewer = _fixture_release_reviewer
release_setup = _fixture_release_setup

PK = UUID("12345678-1234-4234-8234-123456789abc")


@pytest.mark.django_db
def test_risk_policy_list_requires_governance_read_in_some_unit(client, unit, user_factory):
    url = reverse("management:risk-policy-list")
    for denied in (user_factory(role=None), user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)):
        client.force_login(denied)
        assert client.get(url).status_code == 403
    client.force_login(user_factory(role=Role.VIEWER, unit=unit))
    assert client.get(url).status_code == 200
    assert url in client.get(reverse("management:risk-list")).content.decode()


def _dependency(unit, suffix):
    service = Service.objects.create(
        name=f"Serviço {suffix}", service_type=ServiceType.BUSINESS, description="Final.", unit=unit
    )
    component = ConfigurationItem.objects.create(name=f"Componente {suffix}", description="Base.", unit=unit)
    TopologyEdge.objects.create(
        source=service.topology_node, target=component.topology_node, relation=RelationKind.DEPENDS_ON
    )


@pytest.mark.django_db
def test_topology_export_only_includes_units_with_export_grant(client, unit, other_unit, user_factory):
    _dependency(unit, "exportável")
    _dependency(other_unit, "somente leitura")
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    RoleAssignment.objects.create(user=user, role_id=Role.VIEWER, unit=other_unit)
    client.force_login(user)

    response = client.get(reverse("management:topology-matrix-export"))

    content = b"".join(response.streaming_content).decode("utf-8-sig")
    assert "Componente exportável" in content
    assert "Componente somente leitura" not in content


@pytest.mark.django_db
def test_release_artifact_download_requires_export(client, unit, user_factory, release_setup):
    version = release_setup["new"]
    client.force_login(user_factory(role=Role.VIEWER, unit=unit))
    assert client.get(reverse("management:release-version-download", args=[version.pk])).status_code == 403
    assert client.get(f"/api/v1/management/versions/{version.pk}/download/").status_code == 403
    client.force_login(release_setup["actor"])
    # The actor passes authorization and reaches the missing-file check.
    assert client.get(reverse("management:release-version-download", args=[version.pk])).status_code == 404


@pytest.mark.django_db
def test_release_forms_require_write_permission_before_listing_users(
    client, unit, user_factory, release_actor
):
    url = reverse("management:release-create", args=["releases"])
    for denied in (user_factory(role=None), user_factory(role=Role.VIEWER, unit=unit)):
        client.force_login(denied)
        assert client.get(url).status_code == 403
    client.force_login(release_actor)
    assert client.get(url).status_code == 200


@pytest.mark.django_db
def test_administrator_role_never_lists_projects_even_with_legacy_business_rows(client, user_factory):
    make_project_setup(user_factory)
    admin = user_factory(role=Role.ADMIN)
    # Model validation now forbids this; it simulates a row left over from the legacy catalog.
    AccessRole.capabilities.through.objects.create(
        accessrole_id=Role.ADMIN, capability=Capability.objects.get(code="portfolio.projects.read")
    )
    client.force_login(admin)

    response = client.get("/api/v1/portfolio/projects/")

    assert response.status_code == 200
    assert response.json()["count"] == 0


@pytest.mark.django_db
def test_integration_operations_require_global_integration_management(client, user_factory):
    base = "/api/v1/settings/integrations/connections/"
    client.force_login(user_factory(role=Role.VIEWER))
    assert client.get(base).status_code == 403
    client.force_login(user_factory(role=Role.AUDITOR))
    assert client.get(base).status_code == 200
    # A global read-only auditor cannot trigger operations or rotate webhook secrets.
    for url in (
        f"{base}{PK}/sync/",
        f"{base}{PK}/test/",
        f"/api/v1/settings/integrations/webhook-subscriptions/{PK}/rotate/",
    ):
        assert client.post(url).status_code == 403, url


def _custom_role(code, capability):
    from core.access_control import granular_codes_for_capability

    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.add(*Capability.objects.filter(code__in=granular_codes_for_capability(capability)))
    return role


@pytest.mark.django_db
def test_service_management_api_update_requires_rights_in_the_current_unit(
    client, unit, other_unit, user_factory
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import CapabilityCode
    from governance.models import ChangePolicy

    user = user_factory(role=None)
    RoleAssignment.objects.create(
        user=user, role=_custom_role("TEST_CHANGES", CapabilityCode.CHANGES_MANAGE), unit=unit
    )
    # Reviewers may read another unit's draft policies without managing them.
    RoleAssignment.objects.create(
        user=user, role=_custom_role("TEST_REVIEW", CapabilityCode.CHANGES_REVIEW), unit=other_unit
    )
    policy = ChangePolicy.objects.create(
        title="Rotina",
        unit=other_unit,
        owner=user,
        code="ROTINA",
        revision=1,
        valid_from=timezone.now(),
        valid_until=timezone.now() + timedelta(days=30),
        max_risk_score=10,
        max_duration_minutes=60,
        max_uses=1,
        preconditions="Backup",
        test_plan="Teste",
        rollback_plan="Restaurar",
        review_due=timezone.localdate() + timedelta(days=20),
    )
    client.force_login(user)
    url = f"/api/v1/management/service-management/policies/{policy.pk}/"
    assert client.get(url).status_code == 200

    response = client.patch(url, {"unit": str(unit.pk)}, content_type="application/json")

    assert response.status_code == 403, response.content.decode()
    policy.refresh_from_db()
    assert policy.unit == other_unit
