from __future__ import annotations

import logging
import time

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.jobs import job_handler
from integrations import release_transport  # noqa: F401  registers release transport handlers
from integrations.glpi import GLPIError, client_for, close_client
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

logger = logging.getLogger(__name__)


@job_handler("glpi.sync_connection")
def sync_connection(payload: dict) -> dict:
    connection = GLPIConnection.objects.get(pk=payload["connection_id"], enabled=True)
    client = None
    processed = 0
    pushed = 0
    failed = 0
    pages = 0
    deadline = time.monotonic() + settings.GLPI_SYNC_MAX_SECONDS
    seen_pages = set()
    try:
        client = client_for(connection)
        resources = list(SYNC_RESOURCES)
        if connection.operational_unit_id:
            resources += [("TICKET", "Ticket"), ("PROBLEM", "Problem"), ("CHANGE", "Change")]
        for entity_type, item_type in resources:
            start = 0
            while True:
                if time.monotonic() >= deadline:
                    raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
                if pages >= settings.GLPI_SYNC_MAX_PAGES:
                    raise GLPIError(gettext("GLPI synchronization exceeded the page limit."))
                operational = item_type in {"Ticket", "Problem", "Change"} and connection.operational_unit_id
                read_client = getattr(client, "legacy", client) if operational else client
                items = read_client.list(item_type, start=start, limit=200)
                pages += 1
                fingerprint = (
                    item_type,
                    tuple(str(item.get("id") or "") for item in items),
                )
                if items and fingerprint in seen_pages:
                    raise GLPIError(
                        gettext("The GLPI pagination of {value0} did not advance.").format(
                            value0=f"{item_type}"
                        )
                    )
                seen_pages.add(fingerprint)
                if processed + failed + len(items) > settings.GLPI_SYNC_MAX_ITEMS:
                    raise GLPIError(gettext("GLPI synchronization exceeded the total limit of items."))
                for item in items:
                    try:
                        with transaction.atomic():
                            sync_external_item(connection, client, entity_type, item_type, item)
                    except Exception as exc:
                        # One bad record must not block the rest; it stays in ERROR until it syncs.
                        logger.warning("GLPI %s %s failed to sync", item_type, item.get("id"), exc_info=True)
                        failed += 1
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
                        continue
                    processed += 1
                if len(items) < 200:
                    break
                start += len(items)
        if failed and not processed:
            raise GLPIError(gettext("No GLPI record could be synchronized."))
        if time.monotonic() >= deadline:
            raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
        pushed = push_unmapped(
            connection,
            client,
            deadline=deadline,
            max_items=settings.GLPI_SYNC_MAX_ITEMS - processed,
        )
        connection.last_sync_at = timezone.now()
        connection.last_error = (
            gettext("{value0} GLPI records failed; see the mappings in error.").format(value0=failed)
            if failed
            else ""
        )
        connection.save(update_fields=["last_sync_at", "last_error", "updated_at"])
    except Exception as exc:
        connection.last_error = str(exc)[:8000]
        connection.save(update_fields=["last_error", "updated_at"])
        raise
    finally:
        if client is not None:
            close_client(client)
    return {"processed": processed, "pushed": pushed, "failed": failed}


@job_handler("glpi.governance_update")
def governance_update(payload):
    from integrations.operations import send_governance_update

    return send_governance_update(payload["update_id"])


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
        event.error = gettext("Payload without recognized external type or identifier.")
        event.processed_at = timezone.now()
        event.save(update_fields=["state", "error", "processed_at"])
        raise ValueError(event.error)
    entity_type, item_type = resolved
    client = None
    try:
        if not event.connection.enabled:
            raise ValidationError(gettext("The connection is disabled."))
        client = client_for(event.connection)
        read_client = (
            getattr(client, "legacy", client)
            if item_type in {"Ticket", "Problem", "Change"} and event.connection.operational_unit_id
            else client
        )
        incoming = read_client.get(item_type, external_id)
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
        if client is not None:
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
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."))
    client = client_for(mapping.connection)
    try:
        mapping = reconcile_mapping(mapping, payload["choice"], client)
    except ValidationError:
        raise
    finally:
        close_client(client)
    return {"mapping_id": str(mapping.pk), "state": mapping.state}
