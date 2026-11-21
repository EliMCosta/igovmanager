from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection as db
from django.db import connections, transaction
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
from integrations import sync
from integrations.jobs import _sync_item, process_webhook
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
    WebhookEvent,
    WebhookState,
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
        supplier_tax_country="BR",
    )


@pytest.mark.django_db
def test_glpi_connection_has_no_default_tax_country_and_requires_one(glpi_connection):
    assert not GLPIConnection._meta.get_field("supplier_tax_country").has_default()
    glpi_connection.supplier_tax_country = ""
    with pytest.raises(ValidationError) as exc:
        glpi_connection.full_clean()
    assert "supplier_tax_country" in exc.value.message_dict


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


@pytest.mark.django_db(transaction=True)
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


class _SupplierPeer:
    def __init__(self):
        self.item = {"id": 7, "name": "Initial", "registration_number": "11222333000181"}
        self.updates = 0
        self.on_get = lambda: None

    def update(self, item_type, external_id, payload):
        self.updates += 1
        self.item.update(payload)

    def get(self, item_type, external_id):
        self.on_get()
        return deepcopy(self.item)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "edit_timing",
    ["after_commit", pytest.param("during_apply", marks=pytest.mark.postgres)],
)
def test_webhook_preserves_a_local_edit_after_applying_external_changes(glpi_connection, edit_timing):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save()
    peer = _SupplierPeer()
    mapping = sync_external_item(glpi_connection, peer, "SUPPLIER", "Supplier", deepcopy(peer.item))
    peer.item["name"] = "Remote edit"
    event = WebhookEvent.objects.create(
        connection=glpi_connection,
        delivery_id="supplier-edit",
        payload={"itemtype": "Supplier", "id": 7},
    )
    apply_external = sync.apply_external
    editor_started = Event()
    editor_pids = []
    edits = []

    def edit_local():
        try:
            if edit_timing == "during_apply":
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    editor_pids.append(cursor.fetchone()[0])
            editor_started.set()
            supplier = Supplier.objects.get(pk=mapping.local_id)
            supplier.legal_name = "Local edit"
            supplier.save()
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def apply_with_concurrent_edit(*args, **kwargs):
            item = apply_external(*args, **kwargs)
            if edit_timing == "after_commit":
                # Portable interleaving: edit as soon as the transaction holding the row ends.
                transaction.on_commit(lambda: pool.submit(edit_local).result(timeout=20))
            else:
                # On PostgreSQL, start a real writer while the webhook still owns the row lock.
                edit = pool.submit(edit_local)
                edits.append(edit)
                assert editor_started.wait(timeout=10)
                deadline = monotonic() + 10
                while not edit.done():
                    with db.cursor() as cursor:
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", editor_pids)
                        if cursor.fetchone()[0]:
                            break
                    assert monotonic() < deadline, "Concurrent edit neither committed nor blocked"
                    sleep(0.01)
            return item

        with (
            patch("integrations.jobs.client_for", return_value=peer),
            patch("integrations.jobs.close_client"),
            patch.object(sync, "apply_external", side_effect=apply_with_concurrent_edit),
        ):
            process_webhook({"event_id": event.pk})
        for edit in edits:
            edit.result(timeout=20)

    event.refresh_from_db()
    mapping.refresh_from_db()
    assert event.state == WebhookState.PROCESSED
    assert Supplier.objects.get(pk=mapping.local_id).legal_name == "Local edit"
    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_local["legal_name"] == mapping.baseline_external["legal_name"] == "Remote edit"
    assert _sync_item(glpi_connection, peer, "SUPPLIER", "Supplier", "7", deepcopy(peer.item), peer)
    mapping.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_local == mapping.baseline_external
    assert mapping.baseline_local["legal_name"] == peer.item["name"] == "Local edit"
    assert peer.updates == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("edit_during", ["readback", "finalization"])
def test_normal_sync_does_not_acknowledge_an_unsent_local_edit(glpi_connection, edit_during):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save()
    peer = _SupplierPeer()
    mapping = sync_external_item(glpi_connection, peer, "SUPPLIER", "Supplier", peer.item)
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "First edit"
    supplier.save()

    def edit_again():
        supplier.legal_name = "Second edit"
        supplier.save()

    mark_synced = ExternalMapping.mark_synced

    def edit_before_saving_baselines(instance, local, external):
        edit_again()
        mark_synced(instance, local, external)

    if edit_during == "readback":
        peer.on_get = edit_again
    with patch.object(
        ExternalMapping,
        "mark_synced",
        edit_before_saving_baselines if edit_during == "finalization" else mark_synced,
    ):
        mapping = sync_external_item(glpi_connection, peer, "SUPPLIER", "Supplier", deepcopy(peer.item))
    peer.on_get = lambda: None
    assert peer.item["name"] == "First edit"
    assert mapping.baseline_local["legal_name"] != "Second edit"
    if edit_during == "readback":
        assert mapping.state == SyncState.CONFLICT
        assert mapping.conflict["local"]["legal_name"] == "Second edit"
        assert mapping.conflict["external"]["legal_name"] == "First edit"
        reconcile_mapping(mapping, "local", peer)
    else:
        # Even an edit after the final check still differs from the confirmed baseline.
        sync_external_item(glpi_connection, peer, "SUPPLIER", "Supplier", deepcopy(peer.item))
    supplier.refresh_from_db()
    mapping.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_local == mapping.baseline_external
    assert peer.item["name"] == supplier.legal_name == "Second edit"
    assert peer.updates == 2


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_poll_preserves_an_edit_committed_on_another_connection_during_readback(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save()
    peer = _SupplierPeer()
    assert _sync_item(glpi_connection, peer, "SUPPLIER", "Supplier", "7", deepcopy(peer.item), peer)
    mapping = glpi_connection.mappings.get(external_id="7")
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "First edit"
    supplier.save()
    with db.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        poll_pid = cursor.fetchone()[0]

    def concurrent_edit():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                editor_pid = cursor.fetchone()[0]
            editable = Supplier.objects.get(pk=supplier.pk)
            editable.legal_name = "Second edit"
            editable.save()
            assert editor_pid != poll_pid
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        peer.on_get = lambda: pool.submit(concurrent_edit).result(timeout=20)
        assert _sync_item(glpi_connection, peer, "SUPPLIER", "Supplier", "7", deepcopy(peer.item), peer)
    peer.on_get = lambda: None
    assert _sync_item(glpi_connection, peer, "SUPPLIER", "Supplier", "7", deepcopy(peer.item), peer)
    mapping.refresh_from_db()
    supplier.refresh_from_db()
    assert supplier.legal_name == "Second edit" and peer.item["name"] == "First edit"
    assert mapping.state == SyncState.CONFLICT
    assert mapping.conflict["local"]["legal_name"] == supplier.legal_name
    assert mapping.conflict["external"]["legal_name"] == peer.item["name"]
    assert mapping.baseline_local["legal_name"] == "Initial"
    reconcile_mapping(mapping, "local", peer)
    mapping.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert peer.item["name"] == "Second edit"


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
        f"/api/v1/settings/integrations/glpi/{glpi_connection.pk}/",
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
        payload__mapping_id=str(mapping.pk),
        payload__choice="external",
        payload__resolution_id=ExternalMapping.objects.get(pk=mapping.pk).reconciliation["id"],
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

    response = client.get("/api/v1/settings/integrations/glpi/")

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
                f"/api/v1/settings/integrations/glpi/{glpi_connection.pk}/",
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
            f"/api/v1/settings/integrations/glpi/{glpi_connection.pk}/test/",
            content_type="application/json",
        )
    with patch("integrations.services.client_for", return_value=remote):
        web_response = client.post(reverse("management:integration-test", args=[glpi_connection.pk]))
    remote.test_connection.side_effect = RuntimeError("invalid credentials")
    with patch("integrations.services.client_for", return_value=remote):
        failed_response = client.post(
            f"/api/v1/settings/integrations/glpi/{glpi_connection.pk}/test/",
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
        else f"/api/v1/settings/integrations/glpi/{glpi_connection.pk}/test/"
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


class _GLPIStore:
    """GLPI double that stores created suppliers and reads them back; ``refuse`` names it rejects."""

    def __init__(self, listed=(), refuse=()):
        self.listed, self.refuse, self.created, self.store = list(listed), set(refuse), [], {}

    def list(self, item_type, **kwargs):
        return self.listed if item_type == "Supplier" else []

    def create(self, item_type, payload):
        from integrations.glpi import GLPIError

        if payload["name"] in self.refuse:
            raise GLPIError("GLPI legacy API returned HTTP 400.")
        external_id = str(100 + len(self.created))
        self.created.append(payload)
        self.store[external_id] = {"id": external_id, **payload}
        return {"id": external_id}

    def get(self, item_type, external_id):
        return self.store[external_id]


def _block(supplier):
    supplier.status = "BLOCKED"
    supplier.sanction = "BARRED"
    supplier.sanction_reason = "Fraud in a previous bid"
    supplier.sanction_reference = "PROC-1"
    supplier.save()


def _assert_still_blocked(supplier):
    supplier.refresh_from_db()
    assert supplier.status == "BLOCKED"
    assert (supplier.sanction, supplier.sanction_reason, supplier.sanction_reference) == (
        "BARRED",
        "Fraud in a previous bid",
        "PROC-1",
    )


@pytest.mark.django_db
def test_glpi_sync_never_lifts_a_local_supplier_block(glpi_connection):
    initial = {"id": 7, "name": "Acme", "registration_number": "11222333000181"}
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", initial)
    supplier = Supplier.objects.get(pk=mapping.local_id)
    _block(supplier)

    # GLPI only knows active and inactive: the block is not a shared change on a read-only connection.
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", initial)
    assert mapping.state == SyncState.SYNCED
    _assert_still_blocked(supplier)

    mapping = sync_external_item(
        glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", {**initial, "is_deleted": True}
    )
    assert mapping.state == SyncState.SYNCED
    _assert_still_blocked(supplier)

    supplier.legal_name = "Acme renamed locally"
    supplier.save()
    mapping = sync_external_item(
        glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", {**initial, "name": "Acme GLPI"}
    )
    assert mapping.state == SyncState.CONFLICT
    reconcile_mapping(mapping, "external", None)
    _assert_still_blocked(supplier)
    assert supplier.legal_name == "Acme GLPI"


@pytest.mark.django_db
def test_reconciling_to_glpi_takes_its_spelling_of_the_tax_identifier(glpi_connection):
    supplier = Supplier.objects.create(legal_name="Acme", tax_id="12.345.678/0001-90", tax_country="BR")
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.SUPPLIER,
        external_type="Supplier",
        external_id="7",
        local_id=supplier.pk,
    )
    item = {"id": 7, "name": "Acme", "registration_number": "12345678000190"}
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", item)
    assert mapping.state == SyncState.CONFLICT

    mapping = reconcile_mapping(ExternalMapping.objects.get(pk=mapping.pk), "external", None)

    supplier.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert (supplier.tax_id, supplier.tax_country) == ("12345678000190", "BR")


def _sync_run(connection, remote):
    from integrations.jobs import sync_connection

    with patch("integrations.jobs.client_for", return_value=remote), patch("integrations.jobs.close_client"):
        result = sync_connection({"connection_id": str(connection.pk)})
    connection.refresh_from_db()
    return result


@pytest.mark.django_db
def test_push_sends_a_blocked_supplier_as_active_and_one_refusal_does_not_stop_the_rest(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    for name in ("A Active", "B Blocked", "C Refused", "D Active"):
        Supplier.objects.create(legal_name=name)
    blocked = Supplier.objects.get(legal_name="B Blocked")
    _block(blocked)
    remote = _GLPIStore(refuse={"C Refused"})

    # A supplier GLPI keeps refusing counts as a failed record; the run still completes.
    assert _sync_run(glpi_connection, remote) == {"processed": 0, "pushed": 3, "failed": 1}
    assert glpi_connection.last_sync_at and "1 GLPI records failed" in glpi_connection.last_error
    # No mapping exists for the refused supplier, so the connection error names it.
    assert "C Refused: GLPI legacy API returned HTTP 400." in glpi_connection.last_error
    assert [(payload["name"], payload["is_deleted"]) for payload in remote.created] == [
        ("A Active", False),
        ("B Blocked", False),
        ("D Active", False),
    ]
    assert ExternalMapping.objects.get(local_id=blocked.pk).state == SyncState.SYNCED
    _assert_still_blocked(blocked)
    assert not ExternalMapping.objects.filter(
        local_id=Supplier.objects.get(legal_name="C Refused").pk
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("failing_step", ["read_back", "mapping_save"])
def test_a_supplier_glpi_created_but_could_not_be_confirmed_keeps_its_mapping_in_error(
    glpi_connection, failing_step
):
    from contextlib import nullcontext

    from integrations.glpi import GLPIError

    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    supplier = Supplier.objects.create(legal_name="Acme")
    remote = _GLPIStore()
    if failing_step == "read_back":
        remote.get = Mock(side_effect=GLPIError("GLPI legacy API returned HTTP 503."))
        failure = nullcontext()
    else:
        failure = patch.object(ExternalMapping, "mark_synced", side_effect=RuntimeError("database is gone"))

    with failure:
        result = _sync_run(glpi_connection, remote)

    assert result == {"processed": 0, "pushed": 0, "failed": 1}
    mapping = ExternalMapping.objects.get(connection=glpi_connection, local_id=supplier.pk)
    assert (mapping.external_id, mapping.state) == ("100", SyncState.ERROR)
    assert mapping.last_error and glpi_connection.last_sync_at


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("local_tax_id", "glpi_name", "state"),
    [
        ("11222333000181", "Acme Ltd", SyncState.SYNCED),
        ("11.222.333/0001-81", "Acme Ltd", SyncState.CONFLICT),
        ("11222333000181", "ACME LTD", SyncState.CONFLICT),
    ],
)
def test_glpi_supplier_links_to_the_local_supplier_with_its_tax_identifier(
    glpi_connection, local_tax_id, glpi_name, state
):
    from integrations.jobs import sync_connection

    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    local = Supplier.objects.create(legal_name="Acme Ltd", tax_id=local_tax_id, tax_country="BR")
    Supplier.objects.create(legal_name="Other Co")
    remote = _GLPIStore(listed=[{"id": 7, "name": glpi_name, "registration_number": "11222333000181"}])

    with patch("integrations.jobs.client_for", return_value=remote), patch("integrations.jobs.close_client"):
        result = sync_connection({"connection_id": str(glpi_connection.pk)})

    mapping = ExternalMapping.objects.get(connection=glpi_connection, external_id="7")
    assert (mapping.local_id, mapping.state) == (local.pk, state)
    assert result["failed"] == 0
    assert [payload["name"] for payload in remote.created] == ["Other Co"]
    assert Supplier.objects.count() == 2
    local.refresh_from_db()
    assert local.legal_name == "Acme Ltd"


@pytest.mark.django_db
def test_push_skips_a_local_supplier_glpi_already_lists(glpi_connection):
    from integrations.sync import push_unmapped

    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    Supplier.objects.create(legal_name="Acme Ltd", tax_id="11.222.333/0001-81", tax_country="BR")
    remote = _GLPIStore()

    pushed = push_unmapped(
        glpi_connection,
        remote,
        max_items=0,
        glpi_suppliers=[{"id": 7, "registration_number": "11222333000181"}],
    )

    assert pushed == (0, 0, []) and remote.created == []


@pytest.mark.django_db
@pytest.mark.parametrize("refused", [True, False])
def test_supplier_push_counts_failed_and_successful_attempts_toward_the_limit(glpi_connection, refused):
    from integrations.glpi import GLPIError
    from integrations.sync import push_unmapped

    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    for name in ("A Supplier", "B Supplier", "C Supplier"):
        Supplier.objects.create(legal_name=name)
    remote = _GLPIStore(refuse={"A Supplier"} if refused else set())
    with patch.object(remote, "create", wraps=remote.create) as sends:
        with pytest.raises(GLPIError, match="total budget"):
            push_unmapped(glpi_connection, remote, max_items=1)
    assert sends.call_count == 1
    assert len(remote.created) == (0 if refused else 1)


@pytest.mark.django_db
def test_a_mapping_in_error_clears_once_it_syncs(glpi_connection):
    item = {"id": 7, "name": "Acme", "registration_number": "11222333000181"}
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", item)
    ExternalMapping.objects.filter(pk=mapping.pk).update(state=SyncState.ERROR, last_error="Earlier failure")

    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", item)

    mapping.refresh_from_db()
    assert (mapping.state, mapping.last_error) == (SyncState.SYNCED, "")

    ticket = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.TICKET,
        external_type="Ticket",
        external_id="9",
        state=SyncState.ERROR,
        last_error="Earlier failure",
    )
    with patch("integrations.operations.import_record"):
        sync_external_item(glpi_connection, None, ExternalEntityType.TICKET, "Ticket", {"id": 9})
    ticket.refresh_from_db()
    assert (ticket.state, ticket.last_error) == (SyncState.SYNCED, "")


@pytest.mark.django_db
def test_glpi_sync_edits_a_legacy_block_without_a_sanctioning_process(glpi_connection):
    initial = {"id": 7, "name": "Acme", "registration_number": "11222333000181"}
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", initial)
    supplier = Supplier.objects.get(pk=mapping.local_id)
    Supplier.objects.filter(pk=supplier.pk).update(
        status="BLOCKED", sanction="BARRED", sanction_reason="Fraud in a previous bid"
    )

    mapping = sync_external_item(
        glpi_connection, None, ExternalEntityType.SUPPLIER, "Supplier", {**initial, "name": "Acme Renamed"}
    )

    supplier.refresh_from_db()
    assert mapping.state == SyncState.SYNCED
    assert (supplier.legal_name, supplier.status) == ("Acme Renamed", "BLOCKED")


@pytest.mark.django_db
@pytest.mark.parametrize("bad_id", ["../users", "1/2", "abc", " 12/3 ", True])
def test_sync_external_item_rejects_non_numeric_or_traversal_external_ids(glpi_connection, bad_id):
    from integrations.glpi import GLPIError

    with pytest.raises(GLPIError):
        sync_external_item(
            glpi_connection,
            None,
            ExternalEntityType.CI,
            "Computer",
            {"id": bad_id, "name": "Unsafe"},
        )

    assert not ExternalMapping.objects.filter(connection=glpi_connection).exists()
    assert not TopologyNode.objects.exists()


@pytest.mark.django_db
def test_sync_external_item_normalizes_whitespace_id_and_zero_for_operational_records(
    glpi_connection, unit, user_factory
):
    from integrations.operational_models import OperationalRecord

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    first = sync_external_item(
        glpi_connection,
        None,
        ExternalEntityType.TICKET,
        "Ticket",
        {"id": " 123 ", "type": 1, "name": "Whitespace ticket", "status": 2},
    )
    second = sync_external_item(
        glpi_connection,
        None,
        ExternalEntityType.TICKET,
        "Ticket",
        {"id": "123", "type": 1, "name": "Whitespace ticket", "status": 3},
    )
    assert first.pk == second.pk
    assert second.external_id == "123"
    assert second.state == SyncState.SYNCED
    assert OperationalRecord.objects.filter(connection=glpi_connection, external_type="Ticket").count() == 1
    record = OperationalRecord.objects.get(connection=glpi_connection, external_type="Ticket")
    assert record.external_id == "123"
    assert record.status == "3"
    assert record.source_url == "https://glpi.example/front/ticket.form.php?id=123"

    ci_zero = sync_external_item(
        glpi_connection,
        None,
        ExternalEntityType.CI,
        "Computer",
        {"id": 0, "name": "Zero CI"},
    )
    ticket_zero = sync_external_item(
        glpi_connection,
        None,
        ExternalEntityType.TICKET,
        "Ticket",
        {"id": 0, "type": 1, "name": "Zero ticket", "status": 2},
    )
    assert ci_zero.external_id == "0"
    assert ci_zero.state == SyncState.SYNCED
    assert ticket_zero.external_id == "0"
    assert ticket_zero.state == SyncState.SYNCED
    zero_record = OperationalRecord.objects.get(
        connection=glpi_connection, external_type="Ticket", external_id="0"
    )
    assert zero_record.source_url == "https://glpi.example/front/ticket.form.php?id=0"


@pytest.mark.django_db
def test_sync_connection_tracks_and_recovers_zero_and_whitespace_external_ids(
    glpi_connection, unit, user_factory
):
    from integrations.operational_models import OperationalRecord

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    class _FakeGLPI:
        def __init__(self, tickets_listed, tickets_by_id=None):
            self.tickets_listed = tickets_listed
            self.tickets_by_id = tickets_by_id or {}
            self.get_calls = []

        def list(self, item_type, **kwargs):
            return list(self.tickets_listed) if item_type == "Ticket" else []

        def get(self, item_type, external_id):
            self.get_calls.append((item_type, external_id))
            return deepcopy(self.tickets_by_id[external_id])

        def close(self):
            return None

    run1_client = _FakeGLPI(
        [
            {"id": 0, "name": "Zero missing type", "status": "2"},
            {"id": " 777 ", "name": "Whitespace missing type", "status": "2"},
            {"id": "888", "type": 1, "name": "Valid ticket", "status": "2"},
        ]
    )
    run1_result = _sync_run(glpi_connection, run1_client)
    assert run1_result == {"processed": 1, "pushed": 0, "failed": 2}
    assert "2 GLPI records failed" in glpi_connection.last_error
    assert run1_client.get_calls == []
    assert list(
        ExternalMapping.objects.filter(connection=glpi_connection, external_type="Ticket")
        .order_by("external_id")
        .values_list("external_id", "state")
    ) == [
        ("0", SyncState.ERROR),
        ("777", SyncState.ERROR),
        ("888", SyncState.SYNCED),
    ]
    assert list(
        OperationalRecord.objects.filter(connection=glpi_connection, external_type="Ticket").values_list(
            "external_id", flat=True
        )
    ) == ["888"]

    run2_client = _FakeGLPI(
        [
            {"id": 0, "type": 1, "name": "Zero fixed", "status": "2"},
            {"id": "777", "type": 1, "name": "Canonical fixed", "status": "2"},
            {"id": "888", "type": 1, "name": "Valid ticket", "status": "2"},
        ]
    )
    run2_result = _sync_run(glpi_connection, run2_client)
    assert run2_result == {"processed": 3, "pushed": 0, "failed": 0}
    assert glpi_connection.last_error == ""
    assert run2_client.get_calls == []
    assert list(
        ExternalMapping.objects.filter(connection=glpi_connection, external_type="Ticket")
        .order_by("external_id")
        .values_list("external_id", "state", "last_error")
    ) == [
        ("0", SyncState.SYNCED, ""),
        ("777", SyncState.SYNCED, ""),
        ("888", SyncState.SYNCED, ""),
    ]
    assert sorted(
        OperationalRecord.objects.filter(connection=glpi_connection, external_type="Ticket").values_list(
            "external_id", flat=True
        )
    ) == ["0", "777", "888"]

    # An id=0 mapping in ERROR that is omitted from a later list() still recovers via read_client.get().
    ExternalMapping.objects.filter(
        connection=glpi_connection, external_type="Ticket", external_id="0"
    ).update(state=SyncState.ERROR, last_error="Transient failure")
    run3_client = _FakeGLPI(
        [{"id": "888", "type": 1, "name": "Valid ticket", "status": "2"}],
        tickets_by_id={"0": {"id": 0, "type": 1, "name": "Zero recovered", "status": "2"}},
    )
    run3_result = _sync_run(glpi_connection, run3_client)
    assert run3_result == {"processed": 2, "pushed": 0, "failed": 0}
    assert run3_client.get_calls == [("Ticket", "0")]
    zero_mapping = ExternalMapping.objects.get(
        connection=glpi_connection, external_type="Ticket", external_id="0"
    )
    assert (zero_mapping.state, zero_mapping.last_error) == (SyncState.SYNCED, "")


@pytest.mark.django_db
def test_sync_connection_does_not_persist_error_mappings_for_invalid_external_ids(
    glpi_connection, unit, user_factory
):
    from integrations.operational_models import OperationalRecord

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    class _FakeGLPI:
        def __init__(self, tickets_listed):
            self.tickets_listed = tickets_listed
            self.get_calls = []

        def list(self, item_type, **kwargs):
            return list(self.tickets_listed) if item_type == "Ticket" else []

        def get(self, item_type, external_id):
            self.get_calls.append((item_type, external_id))
            return {}

        def close(self):
            return None

    run1_client = _FakeGLPI(
        [
            {"id": "../users", "type": 1, "name": "Traversal", "status": "2"},
            {"id": True, "type": 1, "name": "Boolean", "status": "2"},
            {"id": None, "type": 1, "name": "Missing", "status": "2"},
            {"id": "", "type": 1, "name": "Empty", "status": "2"},
            {"id": "   ", "type": 1, "name": "Whitespace", "status": "2"},
            {"id": "888", "type": 1, "name": "Valid ticket", "status": "2"},
        ]
    )
    run1_result = _sync_run(glpi_connection, run1_client)
    assert run1_result == {"processed": 1, "pushed": 0, "failed": 5}
    assert "5 GLPI records failed" in glpi_connection.last_error
    assert run1_client.get_calls == []
    assert list(
        ExternalMapping.objects.filter(connection=glpi_connection).values_list(
            "external_type", "external_id", "state"
        )
    ) == [("Ticket", "888", SyncState.SYNCED)]
    assert list(
        OperationalRecord.objects.filter(connection=glpi_connection).values_list("external_id", flat=True)
    ) == ["888"]

    run2_client = _FakeGLPI([{"id": "888", "type": 1, "name": "Valid ticket", "status": "2"}])
    run2_result = _sync_run(glpi_connection, run2_client)
    assert run2_result == {"processed": 1, "pushed": 0, "failed": 0}
    assert run2_client.get_calls == []


@pytest.mark.django_db
def test_sync_connection_pagination_fingerprint_distinguishes_zero_from_missing_id(
    glpi_connection, unit, user_factory
):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    page1 = [{"id": 0, "type": 1, "name": "Zero", "status": "2"}] + [
        {"id": i, "type": 1, "name": f"Ticket {i}", "status": "2"} for i in range(1, 200)
    ]
    page2 = [{"id": None, "type": 1, "name": "Missing", "status": "2"}] + [
        {"id": i, "type": 1, "name": f"Ticket {i}", "status": "2"} for i in range(1, 200)
    ]

    class _PagedGLPI:
        def list(self, item_type, *, start=0, **kwargs):
            if item_type != "Ticket":
                return []
            if start == 0:
                return list(page1)
            if start == 200:
                return list(page2)
            return []

        def close(self):
            return None

    result = _sync_run(glpi_connection, _PagedGLPI())
    assert result == {"processed": 399, "pushed": 0, "failed": 1}
    assert ExternalMapping.objects.filter(
        connection=glpi_connection, external_type="Ticket", external_id="0", state=SyncState.SYNCED
    ).exists()
    assert not ExternalMapping.objects.filter(
        connection=glpi_connection, external_type="Ticket", state=SyncState.ERROR
    ).exists()


@pytest.mark.django_db
def test_sync_connection_legacy_client_pagination_distinguishes_zero_from_missing_id(
    glpi_connection, unit, user_factory
):
    from integrations.glpi import LegacyGLPIClient

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    page1 = [{"id": 0, "type": 1, "name": "Zero", "status": "2"}] + [
        {"id": i, "type": 1, "name": f"Ticket {i}", "status": "2"} for i in range(1, 200)
    ]
    page2 = [{"id": None, "type": 1, "name": "Missing", "status": "2"}] + [
        {"id": i, "type": 1, "name": f"Ticket {i}", "status": "2"} for i in range(1, 200)
    ]

    legacy_client = LegacyGLPIClient(glpi_connection)

    def fake_raw_list(item_type, *, start=0, limit=200, is_deleted=None, newest_first=False):
        if item_type == "Ticket" and is_deleted is False:
            if start == 0:
                return list(page1)
            if start == 200:
                return list(page2)
        return []

    with patch.object(legacy_client, "_raw_list", side_effect=fake_raw_list):
        result = _sync_run(glpi_connection, legacy_client)

    assert result == {"processed": 399, "pushed": 0, "failed": 1}
    assert ExternalMapping.objects.filter(
        connection=glpi_connection, external_type="Ticket", external_id="0", state=SyncState.SYNCED
    ).exists()
    assert not ExternalMapping.objects.filter(
        connection=glpi_connection, external_type="Ticket", state=SyncState.ERROR
    ).exists()


@pytest.mark.django_db
def test_push_unmapped_normalizes_and_validates_created_ids(glpi_connection):
    from integrations.glpi import validate_external_id
    from integrations.sync import push_unmapped

    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])

    sup_zero = Supplier.objects.create(legal_name="SupZero", tax_id="11111111000111", tax_country="BR")
    sup_padded = Supplier.objects.create(legal_name="SupPadded", tax_id="22222222000122", tax_country="BR")
    Supplier.objects.create(legal_name="SupTraversal")
    Supplier.objects.create(legal_name="SupBool")
    Supplier.objects.create(legal_name="SupFalse")
    Supplier.objects.create(legal_name="SupNone")
    Supplier.objects.create(legal_name="SupEmpty")

    responses = {
        "SupZero": {"id": 0},
        "SupPadded": {"id": " 42 "},
        "SupTraversal": {"id": "../users"},
        "SupBool": {"id": True},
        "SupFalse": {"id": False},
        "SupNone": {"id": None},
        "SupEmpty": {"id": ""},
    }

    class _PushGLPI:
        def __init__(self, create_responses, *, listed_suppliers=()):
            self.create_responses = create_responses
            self.listed_suppliers = listed_suppliers
            self.get_calls = []
            self.created_payloads = []

        def list(self, item_type, **kwargs):
            return deepcopy(list(self.listed_suppliers)) if item_type == "Supplier" else []

        def create(self, item_type, payload):
            self.created_payloads.append((item_type, payload))
            return deepcopy(self.create_responses[payload["name"]])

        def get(self, item_type, external_id):
            validate_external_id(external_id)
            self.get_calls.append((item_type, external_id))
            for item in self.listed_suppliers:
                if str(item["id"]) == external_id:
                    return deepcopy(item)
            for name, resp in self.create_responses.items():
                raw = resp[0]["id"] if isinstance(resp, list) else resp["id"]
                if str(raw).strip() == external_id:
                    tax_id = (
                        "11111111000111"
                        if name == "SupZero"
                        else ("22222222000122" if name == "SupPadded" else "")
                    )
                    return {"id": raw, "name": name, "comment": "", "registration_number": tax_id}
            raise AssertionError(f"Unexpected get for {item_type} {external_id!r}")

        def close(self):
            return None

    push_client = _PushGLPI(responses)
    created, failed, errors = push_unmapped(glpi_connection, push_client)

    assert (created, failed) == (2, 5)
    assert len(errors) == 5
    for bad_name in ("SupTraversal", "SupBool", "SupFalse", "SupNone", "SupEmpty"):
        assert any(bad_name in err for err in errors)
    assert sorted(push_client.get_calls) == [("Supplier", "0"), ("Supplier", "42")]
    assert list(
        ExternalMapping.objects.filter(connection=glpi_connection)
        .order_by("external_id")
        .values_list("external_id", "state", "local_id")
    ) == [
        ("0", SyncState.SYNCED, sup_zero.pk),
        ("42", SyncState.SYNCED, sup_padded.pk),
    ]

    # Subsequent sync_connection() deduplicates canonical "0" and "42" and can still push the 5 unstranded suppliers.
    recovery_responses = {
        "SupTraversal": [{"id": " 101 "}],
        "SupBool": {"id": 102},
        "SupFalse": {"id": 105},
        "SupNone": {"id": 103},
        "SupEmpty": {"id": 104},
    }
    sync_client = _PushGLPI(
        recovery_responses,
        listed_suppliers=[
            {"id": 0, "name": "SupZero", "comment": "", "registration_number": "11111111000111"},
            {"id": 42, "name": "SupPadded", "comment": "", "registration_number": "22222222000122"},
        ],
    )
    result = _sync_run(glpi_connection, sync_client)
    assert result == {"processed": 2, "pushed": 5, "failed": 0}
    assert glpi_connection.last_error == ""
    assert Supplier.objects.count() == 7
    assert list(
        ExternalMapping.objects.filter(connection=glpi_connection)
        .order_by("external_id")
        .values_list("external_id", "state")
    ) == [
        ("0", SyncState.SYNCED),
        ("101", SyncState.SYNCED),
        ("102", SyncState.SYNCED),
        ("103", SyncState.SYNCED),
        ("104", SyncState.SYNCED),
        ("105", SyncState.SYNCED),
        ("42", SyncState.SYNCED),
    ]


@pytest.mark.django_db
def test_sync_preserves_legacy_padded_external_ids_and_flags_collisions(glpi_connection, unit, user_factory):
    from integrations.glpi import GLPIError
    from integrations.operational_models import OperationalRecord

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner", "updated_at"])

    # Simulate pre-normalization HEAD rows stored with whitespace-padded external_id " 812 ".
    legacy_mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.TICKET,
        external_type="Ticket",
        external_id=" 812 ",
        state=SyncState.SYNCED,
    )
    legacy_record = OperationalRecord.objects.create(
        connection=glpi_connection,
        external_type="Ticket",
        external_id=" 812 ",
        title="Legacy ticket",
        kind="INCIDENT",
        status="2",
        unit=unit,
        owner=owner,
        observation_digest="0" * 64,
        knowledge_url="https://kb.example/812",
    )

    synced = sync_external_item(
        glpi_connection,
        None,
        ExternalEntityType.TICKET,
        "Ticket",
        {"id": " 812 ", "type": 1, "name": "Updated ticket", "status": 3},
    )
    assert synced.pk == legacy_mapping.pk
    assert synced.external_id == "812"
    assert ExternalMapping.objects.filter(connection=glpi_connection, external_type="Ticket").count() == 1
    assert OperationalRecord.objects.filter(connection=glpi_connection, external_type="Ticket").count() == 1
    updated_record = OperationalRecord.objects.get(connection=glpi_connection, external_type="Ticket")
    assert updated_record.pk == legacy_record.pk
    assert updated_record.external_id == "812"
    assert updated_record.status == "3"
    assert updated_record.knowledge_url == "https://kb.example/812"

    # Explicit collision handling: a second padded mapping colliding with canonical "812" raises GLPIError.
    ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.TICKET,
        external_type="Ticket",
        external_id="812 ",
        state=SyncState.SYNCED,
    )
    with pytest.raises(GLPIError, match="Multiple GLPI mappings"):
        sync_external_item(
            glpi_connection,
            None,
            ExternalEntityType.TICKET,
            "Ticket",
            {"id": "812", "type": 1, "name": "Collision", "status": 4},
        )
    assert ExternalMapping.objects.filter(connection=glpi_connection, external_type="Ticket").count() == 2

    # Explicit collision handling for OperationalRecord as well.
    from django.core.exceptions import ValidationError

    from integrations.operations import import_record

    OperationalRecord.objects.create(
        connection=glpi_connection,
        external_type="Ticket",
        external_id="812 ",
        title="Duplicate padded record",
        kind="INCIDENT",
        status="2",
        unit=unit,
        owner=owner,
        observation_digest="1" * 64,
    )
    with pytest.raises(ValidationError, match="Multiple operational records"):
        import_record(glpi_connection, "Ticket", {"id": "812", "type": 1, "name": "Collision", "status": 4})
    assert OperationalRecord.objects.filter(connection=glpi_connection, external_type="Ticket").count() == 2


@pytest.mark.django_db
def test_incremental_sync_retries_all_padded_mapping_collision_once(glpi_connection, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    glpi_connection.operational_unit = unit
    glpi_connection.operational_owner = owner
    glpi_connection.save(update_fields=["operational_unit", "operational_owner"])
    mappings = ExternalMapping.objects.filter(connection=glpi_connection, external_type="Ticket")
    first, second = [
        ExternalMapping.objects.create(
            connection=glpi_connection,
            entity_type=ExternalEntityType.TICKET,
            external_type="Ticket",
            external_id=key,
            state=SyncState.SYNCED,
        )
        for key in (" 1334", "1334 ")
    ]
    ticket = {"id": "1334", "type": 1, "name": "Retry ticket", "status": 2}
    remote = Mock(spec=["list", "get"])
    remote.list.side_effect = (
        lambda kind, **kwargs: [ticket, {**ticket, "id": "1335"}] if kind == "Ticket" else []
    )
    remote.get.return_value = ticket
    assert _sync_run(glpi_connection, remote) == {"processed": 1, "pushed": 0, "failed": 1}
    assert glpi_connection.operational_synced_at
    remote.get.assert_not_called()
    assert set(
        mappings.filter(state=SyncState.ERROR, last_error__contains="Multiple GLPI mappings").values_list(
            "pk", "external_id"
        )
    ) == {(first.pk, " 1334"), (second.pk, "1334 ")}

    remote.list.side_effect = None
    remote.list.return_value = []
    assert _sync_run(glpi_connection, remote) == {"processed": 0, "pushed": 0, "failed": 1}
    remote.get.assert_called_once_with("Ticket", "1334")
    # Simulate operator reconciliation after the ticket has fallen outside the incremental window.
    second.delete()
    remote.get.reset_mock()
    assert _sync_run(glpi_connection, remote) == {"processed": 1, "pushed": 0, "failed": 0}
    remote.get.assert_called_once_with("Ticket", "1334")
    first.refresh_from_db()
    assert (first.external_id, first.state, first.last_error) == ("1334", SyncState.SYNCED, "")


@pytest.mark.django_db
def test_indexed_glpi_lookup_preserves_legacy_ci_identity(glpi_connection):
    from integrations.glpi import GLPIError
    from integrations.identifiers import ExternalNumber
    from integrations.operational_models import OperationalRecord

    source = f"GLPI:{glpi_connection.pk}"
    node = TopologyNode.objects.create(
        kind="CI", label="Original", external_source=source, external_id="Computer:\t123\u00a0"
    )
    TopologyNode.objects.create(kind="CI", label="Monitor", external_source=source, external_id="Monitor:123")
    payload = {"id": "123", "name": "Observed"}
    mapping = sync_external_item(glpi_connection, None, ExternalEntityType.CI, "Computer", payload)
    assert mapping.local_id == node.pk
    node.refresh_from_db()
    assert node.external_id == "Computer:123"
    other = TopologyNode.objects.create(
        kind="CI", label="Second", external_source=source, external_id="Computer:\u2003123"
    )
    with pytest.raises(GLPIError, match="Multiple GLPI configuration items"):
        sync_external_item(glpi_connection, None, ExternalEntityType.CI, "Computer", payload)
    other.refresh_from_db()
    assert other.external_id == "Computer:\u2003123"

    # PostgreSQL can prefer a sequential scan for these tiny fixtures even when an index is usable.
    if db.vendor == "postgresql":
        with db.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
    scope = {"connection": glpi_connection, "external_type": "Ticket"}
    for queryset, index in (
        (
            ExternalMapping.objects.filter(**scope).alias(number=ExternalNumber()).filter(number="123"),
            "glpi_mapping_number_idx",
        ),
        (
            OperationalRecord.objects.filter(**scope).alias(number=ExternalNumber()).filter(number="123"),
            "glpi_record_number_idx",
        ),
        (
            TopologyNode.objects.filter(external_source=source)
            .alias(identifier=ExternalNumber(after_type=True))
            .filter(identifier="Computer:123"),
            "glpi_node_number_idx",
        ),
    ):
        assert index in queryset.order_by().explain()
