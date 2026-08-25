from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.jobs import job_handler
from integrations.glpi import client_for, close_client
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    SyncState,
    WebhookEvent,
    WebhookState,
)
from integrations.sync import (
    SYNC_RESOURCES,
    push_unmapped,
    reconcile_mapping,
    sync_external_item,
    webhook_entity,
)


@job_handler("glpi.sync_connection")
def sync_connection(payload: dict) -> dict:
    connection = GLPIConnection.objects.get(pk=payload["connection_id"], enabled=True)
    client = client_for(connection)
    processed = 0
    pushed = 0
    try:
        for entity_type, item_type in SYNC_RESOURCES:
            start = 0
            while True:
                items = client.list(item_type, start=start, limit=200)
                for item in items:
                    try:
                        sync_external_item(connection, client, entity_type, item_type, item)
                    except Exception as exc:
                        external_id = str(item.get("id") or "")
                        if external_id:
                            mapping, _ = ExternalMapping.objects.get_or_create(
                                connection=connection,
                                external_type=item_type,
                                external_id=external_id,
                                defaults={"entity_type": entity_type},
                            )
                            mapping.state = SyncState.ERROR
                            mapping.last_error = str(exc)[:8000]
                            mapping.save(update_fields=["state", "last_error", "updated_at"])
                        raise
                    processed += 1
                if len(items) < 200:
                    break
                start += len(items)
        pushed = push_unmapped(connection, client)
        connection.last_sync_at = timezone.now()
        connection.last_error = ""
        connection.save(update_fields=["last_sync_at", "last_error", "updated_at"])
    except Exception as exc:
        connection.last_error = str(exc)[:8000]
        connection.save(update_fields=["last_error", "updated_at"])
        raise
    finally:
        close_client(client)
    return {"processed": processed, "pushed": pushed}


@job_handler("glpi.process_webhook")
def process_webhook(payload: dict) -> dict:
    event = WebhookEvent.objects.select_related("connection").get(pk=payload["event_id"])
    data = event.payload
    embedded = data.get("item") if isinstance(data.get("item"), dict) else {}
    item_name = str(
        data.get("itemtype")
        or data.get("item_type")
        or data.get("type")
        or embedded.get("itemtype")
        or embedded.get("item_type")
        or embedded.get("type")
        or ""
    )
    resolved = webhook_entity(item_name)
    external_id = str(data.get("id") or data.get("item_id") or embedded.get("id") or "")
    if not resolved or not external_id:
        event.state = WebhookState.FAILED
        event.error = "Payload sem tipo ou identificador externo reconhecido."
        event.processed_at = timezone.now()
        event.save(update_fields=["state", "error", "processed_at"])
        raise ValueError(event.error)
    entity_type, item_type = resolved
    client = client_for(event.connection)
    try:
        incoming = client.get(item_type, external_id)
        incoming = {**incoming, "id": incoming.get("id") or external_id}
        mapping = sync_external_item(
            event.connection,
            client,
            entity_type,
            item_type,
            incoming,
        )
    except Exception as exc:
        event.state = WebhookState.FAILED
        event.error = str(exc)[:8000]
        event.processed_at = timezone.now()
        event.save(update_fields=["state", "error", "processed_at"])
        raise
    finally:
        close_client(client)
    with transaction.atomic():
        event.state = WebhookState.PROCESSED
        event.processed_at = timezone.now()
        event.error = ""
        event.save(update_fields=["state", "processed_at", "error"])
    return {"mapping_id": str(mapping.pk), "state": mapping.state}


@job_handler("glpi.reconcile_mapping")
def reconcile_mapping_job(payload: dict) -> dict:
    mapping = ExternalMapping.objects.select_related("connection").get(pk=payload["mapping_id"])
    client = client_for(mapping.connection)
    try:
        mapping = reconcile_mapping(mapping, payload["choice"], client)
    except ValidationError:
        raise
    finally:
        close_client(client)
    return {"mapping_id": str(mapping.pk), "state": mapping.state}
