from __future__ import annotations

import logging
import time
from contextlib import nullcontext
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.jobs import job_handler
from integrations import release_transport  # noqa: F401  registers release transport handlers
from integrations.glpi import (
    BaseGLPIClient,
    GLPIError,
    client_for,
    close_client,
    resolve_by_external_id,
    validate_external_id,
)
from integrations.identifiers import ExternalNumber
from integrations.models import (
    ExternalMapping,
    GLPIConnection,
    SyncState,
    WebhookEvent,
    WebhookState,
)
from integrations.reconciliation import advisory_guard
from integrations.security import sanitize_connection_error
from integrations.sync import (
    SYNC_RESOURCES,
    SyncLeaseLostError,
    _verify_sync_lease,
    push_unmapped,
    reconcile_mapping,
    sync_external_item,
    webhook_entity,
)

logger = logging.getLogger(__name__)


def _connection_sync_guard(pk):
    return advisory_guard("sync", pk, "GLPI synchronization is already running for this connection.")


# Re-read operational records modified shortly before the last complete read, so updates committed
# in GLPI out of date_mod order (or under a skewed clock) are not skipped.
INCREMENTAL_OVERLAP = timedelta(hours=1)


def _normalize_external_id(raw_id) -> str:
    candidate = str(raw_id) if type(raw_id) is int else raw_id
    try:
        return validate_external_id(candidate)
    except ValidationError:
        return ""


def _sync_item(
    connection, client, entity_type: str, item_type: str, external_id: str, item, read_client
) -> bool:
    """Sync one listed item, or fetch it through ``read_client`` when ``item`` is None."""
    normalized_id = _normalize_external_id(external_id)
    try:
        if item is None:
            if not normalized_id:
                raise ValidationError(gettext("Invalid external identifier."))
            item = read_client.get(item_type, normalized_id)
        with transaction.atomic():
            sync_external_item(connection, client, entity_type, item_type, item)
        return True
    except SyncLeaseLostError:
        raise
    except Exception as exc:
        # One bad record must not block the rest; it stays in ERROR until it syncs.
        logger.warning("GLPI %s %s failed to sync", item_type, normalized_id or external_id, exc_info=True)
        if normalized_id:
            try:
                mapping = resolve_by_external_id(
                    ExternalMapping.objects.filter(connection=connection, external_type=item_type),
                    normalized_id,
                    error_message=gettext(
                        "Multiple GLPI mappings match the normalized external identifier {value0}."
                    ).format(value0=f"{normalized_id}"),
                )
            except ValidationError as collision:
                ExternalMapping.objects.alias(number=ExternalNumber()).filter(
                    connection=connection, external_type=item_type, number=normalized_id
                ).update(state=SyncState.ERROR, last_error=collision.messages[0], updated_at=timezone.now())
                return False
            if mapping is None:
                mapping, _ = ExternalMapping.objects.get_or_create(
                    connection=connection,
                    external_type=item_type,
                    external_id=normalized_id,
                    defaults={"entity_type": entity_type},
                )
            elif mapping.external_id != normalized_id:
                mapping.external_id = normalized_id
            mapping.state = SyncState.ERROR
            mapping.last_error = sanitize_connection_error(connection, exc)
            mapping.save(update_fields=["external_id", "state", "last_error", "updated_at"])
        return False


@job_handler("glpi.sync_connection")
def sync_connection(payload: dict) -> dict:
    connection = GLPIConnection.objects.get(pk=payload["connection_id"], enabled=True)
    with _connection_sync_guard(connection.pk):
        connection.refresh_from_db()
        if not connection.enabled:
            raise ValidationError(gettext("The connection is disabled."))
        client = None
        processed = 0
        pushed = 0
        failed = 0
        attempted = 0
        pages = 0
        deadline = time.monotonic() + settings.GLPI_SYNC_MAX_SECONDS
        seen_pages = set()
        resource_errors = []
        glpi_suppliers = []
        retry_failed = 0
        started_at = timezone.now()
        watermark = connection.operational_synced_at
        modified_since = watermark - INCREMENTAL_OVERLAP if watermark else None
        operational_complete = True
        try:
            client = client_for(connection)
            resources = list(SYNC_RESOURCES)
            if connection.operational_unit_id:
                resources += [("TICKET", "Ticket"), ("PROBLEM", "Problem"), ("CHANGE", "Change")]
            for entity_type, item_type in resources:
                operational = item_type in {"Ticket", "Problem", "Change"} and connection.operational_unit_id
                read_client = getattr(client, "legacy", client) if operational else client
                # Operational history only grows: read what changed since the last complete read.
                list_options = {"modified_since": modified_since} if operational else {}
                seen_ids = set()
                start = 0
                legacy_counter = getattr(read_client, "legacy", read_client)
                try:
                    cache_ctx = (
                        read_client.preserve_list_cache()
                        if isinstance(read_client, BaseGLPIClient)
                        else nullcontext()
                    )
                    with cache_ctx:
                        while True:
                            _verify_sync_lease()
                            if time.monotonic() >= deadline:
                                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
                            has_cached = isinstance(
                                read_client, BaseGLPIClient
                            ) and read_client._has_cached_list(item_type, list_options.get("modified_since"))
                            if not has_cached and pages >= settings.GLPI_SYNC_MAX_PAGES:
                                raise GLPIError(gettext("GLPI synchronization exceeded the page limit."))
                            call_options = dict(list_options)
                            if isinstance(read_client, BaseGLPIClient):
                                call_options.update(
                                    deadline=deadline,
                                    max_pages=settings.GLPI_SYNC_MAX_PAGES - pages,
                                    max_items=settings.GLPI_SYNC_MAX_ITEMS - attempted,
                                )
                            fetched_before = (
                                read_client.pages_fetched if isinstance(read_client, BaseGLPIClient) else None
                            )
                            failed_list = False
                            try:
                                items = read_client.list(item_type, start=start, limit=200, **call_options)
                            except Exception:
                                failed_list = True
                                raise
                            finally:
                                fetched_after = (
                                    read_client.pages_fetched
                                    if isinstance(read_client, BaseGLPIClient)
                                    else None
                                )
                                if isinstance(fetched_before, int) and isinstance(fetched_after, int):
                                    delta = fetched_after - fetched_before
                                    pages += max(1, delta) if failed_list and not has_cached else delta
                                else:
                                    pages += 1
                            fingerprint = (
                                item_type,
                                tuple(
                                    "" if item.get("id") is None else str(item.get("id")) for item in items
                                ),
                            )
                            if items and fingerprint in seen_pages:
                                raise GLPIError(
                                    gettext("The GLPI pagination of {value0} did not advance.").format(
                                        value0=f"{item_type}"
                                    )
                                )
                            seen_pages.add(fingerprint)
                            if attempted + len(items) > settings.GLPI_SYNC_MAX_ITEMS:
                                raise GLPIError(
                                    gettext("GLPI synchronization exceeded the total limit of items.")
                                )
                            if item_type == "Supplier":
                                glpi_suppliers.extend(items)
                            for item in items:
                                external_id = _normalize_external_id(item.get("id"))
                                if external_id:
                                    seen_ids.add(external_id)
                                attempted += 1
                                if _sync_item(
                                    connection, client, entity_type, item_type, external_id, item, read_client
                                ):
                                    processed += 1
                                else:
                                    failed += 1
                            if len(items) < 200:
                                break
                            start += len(items)
                    if operational:
                        # Failed records older than the watermark are not listed again: retry them directly.
                        for external_id in ExternalMapping.objects.filter(
                            connection=connection, external_type=item_type, state=SyncState.ERROR
                        ).values_list("external_id", flat=True):
                            normalized_id = _normalize_external_id(external_id)
                            if normalized_id in seen_ids:
                                continue
                            if normalized_id:
                                seen_ids.add(normalized_id)
                            _verify_sync_lease()
                            if time.monotonic() >= deadline:
                                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
                            if attempted >= settings.GLPI_SYNC_MAX_ITEMS:
                                raise GLPIError(
                                    gettext("GLPI synchronization exceeded the total limit of items.")
                                )
                            attempted += 1
                            if _sync_item(
                                connection,
                                client,
                                entity_type,
                                item_type,
                                external_id,
                                None,
                                read_client,
                            ):
                                processed += 1
                            else:
                                # A record purged in GLPI keeps failing here; it must not fail the whole run.
                                retry_failed += 1
                except GLPIError as exc:
                    if isinstance(exc, SyncLeaseLostError) or time.monotonic() >= deadline:
                        raise
                    # A failing item type must not block the others nor the supplier push.
                    logger.warning("GLPI %s synchronization failed", item_type, exc_info=True)
                    resource_errors.append(f"{item_type}: {exc}")
                    operational_complete = operational_complete and not operational
                finally:
                    invalidate = getattr(legacy_counter, "_invalidate_item_list", None)
                    if callable(invalidate):
                        invalidate(item_type)
            if failed and not processed:
                raise GLPIError(gettext("No GLPI record could be synchronized."))
            if connection.operational_unit_id and operational_complete:
                _verify_sync_lease()
                connection.operational_synced_at = started_at
                connection.save(update_fields=["operational_synced_at", "updated_at"])
            failed += retry_failed
            if time.monotonic() >= deadline:
                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
            _verify_sync_lease()
            pushed, push_failed, push_errors = push_unmapped(
                connection,
                client,
                deadline=deadline,
                max_items=settings.GLPI_SYNC_MAX_ITEMS - attempted,
                glpi_suppliers=glpi_suppliers,
            )
            failed += push_failed
            if resource_errors:
                raise GLPIError("; ".join(resource_errors))
            _verify_sync_lease()
            connection.last_sync_at = timezone.now()
            raw_error = "; ".join(
                [gettext("{value0} GLPI records failed; see the mappings in error.").format(value0=failed)]
                + push_errors
                if failed
                else []
            )
            connection.last_error = sanitize_connection_error(connection, raw_error) if raw_error else ""
            connection.save(update_fields=["last_sync_at", "last_error", "updated_at"])
        except SyncLeaseLostError:
            raise
        except Exception as exc:
            connection.last_error = sanitize_connection_error(connection, exc)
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
    raw_id = next(
        (
            candidate
            for candidate in (data.get("id"), data.get("item_id"), embedded.get("id"))
            if candidate not in (None, "")
        ),
        "",
    )
    if type(raw_id) is int:
        raw_id = str(raw_id)
    if not resolved or raw_id in (None, ""):
        event.state = WebhookState.FAILED
        event.error = gettext("Payload without recognized external type or identifier.")
        event.processed_at = timezone.now()
        event.save(update_fields=["state", "error", "processed_at"])
        raise ValueError(event.error)
    entity_type, item_type = resolved
    client = None
    try:
        external_id = validate_external_id(raw_id)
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
        # Keep an applied supplier update locked until its synchronization baseline is recorded.
        with transaction.atomic():
            mapping = sync_external_item(
                event.connection,
                client,
                entity_type,
                item_type,
                incoming,
            )
    except Exception as exc:
        event.state = WebhookState.FAILED
        event.error = sanitize_connection_error(event.connection, exc)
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
    from core.audit import audit_actor_id

    mapping = ExternalMapping.objects.select_related("connection").get(pk=payload["mapping_id"])
    resolution_id = payload.get("resolution_id")

    def superseded(current):
        return {"mapping_id": str(current.pk), "state": current.state, "superseded": True}

    def obsolete(current):
        intent = current.reconciliation
        if resolution_id:
            return intent.get("id") != resolution_id
        return bool(intent.get("id")) and (
            intent["choice"] != payload["choice"] or intent["actor_id"] != audit_actor_id.get()
        )

    intent = mapping.reconciliation
    if obsolete(mapping):
        return superseded(mapping)
    if not resolution_id and intent.get("id"):
        # A legacy job may recover its own committed send, not a newer actor's decision.
        resolution_id = intent["id"]
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."))
    client = client_for(mapping.connection)
    try:
        mapping = reconcile_mapping(mapping, payload["choice"], client, resolution_id=resolution_id)
    except (PermissionDenied, ValidationError):
        current = ExternalMapping.objects.get(pk=mapping.pk)
        if obsolete(current):
            return superseded(current)
        raise
    finally:
        close_client(client)
    return {"mapping_id": str(mapping.pk), "state": mapping.state}
