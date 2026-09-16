from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from core.models import (
    AccessRole,
    BackgroundJob,
    Capability,
    Role,
    RoleAssignment,
)
from governance.models import Contract, RelationKind, Supplier, TopologyEdge, TopologyNode
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    GLPIVersion,
    SyncDirection,
    SyncState,
)
from integrations.sync import reconcile_mapping, sync_external_item, to_glpi_payload


@pytest.mark.parametrize(
    ("start", "end", "duration"),
    [(None, None, 0), ("2026-01-01", None, 0), ("2026-01-01", "2027-01-01", 12)],
)
def test_contract_payload_uses_glpi_zero_duration_for_unspecified_term(start, end, duration):
    mapping = ExternalMapping(entity_type=ExternalEntityType.CONTRACT)
    payload = to_glpi_payload(
        mapping,
        {
            "status": "NORMAL",
            "object": "Support",
            "number": "42",
            "year": 2026,
            "start_date": start,
            "end_date": end,
        },
    )
    assert payload["duration"] == duration
    assert payload["begin_date"] == start


def grant_synced_data_operation(user) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="SYNCED_DATA_OPERATOR_TEST",
        defaults={"name": "Operador de dados sincronizados"},
    )
    role.capabilities.add(
        Capability.objects.get(pk="operation.synced-data.read"),
        Capability.objects.get(pk="operation.synced-data.execute"),
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=None)


@pytest.fixture
def glpi_connection():
    return GLPIConnection.objects.create(
        name="GLPI teste",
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
        {"id": 1, "name": "Servidor"},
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
def test_glpi_supplier_contract_and_ci_association_are_applied(glpi_connection):
    client = Mock()
    supplier_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor Integrado", "registration_number": "11222333000181"},
    )
    ci_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CI,
        "Computer",
        {"id": 3, "name": "Servidor de aplicação"},
    )
    contract_mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CONTRACT,
        "Contract",
        {
            "id": 9,
            "num": "42/2026",
            "name": "Sustentação integrada",
            "begin_date": "2026-01-01",
            "duration": 12,
            "cost": "1500.00",
            "suppliers_id": 7,
            "entities_id": 2,
        },
    )
    association = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.CONTRACT_CI,
        "Contract_Item",
        {"id": 55, "contracts_id": 9, "items_id": 3, "itemtype": "Computer"},
    )

    supplier = Supplier.objects.get(pk=supplier_mapping.local_id)
    contract = Contract.objects.get(pk=contract_mapping.local_id)
    edge = TopologyEdge.objects.get(pk=association.local_id)
    assert contract.supplier == supplier
    assert contract.current_value == 1500
    assert contract.current_end_date.isoformat() == "2027-01-01"
    assert edge.source_id == ci_mapping.local_id
    assert edge.target.contract_id == contract.pk
    assert edge.relation == RelationKind.SUPPORTED_BY


@pytest.mark.django_db
def test_shared_changes_on_both_sides_create_conflict_and_require_reconciliation(glpi_connection):
    client = Mock()
    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Nome inicial", "registration_number": "11222333000181"},
    )
    supplier = Supplier.objects.get(pk=mapping.local_id)
    supplier.legal_name = "Nome alterado localmente"
    supplier.save()

    mapping = sync_external_item(
        glpi_connection,
        client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Nome alterado no GLPI", "registration_number": "11222333000181"},
    )
    assert mapping.state == SyncState.CONFLICT
    supplier.refresh_from_db()
    assert supplier.legal_name == "Nome alterado localmente"

    reconcile_mapping(mapping, "external", client)
    supplier.refresh_from_db()
    mapping.refresh_from_db()
    assert supplier.legal_name == "Nome alterado no GLPI"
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
    supplier.legal_name = "Primeira edição"
    supplier.save()
    mapping = sync_external_item(
        glpi_connection, client, ExternalEntityType.SUPPLIER, "Supplier", {**initial, "name": "Remoto"}
    )
    assert mapping.state == SyncState.CONFLICT
    baseline = mapping.baseline_local.copy()
    supplier.legal_name = "Edição posterior ao conflito"
    supplier.save()

    reconciled = reconcile_mapping(mapping, choice, client)

    supplier.refresh_from_db()
    assert supplier.legal_name == "Edição posterior ao conflito"
    assert reconciled.state == SyncState.CONFLICT
    assert reconciled.conflict["local"]["legal_name"] == supplier.legal_name
    assert reconciled.baseline_local == baseline
    client.update.assert_not_called()

    resolved = reconcile_mapping(reconciled, "external", client)
    supplier.refresh_from_db()
    assert resolved.state == SyncState.SYNCED
    assert supplier.legal_name == "Remoto"
    # An old in-memory conflict cannot repeat a decision already completed.
    with pytest.raises(ValidationError, match="conflito conciliável"):
        reconcile_mapping(mapping, "external", client)


@pytest.mark.django_db
def test_bidirectional_write_is_read_back_before_baseline_advances(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    remote = Mock()
    initial = {
        "id": 7,
        "name": "Nome inicial",
        "comment": "Fantasia inicial",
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
    supplier.trade_name = "Fantasia atualizada"
    supplier.save()
    remote.get.return_value = {**initial, "comment": "Fantasia atualizada"}

    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        initial,
    )

    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_external["trade_name"] == "Fantasia atualizada"
    remote.update.assert_called_once()
    remote.get.assert_called_once_with("Supplier", "7")


@pytest.mark.django_db
def test_silent_remote_field_rejection_creates_conflict(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    remote = Mock()
    initial = {
        "id": 7,
        "name": "Nome inicial",
        "comment": "Fantasia inicial",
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
    supplier.trade_name = "Valor ignorado pelo remoto"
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
    assert "não persistiu" in mapping.conflict["reason"]
    assert mapping.baseline_external["trade_name"] == "Fantasia inicial"


@pytest.mark.django_db
def test_contract_supplier_relation_changes_are_applied(glpi_connection):
    remote = Mock()
    first_supplier = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor inicial"},
    )
    second_supplier = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 8, "name": "Fornecedor substituto"},
    )
    initial = {
        "id": 9,
        "num": "42/2026",
        "name": "Contrato",
        "suppliers_id": 7,
    }
    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CONTRACT,
        "Contract",
        initial,
    )

    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CONTRACT,
        "Contract",
        {**initial, "suppliers_id": 8},
    )

    contract = Contract.objects.get(pk=mapping.local_id)
    assert contract.supplier_id == second_supplier.local_id
    assert contract.supplier_id != first_supplier.local_id
    assert mapping.baseline_external["supplier_external_id"] == "8"


@pytest.mark.django_db
def test_bidirectional_contract_ci_removal_is_deleted_remotely(glpi_connection):
    glpi_connection.direction = SyncDirection.BIDIRECTIONAL
    glpi_connection.save(update_fields=["direction", "updated_at"])
    remote = Mock()
    sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor"},
    )
    sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CI,
        "Computer",
        {"id": 3, "name": "Servidor"},
    )
    sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CONTRACT,
        "Contract",
        {"id": 9, "num": "42/2026", "name": "Contrato", "suppliers_id": 7},
    )
    relation = {"id": 55, "contracts_id": 9, "items_id": 3, "itemtype": "Computer"}
    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CONTRACT_CI,
        "Contract_Item",
        relation,
    )
    TopologyEdge.objects.get(pk=mapping.local_id).delete()

    mapping = sync_external_item(
        glpi_connection,
        remote,
        ExternalEntityType.CONTRACT_CI,
        "Contract_Item",
        relation,
    )

    remote.delete.assert_called_once_with("Contract_Item", "55")
    assert mapping.local_id is None
    assert mapping.state == SyncState.SYNCED
    assert mapping.baseline_external["active"] is False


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
            "name": "GLPI teste atualizado",
            "app_token": "",
            "user_token": "",
        },
        content_type="application/json",
    )
    assert update.status_code == 200
    glpi_connection.refresh_from_db()
    assert glpi_connection.name == "GLPI teste atualizado"
    assert glpi_connection.app_token == "app"
    assert glpi_connection.user_token == "user"

    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.SUPPLIER,
        external_type="Supplier",
        external_id="99",
        state=SyncState.CONFLICT,
        conflict={
            "reason": "Alterações concorrentes",
            "local": {"name": "Versão local"},
            "external": {"name": "Versão GLPI"},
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
        conflict={"external": {"name": "Não importar"}},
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
    with pytest.raises(ValidationError, match="desabilitada"):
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
        name="Leitor de integrações",
        description="Consulta integrações sem alterar configurações.",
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
def test_glpi_endpoint_change_requires_new_secrets_and_clears_cached_tokens(
    client, glpi_connection, user_factory
):
    administrator = user_factory(role=Role.ADMIN)
    glpi_connection.access_token = "old-access"
    glpi_connection.refresh_token = "old-refresh"
    glpi_connection.save()
    url = f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/"
    client.force_login(administrator)

    rejected = client.patch(
        url,
        {"base_url": "https://new-glpi.example/"},
        content_type="application/json",
    )
    assert rejected.status_code == 400
    glpi_connection.refresh_from_db()
    assert glpi_connection.base_url == "https://glpi.example/"
    assert glpi_connection.access_token == "old-access"

    accepted = client.patch(
        url,
        {
            "base_url": "https://new-glpi.example/",
            "app_token": "new-app",
            "user_token": "new-user",
        },
        content_type="application/json",
    )
    assert accepted.status_code == 200
    glpi_connection.refresh_from_db()
    assert glpi_connection.base_url == "https://new-glpi.example/"
    assert glpi_connection.app_token == "new-app"
    assert glpi_connection.user_token == "new-user"
    assert glpi_connection.access_token == ""
    assert glpi_connection.refresh_token == ""
    assert glpi_connection.token_expires_at is None


@pytest.mark.django_db
def test_second_glpi_connection_cannot_claim_an_existing_contract(glpi_connection):
    first_client = Mock()
    sync_external_item(
        glpi_connection,
        first_client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor da primeira conexão"},
    )
    first_mapping = sync_external_item(
        glpi_connection,
        first_client,
        ExternalEntityType.CONTRACT,
        "Contract",
        {"id": 9, "num": "42/2026", "name": "Contrato", "suppliers_id": 7},
    )
    second = GLPIConnection.objects.create(
        name="GLPI secundário",
        base_url="https://glpi.example/",
        version=GLPIVersion.V10,
        app_token="second-app",
        user_token="second-user",
    )
    second_client = Mock()
    sync_external_item(
        second,
        second_client,
        ExternalEntityType.SUPPLIER,
        "Supplier",
        {"id": 7, "name": "Fornecedor da segunda conexão"},
    )

    with pytest.raises(ValidationError):
        sync_external_item(
            second,
            second_client,
            ExternalEntityType.CONTRACT,
            "Contract",
            {"id": 9, "num": "42/2026", "name": "Contrato invasor", "suppliers_id": 7},
        )

    assert Contract.objects.get(pk=first_mapping.local_id).object == "Contrato"
    assert not ExternalMapping.objects.filter(
        connection=second,
        entity_type=ExternalEntityType.CONTRACT,
        local_id=first_mapping.local_id,
    ).exists()


@pytest.mark.django_db
def test_glpi_connection_tests_ignore_session_cleanup_failure(
    client,
    glpi_connection,
    user_factory,
):
    administrator = user_factory(role=Role.ADMIN)
    remote = Mock()
    remote.test_connection.return_value = None
    remote.close.side_effect = RuntimeError("killSession indisponível")
    client.force_login(administrator)

    with patch("integrations.services.client_for", return_value=remote):
        api_response = client.post(
            f"/api/v1/settings/integrations/connections/{glpi_connection.pk}/test/",
            content_type="application/json",
        )
    with patch("integrations.services.client_for", return_value=remote):
        web_response = client.post(reverse("management:integration-test", args=[glpi_connection.pk]))
    remote.test_connection.side_effect = RuntimeError("credenciais inválidas")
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
    assert glpi_connection.last_error == "credenciais inválidas"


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

    with patch("integrations.services.client_for", side_effect=ValidationError("Origem inválida")):
        response = client.post(url)
    assert response.status_code == (302 if channel == "web" else 400)
    glpi_connection.refresh_from_db()
    assert "Origem inválida" in glpi_connection.last_error
    assert (
        AuditEvent.objects.filter(action="GLPI_CONNECTION_TESTED", object_id=str(glpi_connection.pk)).count()
        == 1
    )


@pytest.mark.django_db
def test_english_sync_reuses_legacy_pending_supplier_without_rewriting(glpi_connection):
    from integrations.sync import LEGACY_PENDING_SUPPLIER_NOTE, _contract_supplier

    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CONTRACT,
        external_type="Contract",
        external_id="legacy-contract",
    )
    legacy_name = f"Fornecedor pendente do GLPI {str(glpi_connection.pk)[:8]} legacy-contract"
    legacy = Supplier.objects.create(legal_name=legacy_name, notes=LEGACY_PENDING_SUPPLIER_NOTE)
    assert _contract_supplier(mapping, {}).pk == legacy.pk
    legacy.refresh_from_db()
    assert legacy.legal_name == legacy_name
    assert legacy.notes == LEGACY_PENDING_SUPPLIER_NOTE
    assert Supplier.objects.count() == 1


@pytest.mark.django_db
def test_new_pending_supplier_uses_english_source_text(glpi_connection):
    from integrations.sync import PENDING_SUPPLIER_NOTE, _contract_supplier

    mapping = ExternalMapping.objects.create(
        connection=glpi_connection,
        entity_type=ExternalEntityType.CONTRACT,
        external_type="Contract",
        external_id="new-contract",
    )
    supplier = _contract_supplier(mapping, {})
    assert supplier.legal_name.startswith("Pending GLPI supplier ")
    assert supplier.notes == PENDING_SUPPLIER_NOTE
    assert _contract_supplier(mapping, {}).pk == supplier.pk
