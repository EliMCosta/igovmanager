from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext

from governance.models import (
    NodeKind,
    Supplier,
    SupplierStatus,
    TopologyNode,
)
from governance.models.contracts import tax_id_key
from integrations.glpi import BaseGLPIClient, GLPIError, resolve_by_external_id, validate_external_id
from integrations.identifiers import ExternalNumber
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    SyncDirection,
    SyncState,
)

logger = logging.getLogger(__name__)

SYNC_RESOURCES = [
    (ExternalEntityType.CI, "Computer"),
    (ExternalEntityType.CI, "NetworkEquipment"),
    (ExternalEntityType.CI, "Appliance"),
    (ExternalEntityType.CI, "Software"),
    (ExternalEntityType.SUPPLIER, "Supplier"),
]

PENDING_SUPPLIER_NOTE = "Supporting record created by GLPI synchronization; supplier reconciliation pending."
# Placeholder suppliers left by the former GLPI contract synchronization: never pushed to GLPI.
# Read markers and names already stored by Portuguese installations without rewriting them.
LEGACY_PENDING_SUPPLIER_NOTE = (
    "Registro auxiliar criado pela sincronização GLPI; fornecedor pendente de conciliação."
)
PENDING_SUPPLIER_NOTES = (PENDING_SUPPLIER_NOTE, LEGACY_PENDING_SUPPLIER_NOTE)


WEBHOOK_ENTITY_TYPES = {
    "problem": (ExternalEntityType.PROBLEM, "Problem"),
    "computer": (ExternalEntityType.CI, "Computer"),
    "networkequipment": (ExternalEntityType.CI, "NetworkEquipment"),
    "appliance": (ExternalEntityType.CI, "Appliance"),
    "software": (ExternalEntityType.CI, "Software"),
    "supplier": (ExternalEntityType.SUPPLIER, "Supplier"),
    "ticket": (ExternalEntityType.TICKET, "Ticket"),
    "change": (ExternalEntityType.CHANGE, "Change"),
}


def webhook_entity(item_type: str):
    return WEBHOOK_ENTITY_TYPES.get(item_type.replace("-", "_").lower())


def _glpi_tax_id(item: dict) -> str:
    return str(item.get("registration_number") or item.get("tax_id") or "").strip()


def normalize_external(
    entity_type: str, item_type: str, item: dict, external_id: str, *, tax_country: str
) -> dict:
    if entity_type == ExternalEntityType.CI:
        return {
            "label": str(item.get("name") or f"{item_type} {external_id}")[:255],
            "active": not bool(item.get("is_deleted", False)),
        }
    if entity_type == ExternalEntityType.SUPPLIER:
        return {
            "legal_name": str(
                item.get("name") or gettext("GLPI {value0} supplier").format(value0=f"{external_id}")
            )[:255],
            "trade_name": str(item.get("commercial_name") or item.get("comment") or "")[:255],
            "tax_id": _glpi_tax_id(item),
            "tax_country": tax_country,
            "status": (SupplierStatus.INACTIVE if item.get("is_deleted", False) else SupplierStatus.ACTIVE),
        }
    return {
        "name": str(item.get("name") or "")[:255],
        "status": str(item.get("status") or item.get("status_id") or "")[:80],
        "updated_at": str(item.get("date_mod") or item.get("updated_at") or "")[:80],
    }


def _mapping_local(mapping: ExternalMapping):
    models = {
        ExternalEntityType.CI: TopologyNode,
        ExternalEntityType.SUPPLIER: Supplier,
    }
    model = models.get(mapping.entity_type)
    return model.objects.filter(pk=mapping.local_id).first() if model and mapping.local_id else None


def local_payload(mapping: ExternalMapping) -> dict:
    item = _mapping_local(mapping)
    if isinstance(item, TopologyNode):
        return {"label": item.label, "active": item.active}
    if isinstance(item, Supplier):
        return {
            "legal_name": item.legal_name,
            "trade_name": item.trade_name,
            "tax_id": item.tax_id,
            "tax_country": item.tax_country,
            # GLPI only knows active and inactive: a block is a local sanction, shared as active.
            "status": SupplierStatus.ACTIVE if item.status == SupplierStatus.BLOCKED else item.status,
        }
    return {}


def _shared_external(entity_type: str, payload: dict) -> dict:
    if entity_type == ExternalEntityType.SUPPLIER:
        # GLPI exposes an address country, not an issuing jurisdiction. Keep the
        # locally confirmed tax country independent of shared supplier fields.
        return {key: value for key, value in payload.items() if key != "tax_country"}
    return payload


def _project_local(local: dict, external: dict) -> dict:
    return {key: local.get(key) for key in external}


def _link_existing(mapping: ExternalMapping, external: dict) -> None:
    if mapping.local_id:
        return
    item = None
    if mapping.entity_type == ExternalEntityType.SUPPLIER and external["tax_id"]:
        # The caller then compares both sides as a first content: a difference becomes a conflict.
        mapped = ExternalMapping.objects.filter(
            entity_type=ExternalEntityType.SUPPLIER, local_id__isnull=False
        ).values("local_id")
        item = (
            Supplier.objects.same_tax_id(external["tax_id"], external["tax_country"])
            .exclude(pk__in=mapped)
            .first()
        )
    if item:
        mapping.local_id = item.pk
        mapping.save(update_fields=["local_id", "updated_at"])


@transaction.atomic
def apply_external(mapping: ExternalMapping, external: dict, raw: dict | None = None):
    from governance.services.execution_authority import external_observation

    with external_observation():
        return _apply_observed_external(mapping, external, raw)


ALLOWED_CI_METADATA_KEYS = frozenset(
    {
        "id",
        "name",
        "serial",
        "otherserial",
        "uuid",
        "states_id",
        "locations_id",
        "manufacturers_id",
        "groups_id",
        "entities_id",
        "is_dynamic",
        "is_deleted",
        "date_mod",
        "date_creation",
        "itemtype",
    }
)
MAX_CI_METADATA_VALUE_LENGTH = 500


def _sanitize_ci_metadata(raw: dict | None) -> dict:
    """Persist only an allowlisted, size-bounded subset of GLPI CI attributes (API10 defense)."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict = {}
    for key in ALLOWED_CI_METADATA_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if value is None or isinstance(value, (bool, int, float)):
            cleaned[key] = value
        elif isinstance(value, str):
            cleaned[key] = value[:MAX_CI_METADATA_VALUE_LENGTH]
    return cleaned


def _apply_observed_external(mapping: ExternalMapping, external: dict, raw: dict | None = None):
    item = _mapping_local(mapping)
    if mapping.entity_type == ExternalEntityType.CI:
        canonical_external_id = f"{mapping.external_type}:{mapping.external_id}"
        defaults = {
            "kind": NodeKind.CI,
            "label": external["label"],
            "active": external["active"],
            "metadata": _sanitize_ci_metadata(raw),
        }
        source = f"GLPI:{mapping.connection_id}"
        should_normalize_id = item is None or item.external_source == source
        if should_normalize_id:
            candidates = TopologyNode.objects.alias(identifier=ExternalNumber(after_type=True)).filter(
                external_source=source, identifier=canonical_external_id
            )
            matches = list(candidates.order_by()[:2])
            if len(matches) > 1 or (matches and item and matches[0].pk != item.pk):
                raise GLPIError(
                    gettext(
                        "Multiple GLPI configuration items match the normalized external identifier {value0}."
                    ).format(value0=f"{mapping.external_id}")
                )
            if matches:
                item = matches[0]
        if item:
            changed_fields = [field for field, value in defaults.items() if getattr(item, field) != value]
            if should_normalize_id and item.external_id != canonical_external_id:
                item.external_id = canonical_external_id
                changed_fields.append("external_id")
            if changed_fields:
                for field in changed_fields:
                    if field in defaults:
                        setattr(item, field, defaults[field])
                item.save()
        else:
            item, _ = TopologyNode.objects.update_or_create(
                external_source=f"GLPI:{mapping.connection_id}",
                external_id=canonical_external_id,
                defaults=defaults,
            )
    elif mapping.entity_type == ExternalEntityType.SUPPLIER:
        if not item:
            item = Supplier(legal_name=external["legal_name"])
        item.legal_name = external["legal_name"]
        item.trade_name = external["trade_name"]
        if item.tax_id != external["tax_id"] or not item.tax_country:
            # Conflict versions leave the tax country out of the shared fields.
            tax_country = external.get("tax_country", mapping.connection.supplier_tax_country)
            item.tax_country = tax_country if external["tax_id"] else ""
        item.tax_id = external["tax_id"]
        if item.status != SupplierStatus.BLOCKED:
            item.status = external["status"]
        item.full_clean()
        item.save()
    else:
        return None
    target_local_id = item.pk if item else None
    if mapping.local_id != target_local_id:
        mapping.local_id = target_local_id
        mapping.save(update_fields=["local_id", "updated_at"])
    return item


def _mark_synced(
    mapping: ExternalMapping, external: dict, *, confirmed_local: dict | None = None
) -> ExternalMapping:
    shared_external = _shared_external(mapping.entity_type, external)
    local = _project_local(local_payload(mapping), shared_external)
    if confirmed_local is not None:
        if local != confirmed_local:
            return _mark_conflict(
                mapping,
                local,
                shared_external,
                gettext(
                    "The local record changed during synchronization. Review the versions and choose again."
                ),
            )
        # A later edit must still differ from the baseline, even if it commits after this check.
        local = confirmed_local
    mapping.mark_synced(local, shared_external)
    return mapping


def _mark_conflict(mapping: ExternalMapping, local: dict, external: dict, reason: str) -> ExternalMapping:
    mapping.state = SyncState.CONFLICT
    mapping.conflict = {
        "reason": reason,
        "local": local,
        "external": external,
        "baseline_local": mapping.baseline_local,
        "baseline_external": mapping.baseline_external,
    }
    mapping.last_error = ""
    mapping.save(update_fields=["state", "conflict", "last_error", "updated_at"])
    return mapping


def to_glpi_payload(mapping: ExternalMapping, local: dict) -> dict:
    if mapping.entity_type == ExternalEntityType.SUPPLIER:
        return {
            "name": local["legal_name"],
            "comment": local["trade_name"],
            "registration_number": local["tax_id"],
            "is_deleted": local["status"] == SupplierStatus.INACTIVE,
        }
    raise GLPIError(gettext("Type {value0} is read-only in GLPI.").format(value0=f"{mapping.entity_type}"))


def sync_external_item(
    connection: GLPIConnection,
    client: BaseGLPIClient,
    entity_type: str,
    item_type: str,
    item: dict,
) -> ExternalMapping:
    raw_id = item.get("id")
    if type(raw_id) is int:
        raw_id = str(raw_id)
    if not raw_id:
        raise GLPIError(gettext("{value0} without external identifier.").format(value0=f"{item_type}"))
    try:
        external_id = validate_external_id(raw_id)
    except ValidationError as exc:
        raise GLPIError(
            gettext("Invalid external identifier for {value0}.").format(value0=f"{item_type}")
        ) from exc
    external = normalize_external(
        entity_type, item_type, item, external_id, tax_country=connection.supplier_tax_country
    )
    try:
        mapping = resolve_by_external_id(
            ExternalMapping.objects.filter(connection=connection, external_type=item_type),
            external_id,
            error_message=gettext(
                "Multiple GLPI mappings match the normalized external identifier {value0}."
            ).format(value0=f"{external_id}"),
        )
    except ValidationError as exc:
        raise GLPIError(exc.messages[0]) from exc
    if mapping is None:
        mapping, _ = ExternalMapping.objects.get_or_create(
            connection=connection,
            external_type=item_type,
            external_id=external_id,
            defaults={"entity_type": entity_type},
        )
    elif mapping.external_id != external_id:
        mapping.external_id = external_id
        mapping.save(update_fields=["external_id", "updated_at"])
    if mapping.entity_type != entity_type:
        raise GLPIError(
            gettext("Mapping {value0} has incompatible local type.").format(value0=f"{mapping.pk}")
        )
    if mapping.state == SyncState.CONFLICT:
        return mapping
    _link_existing(mapping, external)
    shared_external = _shared_external(entity_type, external)

    if entity_type == ExternalEntityType.CI:
        apply_external(mapping, external, item)
        return _mark_synced(mapping, external)
    if entity_type in {ExternalEntityType.TICKET, ExternalEntityType.CHANGE, ExternalEntityType.PROBLEM}:
        from integrations.operations import import_record

        import_record(connection, item_type, {**item, "id": external_id})
        mapping.state = SyncState.SYNCED
        mapping.baseline_external = shared_external
        mapping.conflict = {}
        mapping.last_error = ""
        mapping.last_synced_at = timezone.now()
        mapping.save(
            update_fields=[
                "state",
                "baseline_external",
                "conflict",
                "last_error",
                "last_synced_at",
                "updated_at",
            ]
        )
        return mapping

    if not mapping.local_id:
        apply_external(mapping, external, item)
        return _mark_synced(mapping, external)

    current_local = _project_local(local_payload(mapping), shared_external)
    if not mapping.baseline_external and not mapping.baseline_local:
        if current_local != shared_external:
            return _mark_conflict(
                mapping,
                current_local,
                shared_external,
                gettext("Existing local record differs from the first content received from GLPI."),
            )
        return _mark_synced(mapping, external)

    external_changed = shared_external != mapping.baseline_external
    local_changed = current_local != mapping.baseline_local
    if external_changed and local_changed and current_local != shared_external:
        return _mark_conflict(
            mapping,
            current_local,
            shared_external,
            gettext("GLPI and platform have changed shared fields since the last sync."),
        )
    if external_changed:
        apply_external(mapping, external, item)
        return _mark_synced(mapping, external)
    if local_changed:
        if connection.direction != SyncDirection.BIDIRECTIONAL:
            return _mark_conflict(
                mapping,
                current_local,
                shared_external,
                gettext("The local record diverged, but the connection is configured as read-only."),
            )
        client.update(item_type, external_id, to_glpi_payload(mapping, current_local))
        written_item = client.get(item_type, external_id)
        written_external = normalize_external(
            entity_type,
            item_type,
            written_item,
            external_id,
            tax_country=connection.supplier_tax_country,
        )
        written_shared = _shared_external(entity_type, written_external)
        if written_shared != current_local:
            return _mark_conflict(
                mapping,
                current_local,
                written_shared,
                gettext("GLPI did not persist in all shared fields sent by iGovManager."),
            )
        return _mark_synced(mapping, written_external, confirmed_local=current_local)
    if mapping.state == SyncState.ERROR:
        mapping.state, mapping.last_error = SyncState.SYNCED, ""
        mapping.save(update_fields=["state", "last_error", "updated_at"])
    return mapping


def _created_id(result: Any) -> str:
    if isinstance(result, dict):
        value = result.get("id")
    elif isinstance(result, list) and result and isinstance(result[0], dict):
        value = result[0].get("id")
    else:
        value = None
    candidate = str(value) if type(value) is int else value
    try:
        return validate_external_id(candidate)
    except ValidationError as exc:
        raise GLPIError(gettext("GLPI did not return the identifier of the created record.")) from exc


class SyncLeaseLostError(GLPIError):
    """Raised when the background worker no longer owns the active job lease."""


def _verify_sync_lease() -> None:
    from core.models import BackgroundJob, JobStatus
    from core.telemetry import job_attempt

    attempt = job_attempt.get()
    if attempt is None:
        return
    pk, number, locked_at, worker = attempt
    current = (
        BackgroundJob.objects.filter(pk=pk)
        .values_list("status", "attempts", "locked_at", "locked_by", "heartbeat_at")
        .first()
    )
    if current is None or current[:4] != (JobStatus.RUNNING, number, locked_at, worker):
        raise SyncLeaseLostError("GLPI synchronization worker lease is no longer active.")
    last_seen = current[4] or locked_at
    if last_seen is not None and last_seen < timezone.now() - timedelta(
        seconds=settings.JOB_LOCK_TIMEOUT_SECONDS
    ):
        raise SyncLeaseLostError("GLPI synchronization worker lease expired.")


def _create_mapping_for_local(
    connection: GLPIConnection,
    client: BaseGLPIClient,
    entity_type: str,
    item_type: str,
    item,
) -> ExternalMapping:
    provisional = ExternalMapping(
        connection=connection,
        entity_type=entity_type,
        external_type=item_type,
        external_id="pending",
        local_id=item.pk,
    )
    local = local_payload(provisional)
    external_id = _created_id(client.create(item_type, to_glpi_payload(provisional, local)))
    try:
        with transaction.atomic():
            mapping, created = ExternalMapping.objects.get_or_create(
                connection=connection,
                external_type=item_type,
                external_id=external_id,
                defaults={
                    "entity_type": entity_type,
                    "local_id": item.pk,
                    "state": SyncState.PENDING,
                },
            )
    except IntegrityError as exc:
        mapping = ExternalMapping.objects.filter(
            connection=connection,
            external_type=item_type,
            external_id=external_id,
        ).first()
        if mapping is None:
            local_owner = ExternalMapping.objects.filter(
                entity_type=entity_type,
                local_id=item.pk,
            ).first()
            if local_owner is not None and local_owner.connection_id == connection.pk:
                return local_owner
            raise GLPIError(
                gettext("Local record {value0} was concurrently linked to another external mapping.").format(
                    value0=f"{item.pk}"
                )
            ) from exc
        created = False
    if not created:
        if not mapping.local_id:
            try:
                with transaction.atomic():
                    mapping.local_id = item.pk
                    mapping.save(update_fields=["local_id", "updated_at"])
            except IntegrityError as exc:
                raise GLPIError(
                    gettext(
                        "Local record {value0} was concurrently linked to another external mapping."
                    ).format(value0=f"{item.pk}")
                ) from exc
        elif mapping.local_id != item.pk:
            raise GLPIError(
                gettext("External record {value0} is already linked to another local record.").format(
                    value0=f"{external_id}"
                )
            )
        if mapping.state in {SyncState.SYNCED, SyncState.CONFLICT}:
            return mapping
    written_item = client.get(item_type, external_id)
    written_external = normalize_external(
        entity_type, item_type, written_item, external_id, tax_country=connection.supplier_tax_country
    )
    written_shared = _shared_external(entity_type, written_external)
    projected_local = _project_local(local, written_shared)
    if written_shared != projected_local:
        return _mark_conflict(
            mapping,
            projected_local,
            written_shared,
            gettext("GLPI did not persist in all fields of the new record sent by iGovManager."),
        )
    return _mark_synced(mapping, written_external, confirmed_local=projected_local)


def push_unmapped(
    connection: GLPIConnection,
    client: BaseGLPIClient,
    *,
    deadline: float | None = None,
    max_items: int | None = None,
    glpi_suppliers: Iterable[dict] = (),
) -> tuple[int, int, list[str]]:
    """Create in GLPI the local suppliers it lacks; ``glpi_suppliers`` are the ones it listed.

    Returns the suppliers created, those that failed, and "<name>: <error>" for the failures
    that left no mapping to show the error.
    """
    if connection.direction != SyncDirection.BIDIRECTIONAL:
        return 0, 0, []
    _verify_sync_lease()
    created = failed = attempted = 0
    unmapped_errors = []
    # The client has no search: skip what GLPI listed with the same tax identifier, which the
    # incoming sync links, even when that item failed to sync this time.
    listed_tax_ids = {tax_id_key(_glpi_tax_id(item)) for item in glpi_suppliers} - {""}
    mapped_suppliers = ExternalMapping.objects.filter(
        entity_type=ExternalEntityType.SUPPLIER,
        local_id__isnull=False,
    ).values("local_id")
    for supplier in Supplier.objects.exclude(pk__in=mapped_suppliers).exclude(
        notes__in=PENDING_SUPPLIER_NOTES
    ):
        _verify_sync_lease()
        if deadline is not None and time.monotonic() >= deadline:
            raise GLPIError(gettext("The GLPI shipment exceeded the total budget for synchronization."))
        if supplier.tax_country == connection.supplier_tax_country and (
            tax_id_key(supplier.tax_id) in listed_tax_ids
        ):
            continue
        if max_items is not None and attempted >= max_items:
            raise GLPIError(gettext("The GLPI shipment exceeded the total budget for synchronization."))
        attempted += 1
        try:
            _create_mapping_for_local(connection, client, ExternalEntityType.SUPPLIER, "Supplier", supplier)
        except SyncLeaseLostError:
            raise
        except Exception as exc:
            from integrations.security import sanitize_connection_error

            # One refused supplier must not stop the others; a record GLPI created keeps its mapping.
            logger.warning("GLPI supplier %s failed to push", supplier.pk, exc_info=True)
            safe_error = sanitize_connection_error(connection, exc)
            existing = ExternalMapping.objects.filter(
                connection=connection, entity_type=ExternalEntityType.SUPPLIER, local_id=supplier.pk
            )
            if not existing.exists():
                unmapped_errors.append(f"{supplier.legal_name}: {safe_error}")
            else:
                existing.exclude(state__in=[SyncState.SYNCED, SyncState.CONFLICT]).update(
                    state=SyncState.ERROR, last_error=safe_error, updated_at=timezone.now()
                )
            failed += 1
            continue
        created += 1
    return created, failed, unmapped_errors


def reconcile_mapping(
    mapping: ExternalMapping, choice: str, client: BaseGLPIClient, *, resolution_id=None
) -> ExternalMapping:
    if choice == "local":
        from integrations.reconciliation import reconcile_local

        return reconcile_local(mapping, client, resolution_id=resolution_id)
    with transaction.atomic():
        return _reconcile_external(mapping, choice, resolution_id=resolution_id)


def _reconcile_external(mapping, choice, *, resolution_id=None):
    from integrations.reconciliation import (
        _review,
        authorize,
        connection_version,
        locked_mapping,
        mapping_version,
    )

    mapping = locked_mapping(mapping.pk)
    intent = mapping.reconciliation
    if resolution_id:
        if intent.get("id") != resolution_id:
            raise ValidationError(gettext("The conciliation decision is no longer current."))
        authorize(intent)
        if intent.get("phase") in {"completed", "review"}:
            return mapping
    if intent.get("phase") in {"prepared", "sending"} and intent["choice"] != choice:
        raise ValidationError(gettext("A conciliation decision is already pending for this mapping."))
    if intent.get("phase") in {"prepared", "sending"}:
        authorize(intent)
        if (
            mapping_version(mapping) != intent["mapping_version"]
            or connection_version(mapping.connection) != intent["connection_version"]
        ):
            return _review(
                mapping,
                intent,
                gettext("The source or connection changed. Review the versions and choose again."),
            )
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."))
    if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
        raise ValidationError(gettext("The mapping does not have a conciliable conflict."))
    selected = mapping.conflict.get(choice)
    if not isinstance(selected, dict):
        raise ValidationError(gettext("The content chosen is not available for conciliation."))
    external = mapping.conflict.get("external")
    previous_local = mapping.conflict.get("local")
    if not isinstance(external, dict) or not isinstance(previous_local, dict):
        raise ValidationError(
            gettext("The conflict does not have the two versions necessary for conciliation.")
        )
    current_local = _project_local(local_payload(mapping), previous_local)
    if current_local != previous_local:
        if intent:
            intent["phase"] = "review"
            mapping.reconciliation = intent
            mapping.save(update_fields=["reconciliation", "updated_at"])
        return _mark_conflict(
            mapping,
            current_local,
            external,
            gettext(
                "The local record changed after the conflict was identified. Review the versions and choose again."
            ),
        )
    if choice == "external":
        apply_external(mapping, selected)
        if intent:
            intent["phase"] = "completed"
            mapping.reconciliation = intent
        return _mark_synced(mapping, selected)
