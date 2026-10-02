from __future__ import annotations

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    BackgroundJob,
    Capability,
    Role,
    RoleAssignment,
)
from governance.models import Supplier, TopologyNode
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
)
from integrations.sync import reconcile_mapping, sync_external_item


@pytest.mark.parametrize(
    ("start", "end", "duration"),
    [(None, None, 0), ("2026-01-01", None, 0), ("2026-01-01", "2027-01-01", 12)],
)
def grant_synced_data_operation(user) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="SYNCED_DATA_OPERATOR_TEST",
        defaults={"name": "Synchronized data operator"},
    )
    role.capabilities.add(
        Capability.objects.get(pk="operation.synced-data.read"),
        Capability.objects.get(pk="operation.synced-data.execute"),
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=None)


@pytest.fixture
def glpi_connection():
    return GLPIConnection.objects.create(
        name="GLPI test",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="app",
        user_token="user",
    )


@pytest.mark.django_db
def test_ci_item_types_with_same_external_id_do_not_collide(glpi_connection):
    client = Mock()
    computer = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "Computer",
        {"id": 1, "name": "Server"},
    )
    network = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "NetworkEquipment",
        {"id": 1, "name": "Switch"},
    )
    assert computer.local_id != network.local_id
    assert TopologyNode.objects.filter(external_source=f"GLPI:{glpi_connection.pk}").count() == 2


@pytest.mark.django_db
def test_shared_changes_on_both_sides_create_conflict_and_require_reconciliation(glpi_connection):
    client = Mock()
    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Initial name", "registration_number": "11222333000181"},
    )
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "Name changed locally"
    supplier.save()

    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Name changed in GLPI", "registration_number": "11222333000181"},
    )
    assert mapping.state == SyncState.CONFLICT
    supplier.refresh_from_db()
    assert supplier.legal_name == "Name changed locally"

    reconcile_mapping(mapping, "external", client)
    supplier.refresh_from_db()
    mapping.refresh_from_db()
    assert supplier.legal_name == "Name changed in GLPI"
    assert mapping.state == SyncState.SYNCED
    assert mapping.conflict == {}


@pytest.mark.django_db
@pytest.mark.parametrize("choice", ["local", "external"])
def test_reconciliation_preserves_changes_made_after_conflict(glpi_connection, choice):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save()
    client = Mock()
    initial = {"id": 7, "name": "Original", "registration_number": "11222333000181"}
    mapping = sync_external_item(glpi_connection, client, ExternalEntityType.SUPPLIER, "Supplier", initial)
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "First edit"
    supplier.save()
    mapping = sync_external_item(
        glpi_connection, client, ExternalEntityType.SUPPLIER, "Supplier", {**initial, "name": "Remote"}
    )
    assert mapping.state == SyncState.CONFLICT
    baseline = mapping.baseline_local.copy()
    supplier.legal_name = "Edit after the conflict"
    supplier.save()

    reconciled = reconcile_mapping(mapping, choice, client)

    supplier.refresh_from_db()
    assert supplier.legal_name == "Edit after the conflict"
    assert reconciled.state == SyncState.CONFLICT
    assert reconciled.conflict["local"]["legal_name"] == supplier.legal_name
    assert reconciled.baseline_local == baseline
    client.update.assert_not_called()

    resolved = reconcile_mapping(reconciled, "external", client)
    supplier.refresh_from_db()
    assert resolved.state == SyncState.SYNCED
    assert supplier.legal_name == "Remote"
    # An old in-memory conflict cannot repeat a decision already completed.
    with pytest.raises(ValidationError, match="conciliable conflict"):
        reconcile_mapping(mapping, "external", client)


@pytest.mark.django_db
def test_bidirectional_write_is_read_back_before_baseline_advances(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    remote = Mock()
    initial = {
        "id": 7,
        "name": "Initial name",
        "comment": "Initial trade name",
        "registration_number": "11222333000181",
        "is_deleted": False,
    }
    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        initial,
    )
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.trade_name = "Updated trade name"
    supplier.save()
    remote.get.return_value = {**initial, "comment": "Updated trade name"}

    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        initial,
    )

    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_external["trade_name"] == "Updated trade name"
    remote.update.assert_called_once()
    remote.get.assert_called_once_with("Supplier", "7")


@pytest.mark.django_db
def test_silent_remote_field_rejection_creates_conflict(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    remote = Mock()
    initial = {
        "id": 7,
        "name": "Initial name",
        "comment": "Initial trade name",
        "registration_number": "11222333000181",
        "is_deleted": False,
    }
    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        initial,
    )
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.trade_name = "Value ignored by the remote"
    supplier.save()
    remote.get.return_value = initial

    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        initial,
    )

    assert mapping.state == SyncState.CONFLICT
    assert "did not persist" in mapping.conflict["reason"]
    assert mapping.baseline_external["trade_name"] == "Initial trade name"


@pytest.mark.django_db
def test_mapping_key_includes_external_item_type(glpi_connection):
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CI,
        external_type="Computer",
        external_id="1",
    )
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CI,
        external_type="NetworkEquipment",
        external_id="1",
    )
    assert ExternalMapping.objects.count() == 2


@pytest.mark.django_db
def test_glpi_api_preserves_secrets_and_requires_safe_explicit_reconciliation(
    client, glpi_connection, user_factory
):
    administrator = user_factory(role=Role.ADMIN)
    grant_synced_data_operation(administrator)
    client.force_login(administrator)
    update = client.patch(
        f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/",
        {
            "name": "Updated GLPI test",
            "app_token": "",
            "user_token": "",
        },
        content_type="application/json",
    )
    assert update.status_code == 200
    glpi_connection.refresh_from_db()
    assert glpi_connection.name == "Updated GLPI test"
    assert glpi_connection.app_token == "app"
    assert glpi_connection.user_token == "user"

    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.SUPPLIER,
        external_type="Supplier",
        external_id="99",
        state=SyncState.CONFLICT,
        conflict={
            "reason": "Concurrent changes",
            "local": {"name": "Local version"},
            "external": {"name": "GLPI version"},
        },
    )
    reconcile_url = f"/api/v1/settings/integrations/mappings/{mapping.pk}/reconcile/"
    missing_confirmation = client.post(
        reconcile_url,
        {"choice": "external"},
        content_type="application/json",
    )
    assert missing_confirmation.status_code == 400

    read_only_upload = client.post(
        reconcile_url,
        {"choice": "local", "confirmed": True},
        content_type="application/json",
    )
    assert read_only_upload.status_code == 409
    assert glpi_connection.direction == SyncDirection.READ_ONLY

    accepted = client.post(
        reconcile_url,
        {"choice": "external", "confirmed": True},
        content_type="application/json",
    )
    assert accepted.status_code == 202
    assert BackgroundJob.objects.filter(
        job_type="glpi.reconcile_mapping",
        payload={"mapping_id": str(mapping.pk), "choice": "external"},
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"choice": [], "confirmed": True},
        {"choice": {}, "confirmed": True},
        {"choice": "external", "confirmed": []},
        {"choice": "external", "confirmed": {}},
        {"choice": "external", "confirmed": False},
    ],
)
def test_reconciliation_rejects_malformed_payload_without_queueing(
    client, glpi_connection, user_factory, payload
):
    administrator = user_factory(role=Role.ADMIN)
    grant_synced_data_operation(administrator)
    client.force_login(administrator)
    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        external_type="Supplier",
        external_id="99",
        entity_type=ExternalEntityType.SUPPLIER,
        state=SyncState.CONFLICT,
    )
    response = client.post(
        f"/api/v1/settings/integrations/mappings/{mapping.pk}/reconcile/",
        payload,
        content_type="application/json",
    )
    assert response.status_code == 400
    assert not BackgroundJob.objects.filter(job_type="glpi.reconcile_mapping").exists()
    mapping.refresh_from_db()
    assert mapping.state == SyncState.CONFLICT


@pytest.mark.django_db
def test_disabled_connection_blocks_reconciliation_at_entry_and_execution(
    client, glpi_connection, user_factory
):
    from integrations.jobs import reconcile_mapping_job

    administrator = user_factory(role=Role.ADMIN)
    grant_synced_data_operation(administrator)
    client.force_login(administrator)
    glpi_connection.enabled = False
    glpi_connection.save()
    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        external_type="Supplier",
        external_id="99",
        entity_type=ExternalEntityType.SUPPLIER,
        state=SyncState.CONFLICT,
        conflict={"external": {"name": "Do not import"}},
    )
    response = client.post(
        f"/api/v1/settings/integrations/mappings/{mapping.pk}/reconcile/",
        {"choice": "external", "confirmed": True},
        content_type="application/json",
    )
    assert response.status_code == 409
    response = client.post(
        reverse("management:integration-reconcile", args=[mapping.pk, "external"]),
        {"confirm": "yes"},
    )
    assert response.status_code == 302
    assert not BackgroundJob.objects.filter(job_type="glpi.reconcile_mapping").exists()
    with patch("integrations.jobs.client_for") as factory:
        with pytest.raises(ValidationError, match="disabled"):
            reconcile_mapping_job({"mapping_id": str(mapping.pk), "choice": "external"})
    factory.assert_not_called()
    with pytest.raises(ValidationError, match="disabled"):
        reconcile_mapping(mapping, "external", Mock())
    assert not Supplier.objects.exists()
    mapping.refresh_from_db()
    assert mapping.state == SyncState.CONFLICT


@pytest.mark.django_db
def test_glpi_api_never_serializes_oauth_tokens(client, glpi_connection, user_factory):
    glpi_connection.access_token = "live-access-token"
    glpi_connection.refresh_token = "live-refresh-token"
    glpi_connection.save(update_fields=["access_token", "refresh_token", "updated_at"])
    role = AccessRole.objects.create(
        code="INTEGRATION_VIEWER",
        name="Integrations reader",
        description="Views integrations without changing settings.",
    )
    role.capabilities.add(Capability.objects.get(pk="settings.integrations.read"))
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    client.force_login(user)

    response = client.get("/api/v1/settings/integrations/connections/")

    assert response.status_code == 200
    connection_payload = response.json()["results"][0]
    assert "access_token" not in connection_payload
    assert "refresh_token" not in connection_payload
    assert "app_token" not in connection_payload
    assert "user_token" not in connection_payload


@pytest.mark.django_db
@override_settings(GLPI_ALLOWED_ORIGINS={"https://glpi.example", "https://new-glpi.example"})
@pytest.mark.parametrize("surface", ["api", "web"])
@pytest.mark.parametrize(
    "changed_field",
    ["base_url", "app_token", "user_token", "client_id", "client_secret", "oauth_username", "oauth_password"],
)
def test_glpi_access_change_backfills_history_and_preserves_unchanged_credentials(
    client, glpi_connection, user_factory, unit, monkeypatch, surface, changed_field
):
    from integrations import jobs
    from integrations.glpi import LegacyGLPIClient
    from integrations.operational_models import OperationalRecord

    administrator = user_factory(role=Role.ADMIN)
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    watermark = timezone.now() - timedelta(minutes=15)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.operational_synced_at = watermark
    glpi_connection.access_token = "old-access"
    glpi_connection.refresh_token = "old-refresh"
    glpi_connection.token_expires_at = timezone.now() + timedelta(hours=1)
    if changed_field in {"client_id", "client_secret", "oauth_username", "oauth_password"}:
        glpi_connection.version = GLPIVersion.V11
        glpi_connection.client_id = "old-client"
        glpi_connection.client_secret = "old-secret"
        glpi_connection.oauth_username = "old-user"
        glpi_connection.oauth_password = "old-password"
    glpi_connection.save()
    client.force_login(administrator)

    def edit(values):
        if surface == "api":
            return client.patch(
                f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/",
                values,
                content_type="application/json",
            )
        return client.post(
            reverse("management:integration-edit", args=[glpi_connection.pk]),
            {
                "name": glpi_connection.name,
                "base_url": glpi_connection.base_url,
                "version": glpi_connection.version,
                "api_version": glpi_connection.api_version,
                "client_id": glpi_connection.client_id,
                "oauth_username": glpi_connection.oauth_username,
                "direction": glpi_connection.direction,
                "enabled": "on",
                "supplier_tax_country": glpi_connection.supplier_tax_country,
                "sync_interval_minutes": glpi_connection.sync_interval_minutes,
                "operational_unit": str(unit.pk),
                "operational_owner": str(owner.pk),
                **values,
            },
        )

    # Blank/unchanged credentials, metadata and webhook secrets do not change source access.
    accepted_status = 200 if surface == "api" else 302
    for values in (
        {"name": "Renamed GLPI"},
        {"app_token": "", "user_token": "", "client_secret": "", "oauth_password": ""},
        {"user_token": glpi_connection.user_token},
        {"webhook_secret": "new-webhook-secret"},
    ):
        assert edit(values).status_code == accepted_status
        glpi_connection.refresh_from_db()
        assert glpi_connection.operational_synced_at == watermark
        assert glpi_connection.access_token == "old-access"
        assert glpi_connection.refresh_token == "old-refresh"
        assert glpi_connection.token_expires_at is not None
    rejected = edit({"base_url": "https://new-glpi.example/"})
    assert rejected.status_code == (400 if surface == "api" else 200)
    glpi_connection.refresh_from_db()
    assert glpi_connection.base_url == "https://glpi.example/"
    assert glpi_connection.access_token == "old-access"
    assert glpi_connection.operational_synced_at == watermark

    updates = (
        {
            "base_url": "https://new-glpi.example/",
            "app_token": "new-app",
            "user_token": "new-user",
            "webhook_secret": "new-webhook-secret",
        }
        if changed_field == "base_url"
        else {changed_field: "new-credential"}
    )
    accepted = edit(updates)
    assert accepted.status_code == accepted_status
    glpi_connection.refresh_from_db()
    for field, value in updates.items():
        assert getattr(glpi_connection, field) == value
    assert glpi_connection.access_token == ""
    assert glpi_connection.refresh_token == ""
    assert glpi_connection.token_expires_at is None
    assert glpi_connection.operational_synced_at is None

    remote = LegacyGLPIClient(glpi_connection)

    def listing(item_type, **options):
        if item_type == "Ticket" and not options["is_deleted"]:
            return [
                {
                    "id": 42,
                    "type": 1,
                    "status": 2,
                    "date_mod": (watermark - timedelta(days=10)).isoformat(),
                }
            ]
        return []

    monkeypatch.setattr(remote, "_raw_list", listing)
    monkeypatch.setattr(jobs, "client_for", lambda _: remote)
    result = jobs.sync_connection({"connection_id": str(glpi_connection.pk)})
    assert result == {"processed": 1, "pushed": 0, "failed": 0}
    assert OperationalRecord.objects.get(connection=glpi_connection).external_id == "42"
    glpi_connection.refresh_from_db()
    assert glpi_connection.operational_synced_at > watermark


@pytest.mark.django_db
def test_glpi_connection_tests_ignore_session_cleanup_failure(
    client,
    glpi_connection,
    user_factory,
):
    administrator = user_factory(role=Role.ADMIN)
    remote = Mock()
    remote.test_connection.return_value = None
    remote.close.side_effect = RuntimeError("killSession unavailable")
    client.force_login(administrator)

    with patch("integrations.services.client_for", return_value=remote):
        api_response = client.post(
            f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/test/",
            content_type="application/json",
        )
    with patch("integrations.services.client_for", return_value=remote):
        web_response = client.post(reverse("management:integration-test", args=[glpi_connection.pk]))
    remote.test_connection.side_effect = RuntimeError("invalid credentials")
    with patch("integrations.services.client_for", return_value=remote):
        failed_response = client.post(
            f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/test/",
            content_type="application/json",
        )

    assert api_response.status_code == 200
    assert api_response.json() == {"connected": True}
    assert web_response.status_code == 302
    assert failed_response.status_code == 400
    assert remote.close.call_count == 3
    glpi_connection.refresh_from_db()
    assert glpi_connection.last_error == "invalid credentials"


@pytest.mark.django_db
@pytest.mark.parametrize("channel", ["web", "api"])
def test_connection_test_records_same_audit_and_handles_client_creation_failure(
    client,
    glpi_connection,
    user_factory,
    channel,
):
    from core.models import AuditEvent

    actor = user_factory(role=Role.ADMIN)
    client.force_login(actor)
    url = (
        reverse("management:integration-test", args=[glpi_connection.pk])
        if channel == "web"
        else f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/test/"
    )
    with patch("integrations.services.client_for", return_value=Mock()) as factory:
        response = client.post(url)
    assert response.status_code == (302 if channel == "web" else 200)
    factory.return_value.close.assert_called_once()
    event = AuditEvent.objects.get(action="GLPI_CONNECTION_TESTED", object_id=str(glpi_connection.pk))
    assert event.actor_id == actor.pk
    assert event.source == channel.upper()
    assert str(event.request_id) == response.headers["X-Request-ID"]
    assert event.after == {"success": True, "version": glpi_connection.version}

    with patch("integrations.services.client_for", side_effect=ValidationError("Invalid origin")):
        response = client.post(url)
    assert response.status_code == (302 if channel == "web" else 400)
    glpi_connection.refresh_from_db()
    assert "Invalid origin" in glpi_connection.last_error
    assert (
        AuditEvent.objects.filter(action="GLPI_CONNECTION_TESTED", object_id=str(glpi_connection.pk)).count()
        == 1
    )
