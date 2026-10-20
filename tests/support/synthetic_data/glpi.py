"""Synthetic GLPI records and their acceptance mappings."""

from __future__ import annotations

from django.core.management.base import CommandError

from integrations.glpi import client_for, close_client
from integrations.jobs import process_webhook, sync_connection
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    WebhookEvent,
    WebhookState,
)
from tests.support.acceptance import GLPI_CONNECTION_NAME as GLPI_CONNECTION_NAME
from tests.support.synthetic_data._shared import SyntheticContext


def _created_id(result, item_type: str) -> str:
    if isinstance(result, dict):
        value = result.get("id")
    elif isinstance(result, list) and result and isinstance(result[0], dict):
        value = result[0].get("id")
    else:
        value = None
    if not value:
        raise CommandError(f"GLPI did not return the ID of record {item_type} created: {result!r}")
    return str(value)


def _glpi_named(client, item_type: str, name: str, payload: dict) -> str:
    for item in client.list(item_type, start=0, limit=500):
        if str(item.get("name") or "") == name:
            return str(item["id"])
    return _created_id(client.create(item_type, {"name": name, **payload}), item_type)


def _bind_acceptance_mapping(
    connection: GLPIConnection,
    entity_type: str,
    external_type: str,
    external_id: str,
    local_id,
) -> ExternalMapping:
    owned_elsewhere = (
        ExternalMapping.objects.filter(entity_type=entity_type, local_id=local_id)
        .exclude(
            connection=connection,
            external_type=external_type,
            external_id=external_id,
        )
        .exists()
    )
    if owned_elsewhere:
        raise CommandError(f"Local record {entity_type}:{local_id} already belongs to another GLPI mapping.")
    mapping, _created = ExternalMapping.objects.get_or_create(
        connection=connection,
        external_type=external_type,
        external_id=external_id,
        defaults={"entity_type": entity_type, "local_id": local_id},
    )
    if mapping.entity_type != entity_type or (mapping.local_id is not None and mapping.local_id != local_id):
        raise CommandError(f"GLPI identifier {external_type}:{external_id} already has another local link.")
    if mapping.local_id is None:
        mapping.local_id = local_id
        mapping.save(update_fields=["local_id", "updated_at"])
    return mapping


def _seed_glpi(context: SyntheticContext) -> None:
    connection = GLPIConnection.objects.get(name=GLPI_CONNECTION_NAME, enabled=True)
    client = client_for(connection)
    ids: dict[str, str] = {}
    try:
        for key, supplier in context.suppliers.items():
            external_id = _glpi_named(
                client,
                "Supplier",
                supplier.legal_name,
                {
                    # A block is shared with GLPI as active, so the conflict supplier
                    # diverges on the trade name for its first sync to be a conflict.
                    "comment": "GLPI trade name" if key == "conflict" else supplier.trade_name,
                    "registration_number": supplier.tax_id,
                    "is_deleted": False,
                },
            )
            ids[f"supplier:{key}"] = external_id
            _bind_acceptance_mapping(
                connection,
                ExternalEntityType.SUPPLIER,
                "Supplier",
                external_id,
                supplier.pk,
            )
        for key, label, item_type in (
            ("computer", "[ACE] Application server 01", "Computer"),
            ("network", "[ACE] Network load balancer", "NetworkEquipment"),
            ("appliance", "[ACE] Credential vault", "Appliance"),
            ("software", "[ACE] Protocol Platform", "Software"),
        ):
            ids[f"ci:{key}"] = _glpi_named(client, item_type, label, {})
        ids["ticket"] = _glpi_named(
            client,
            "Ticket",
            "[ACE] Intermittent portal slowness",
            {"content": "Synthetic ticket related to the demonstration public service.", "status": 2},
        )
        ids["change"] = _glpi_named(
            client,
            "Change",
            "[ACE] Application cluster update",
            {"content": "Synthetic change with documented window and rollback.", "status": 2},
        )
    finally:
        close_client(client)
    sync_connection({"connection_id": str(connection.pk)})
    for item_type, external_id in (("Ticket", ids["ticket"]), ("Change", ids["change"])):
        event = WebhookEvent.objects.create(
            connection=connection,
            delivery_id=f"acceptance-{item_type.lower()}-{external_id}",
            payload={"itemtype": item_type, "id": external_id},
        )
        process_webhook({"event_id": event.pk})
    failed = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="acceptance-intentional-invalid-payload",
        payload={"scenario": "diagnostic-state"},
    )
    try:
        process_webhook({"event_id": failed.pk})
    except ValueError:
        pass
    failed.refresh_from_db()
    if failed.state != WebhookState.FAILED:
        raise CommandError("The diagnostic webhook was not recorded as failed.")
