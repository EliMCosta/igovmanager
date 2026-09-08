from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import OrganizationUnit
from governance.models import (
    Contract,
    ContractInstrument,
    ContractStatus,
    InstrumentType,
    NodeKind,
    RelationKind,
    Supplier,
    SupplierStatus,
    TopologyEdge,
    TopologyNode,
    normalize_cnpj,
    validate_cnpj,
)
from integrations.glpi import BaseGLPIClient, GLPIError
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    SyncDirection,
    SyncState,
)

SYNC_RESOURCES = [
    (ExternalEntityType.CI, "Computer"),
    (ExternalEntityType.CI, "NetworkEquipment"),
    (ExternalEntityType.CI, "Appliance"),
    (ExternalEntityType.CI, "Software"),
    (ExternalEntityType.SUPPLIER, "Supplier"),
    (ExternalEntityType.CONTRACT, "Contract"),
    (ExternalEntityType.CONTRACT_CI, "Contract_Item"),
]

PENDING_SUPPLIER_NOTE = (
    "Registro auxiliar criado pela sincronização GLPI; fornecedor pendente de conciliação."
)

WEBHOOK_ENTITY_TYPES = {
    "computer": (ExternalEntityType.CI, "Computer"),
    "networkequipment": (ExternalEntityType.CI, "NetworkEquipment"),
    "appliance": (ExternalEntityType.CI, "Appliance"),
    "software": (ExternalEntityType.CI, "Software"),
    "supplier": (ExternalEntityType.SUPPLIER, "Supplier"),
    "contract": (ExternalEntityType.CONTRACT, "Contract"),
    "contract_item": (ExternalEntityType.CONTRACT_CI, "Contract_Item"),
    "ticket": (ExternalEntityType.TICKET, "Ticket"),
    "change": (ExternalEntityType.CHANGE, "Change"),
}


def webhook_entity(item_type: str):
    return WEBHOOK_ENTITY_TYPES.get(item_type.replace("-", "_").lower())


def _foreign_id(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("id")
    elif isinstance(value, list):
        value = value[0].get("id") if value and isinstance(value[0], dict) else (value[0] if value else "")
    return str(value or "")


def _date(value: Any) -> str | None:
    if not value:
        return None
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def _decimal(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        return str(Decimal(str(value)).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return None


def _safe_cnpj(value: Any) -> str:
    cnpj = normalize_cnpj(str(value or ""))
    try:
        validate_cnpj(cnpj)
    except ValidationError:
        return ""
    return cnpj


def _contract_number_and_year(item: dict, external_id: str, start_date: str | None) -> tuple[str, int]:
    raw_number = str(item.get("num") or item.get("number") or item.get("name") or external_id).strip()
    year = date.fromisoformat(start_date).year if start_date else timezone.localdate().year
    if "/" in raw_number:
        candidate, separator, suffix = raw_number.rpartition("/")
        if separator and suffix.isdigit() and len(suffix) == 4:
            raw_number, year = candidate, int(suffix)
    return raw_number[:60] or external_id[:60], year


def _add_months(start: str | None, months: Any) -> str | None:
    if not start or not months:
        return None
    try:
        source = date.fromisoformat(start)
        offset = int(months)
    except (ValueError, TypeError):
        return None
    index = source.month - 1 + offset
    year = source.year + index // 12
    month = index % 12 + 1
    day = min(source.day, calendar.monthrange(year, month)[1])
    return date(year, month, day).isoformat()


def _duration_months(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    try:
        first = date.fromisoformat(start)
        last = date.fromisoformat(end)
    except ValueError:
        return None
    months = (last.year - first.year) * 12 + last.month - first.month
    return max(0, months + int(last.day > first.day))


def normalize_external(entity_type: str, item_type: str, item: dict, external_id: str) -> dict:
    if entity_type == ExternalEntityType.CI:
        return {
            "label": str(item.get("name") or f"{item_type} {external_id}")[:255],
            "active": not bool(item.get("is_deleted", False)),
        }
    if entity_type == ExternalEntityType.SUPPLIER:
        return {
            "legal_name": str(item.get("name") or f"Fornecedor GLPI {external_id}")[:255],
            "trade_name": str(item.get("commercial_name") or item.get("comment") or "")[:255],
            "cnpj": _safe_cnpj(item.get("registration_number") or item.get("cnpj") or item.get("tax_id")),
            "status": (SupplierStatus.INACTIVE if item.get("is_deleted", False) else SupplierStatus.ACTIVE),
        }
    if entity_type == ExternalEntityType.CONTRACT:
        start = _date(item.get("begin_date") or item.get("start_date") or item.get("date_begin"))
        end = _date(item.get("end_date") or item.get("date_end")) or _add_months(start, item.get("duration"))
        number, year = _contract_number_and_year(item, external_id, start)
        return {
            "number": number,
            "year": year,
            "object": str(item.get("name") or item.get("comment") or f"Contrato GLPI {external_id}"),
            "start_date": start,
            "end_date": end,
            "current_value": _decimal(item.get("cost") or item.get("value")),
            "status": ContractStatus.CLOSED if item.get("is_deleted", False) else ContractStatus.NORMAL,
            "supplier_external_id": _foreign_id(
                item.get("suppliers_id") or item.get("supplier") or item.get("suppliers")
            ),
            "entity_external_id": _foreign_id(item.get("entities_id") or item.get("entity")),
            "entity_name": str(item.get("entity_name") or ""),
        }
    if entity_type == ExternalEntityType.CONTRACT_CI:
        return {
            "contract_external_id": _foreign_id(item.get("contracts_id") or item.get("contract")),
            "ci_external_id": _foreign_id(item.get("items_id") or item.get("item")),
            "ci_external_type": str(item.get("itemtype") or item.get("item_type") or "Computer"),
            "active": not bool(item.get("is_deleted", False)),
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
        ExternalEntityType.CONTRACT: Contract,
        ExternalEntityType.CONTRACT_CI: TopologyEdge,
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
            "cnpj": item.cnpj,
            "status": item.status,
        }
    if isinstance(item, Contract):
        instrument = item.instruments.filter(instrument_type=InstrumentType.ORIGINAL).first()
        supplier_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            entity_type=ExternalEntityType.SUPPLIER,
            local_id=item.supplier_id,
        ).first()
        return {
            "number": item.number,
            "year": item.year,
            "object": item.object,
            "start_date": instrument.start_date.isoformat() if instrument and instrument.start_date else None,
            "end_date": item.current_end_date.isoformat() if item.current_end_date else None,
            "current_value": str(item.current_value) if item.current_value is not None else None,
            "status": item.status,
            "supplier_external_id": supplier_mapping.external_id if supplier_mapping else "",
        }
    if isinstance(item, TopologyEdge):
        contract_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            entity_type=ExternalEntityType.CONTRACT,
            local_id=item.target.contract_id,
        ).first()
        ci_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            entity_type=ExternalEntityType.CI,
            local_id=item.source_id,
        ).first()
        return {
            "contract_external_id": contract_mapping.external_id if contract_mapping else "",
            "ci_external_id": ci_mapping.external_id if ci_mapping else "",
            "ci_external_type": ci_mapping.external_type if ci_mapping else "",
            "active": True,
        }
    return {}


def _shared_external(entity_type: str, payload: dict) -> dict:
    ignored = {"entity_external_id", "entity_name"}
    if entity_type == ExternalEntityType.CONTRACT:
        return {key: value for key, value in payload.items() if key not in ignored}
    return payload


def _project_local(local: dict, external: dict) -> dict:
    return {key: local.get(key) for key in external}


def _link_existing(mapping: ExternalMapping, external: dict) -> None:
    if mapping.local_id:
        return
    item = None
    if mapping.entity_type == ExternalEntityType.CI:
        item = TopologyNode.objects.filter(
            external_source=f"GLPI:{mapping.connection_id}",
            external_id=f"{mapping.external_type}:{mapping.external_id}",
        ).first()
    elif mapping.entity_type == ExternalEntityType.CONTRACT_CI:
        contract_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            external_type="Contract",
            external_id=external.get("contract_external_id", ""),
            local_id__isnull=False,
        ).first()
        ci_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            external_type=external.get("ci_external_type", ""),
            external_id=external.get("ci_external_id", ""),
            local_id__isnull=False,
        ).first()
        if contract_mapping and ci_mapping:
            contract_node = TopologyNode.objects.filter(contract_id=contract_mapping.local_id).first()
            item = TopologyEdge.objects.filter(
                source_id=ci_mapping.local_id,
                target=contract_node,
                relation=RelationKind.SUPPORTED_BY,
            ).first()
    if item:
        mapping.local_id = item.pk
        mapping.save(update_fields=["local_id", "updated_at"])


def _contract_supplier(mapping: ExternalMapping, external: dict) -> Supplier:
    supplier_id = str(external.get("supplier_external_id") or "")
    supplier_mapping = None
    if supplier_id:
        supplier_mapping, _ = ExternalMapping.objects.get_or_create(
            connection=mapping.connection,
            external_type="Supplier",
            external_id=supplier_id,
            defaults={"entity_type": ExternalEntityType.SUPPLIER},
        )
        if supplier_mapping.entity_type != ExternalEntityType.SUPPLIER:
            raise GLPIError(
                f"O identificador GLPI Supplier:{supplier_id} já possui um tipo incompatível."
            )
    if supplier_mapping and supplier_mapping.local_id:
        supplier = Supplier.objects.filter(pk=supplier_mapping.local_id).first()
        if supplier:
            return supplier
    label = (
        f"Fornecedor pendente do GLPI {str(mapping.connection_id)[:8]} "
        f"{supplier_id or mapping.external_id}"
    )[:255]
    supplier = Supplier.objects.filter(
        legal_name=label,
        cnpj="",
        notes=PENDING_SUPPLIER_NOTE,
    ).first()
    if not supplier:
        supplier = Supplier.objects.create(
            legal_name=label,
            cnpj="",
            notes=PENDING_SUPPLIER_NOTE,
        )
    if supplier_mapping and not supplier_mapping.local_id:
        supplier_mapping.local_id = supplier.pk
        supplier_mapping.save(update_fields=["local_id", "updated_at"])
    return supplier


def _contract_unit(mapping: ExternalMapping, external: dict) -> OrganizationUnit:
    external_id = external.get("entity_external_id") or "ROOT"
    code = f"GLPI-{str(mapping.connection_id)[:8]}-{external_id}"[:32]
    unit, _ = OrganizationUnit.objects.get_or_create(
        code=code,
        defaults={"name": external.get("entity_name") or f"Entidade GLPI {external_id}"},
    )
    return unit


@transaction.atomic
def apply_external(mapping: ExternalMapping, external: dict, raw: dict | None = None):
    item = _mapping_local(mapping)
    if mapping.entity_type == ExternalEntityType.CI:
        defaults = {
            "kind": NodeKind.CI,
            "label": external["label"],
            "active": external["active"],
            "metadata": raw or {},
        }
        if item:
            for field, value in defaults.items():
                setattr(item, field, value)
            item.save()
        else:
            item, _ = TopologyNode.objects.update_or_create(
                external_source=f"GLPI:{mapping.connection_id}",
                external_id=f"{mapping.external_type}:{mapping.external_id}",
                defaults=defaults,
            )
    elif mapping.entity_type == ExternalEntityType.SUPPLIER:
        if not item:
            item = Supplier(legal_name=external["legal_name"])
        item.legal_name = external["legal_name"]
        item.trade_name = external["trade_name"]
        item.cnpj = external["cnpj"]
        item.status = external["status"]
        item.full_clean()
        item.save()
    elif mapping.entity_type == ExternalEntityType.CONTRACT:
        supplier = _contract_supplier(mapping, external)
        if not item:
            item = Contract(
                supplier=supplier,
                unit=_contract_unit(mapping, external),
            )
        else:
            item.supplier = supplier
        item.number = external["number"]
        item.year = external["year"]
        item.object = external["object"]
        item.status = external["status"]
        item.active = external["status"] != ContractStatus.CLOSED
        item.full_clean()
        item.save()
        if any(external.get(key) for key in ("start_date", "end_date", "current_value")):
            ContractInstrument.objects.update_or_create(
                contract=item,
                instrument_type=InstrumentType.ORIGINAL,
                sequence=0,
                defaults={
                    "start_date": external.get("start_date"),
                    "end_date": external.get("end_date"),
                    "value": external.get("current_value"),
                },
            )
    elif mapping.entity_type == ExternalEntityType.CONTRACT_CI:
        if not external.get("active", True):
            if item:
                item.delete()
            mapping.local_id = None
            return None
        contract_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            external_type="Contract",
            external_id=external["contract_external_id"],
            local_id__isnull=False,
        ).first()
        ci_mapping = ExternalMapping.objects.filter(
            connection=mapping.connection,
            external_type=external["ci_external_type"],
            external_id=external["ci_external_id"],
            local_id__isnull=False,
        ).first()
        contract_node = (
            TopologyNode.objects.filter(contract_id=contract_mapping.local_id).first()
            if contract_mapping
            else None
        )
        ci_node = TopologyNode.objects.filter(pk=ci_mapping.local_id).first() if ci_mapping else None
        if not contract_node or not ci_node:
            raise GLPIError("Associação contrato–CI referencia itens ainda não conciliados.")
        item, _ = TopologyEdge.objects.get_or_create(
            source=ci_node,
            target=contract_node,
            relation=RelationKind.SUPPORTED_BY,
        )
    else:
        return None
    mapping.local_id = item.pk if item else None
    mapping.save(update_fields=["local_id", "updated_at"])
    return item


def _mark_synced(mapping: ExternalMapping, external: dict) -> ExternalMapping:
    local = _project_local(local_payload(mapping), _shared_external(mapping.entity_type, external))
    mapping.state = SyncState.SYNCED
    mapping.baseline_local = local
    mapping.baseline_external = _shared_external(mapping.entity_type, external)
    mapping.conflict = {}
    mapping.last_error = ""
    mapping.last_synced_at = timezone.now()
    mapping.save()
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


def _mark_relation_deleted(mapping: ExternalMapping, external: dict) -> ExternalMapping:
    tombstone = {**_shared_external(mapping.entity_type, external), "active": False}
    mapping.local_id = None
    mapping.state = SyncState.SYNCED
    mapping.baseline_local = tombstone
    mapping.baseline_external = tombstone
    mapping.conflict = {}
    mapping.last_error = ""
    mapping.last_synced_at = timezone.now()
    mapping.save()
    return mapping


def to_glpi_payload(mapping: ExternalMapping, local: dict) -> dict:
    if mapping.entity_type == ExternalEntityType.SUPPLIER:
        if local["status"] not in {SupplierStatus.ACTIVE, SupplierStatus.INACTIVE}:
            raise GLPIError(
                f"O estado local de fornecedor {local['status']} não possui equivalente no GLPI."
            )
        return {
            "name": local["legal_name"],
            "comment": local["trade_name"],
            "registration_number": local["cnpj"],
            "is_deleted": local["status"] == SupplierStatus.INACTIVE,
        }
    if mapping.entity_type == ExternalEntityType.CONTRACT:
        if local["status"] not in {ContractStatus.NORMAL, ContractStatus.CLOSED}:
            raise GLPIError(
                f"O estado local de contrato {local['status']} não possui equivalente no GLPI."
            )
        payload = {
            "name": local["object"][:255],
            "num": f"{local['number']}/{local['year']}",
            "begin_date": local.get("start_date"),
            "duration": _duration_months(local.get("start_date"), local.get("end_date")),
            "cost": local.get("current_value"),
            "is_deleted": local["status"] == ContractStatus.CLOSED,
        }
        payload["suppliers_id"] = local.get("supplier_external_id", "")
        return payload
    if mapping.entity_type == ExternalEntityType.CONTRACT_CI:
        return {
            "contracts_id": local["contract_external_id"],
            "items_id": local["ci_external_id"],
            "itemtype": local["ci_external_type"],
        }
    raise GLPIError(f"O tipo {mapping.entity_type} é somente leitura no GLPI.")


def sync_external_item(
    connection: GLPIConnection,
    client: BaseGLPIClient,
    entity_type: str,
    item_type: str,
    item: dict,
) -> ExternalMapping:
    external_id = str(item.get("id") or "")
    if not external_id:
        raise GLPIError(f"{item_type} sem identificador externo.")
    external = normalize_external(entity_type, item_type, item, external_id)
    mapping, _ = ExternalMapping.objects.get_or_create(
        connection=connection,
        external_type=item_type,
        external_id=external_id,
        defaults={"entity_type": entity_type},
    )
    if mapping.entity_type != entity_type:
        raise GLPIError(f"Mapeamento {mapping.pk} possui tipo local incompatível.")
    if mapping.state == SyncState.CONFLICT:
        return mapping
    _link_existing(mapping, external)
    shared_external = _shared_external(entity_type, external)

    if entity_type == ExternalEntityType.CI:
        apply_external(mapping, external, item)
        return _mark_synced(mapping, external)
    if entity_type == ExternalEntityType.CONTRACT_CI:
        local_relation = _mapping_local(mapping)
        local_relation_was_deleted = (
            mapping.local_id
            and local_relation is None
            and mapping.baseline_local.get("active") is True
        )
        if (
            local_relation_was_deleted
            and external.get("active", True)
            and connection.direction == SyncDirection.BIDIRECTIONAL
        ):
            client.delete(item_type, external_id)
            return _mark_relation_deleted(mapping, external)
        apply_external(mapping, external, item)
        return _mark_synced(mapping, external)
    if entity_type in {ExternalEntityType.TICKET, ExternalEntityType.CHANGE}:
        mapping.state = SyncState.SYNCED
        mapping.baseline_external = shared_external
        mapping.conflict = {}
        mapping.last_synced_at = timezone.now()
        mapping.save()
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
                "Registro local existente diverge do primeiro conteúdo recebido do GLPI.",
            )
        return _mark_synced(mapping, external)

    external_changed = shared_external != mapping.baseline_external
    local_changed = current_local != mapping.baseline_local
    if external_changed and local_changed and current_local != shared_external:
        return _mark_conflict(
            mapping,
            current_local,
            shared_external,
            "GLPI e plataforma alteraram campos compartilhados desde a última sincronização.",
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
                "O registro local divergiu, mas a conexão está configurada como somente leitura.",
            )
        client.update(item_type, external_id, to_glpi_payload(mapping, current_local))
        written_item = client.get(item_type, external_id)
        written_external = normalize_external(
            entity_type,
            item_type,
            written_item,
            external_id,
        )
        written_shared = _shared_external(entity_type, written_external)
        if written_shared != current_local:
            return _mark_conflict(
                mapping,
                current_local,
                written_shared,
                "O GLPI não persistiu todos os campos compartilhados enviados pelo GovTIC.",
            )
        return _mark_synced(mapping, written_external)
    return mapping


def _created_id(result: Any) -> str:
    if isinstance(result, dict):
        value = result.get("id")
    elif isinstance(result, list) and result and isinstance(result[0], dict):
        value = result[0].get("id")
    else:
        value = None
    if not value:
        raise GLPIError("O GLPI não retornou o identificador do registro criado.")
    return str(value)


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
    mapping = ExternalMapping.objects.create(
        connection=connection,
        entity_type=entity_type,
        external_type=item_type,
        external_id=external_id,
        local_id=item.pk,
        state=SyncState.PENDING,
    )
    written_item = client.get(item_type, external_id)
    written_external = normalize_external(entity_type, item_type, written_item, external_id)
    written_shared = _shared_external(entity_type, written_external)
    projected_local = _project_local(local_payload(mapping), written_shared)
    if written_shared != projected_local:
        return _mark_conflict(
            mapping,
            projected_local,
            written_shared,
            "O GLPI não persistiu todos os campos do novo registro enviado pelo GovTIC.",
        )
    return _mark_synced(mapping, written_external)


def push_unmapped(
    connection: GLPIConnection,
    client: BaseGLPIClient,
    *,
    deadline: float | None = None,
    max_items: int | None = None,
) -> int:
    import time

    if connection.direction != SyncDirection.BIDIRECTIONAL:
        return 0
    created = 0
    mapped_suppliers = ExternalMapping.objects.filter(
        entity_type=ExternalEntityType.SUPPLIER,
        local_id__isnull=False,
    ).values("local_id")
    for supplier in Supplier.objects.exclude(pk__in=mapped_suppliers).exclude(notes=PENDING_SUPPLIER_NOTE):
        if (deadline is not None and time.monotonic() >= deadline) or (
            max_items is not None and created >= max_items
        ):
            raise GLPIError("O envio GLPI excedeu o orçamento total da sincronização.")
        _create_mapping_for_local(connection, client, ExternalEntityType.SUPPLIER, "Supplier", supplier)
        created += 1

    mapped_contracts = ExternalMapping.objects.filter(
        entity_type=ExternalEntityType.CONTRACT,
        local_id__isnull=False,
    ).values("local_id")
    for contract in Contract.objects.exclude(pk__in=mapped_contracts):
        if (deadline is not None and time.monotonic() >= deadline) or (
            max_items is not None and created >= max_items
        ):
            raise GLPIError("O envio GLPI excedeu o orçamento total da sincronização.")
        _create_mapping_for_local(connection, client, ExternalEntityType.CONTRACT, "Contract", contract)
        created += 1

    mapped_edges = ExternalMapping.objects.filter(
        entity_type=ExternalEntityType.CONTRACT_CI,
        local_id__isnull=False,
    ).values("local_id")
    edges = TopologyEdge.objects.filter(
        relation=RelationKind.SUPPORTED_BY,
        source__kind=NodeKind.CI,
        target__kind=NodeKind.CONTRACT,
    ).exclude(pk__in=mapped_edges)
    for edge in edges:
        if (deadline is not None and time.monotonic() >= deadline) or (
            max_items is not None and created >= max_items
        ):
            raise GLPIError("O envio GLPI excedeu o orçamento total da sincronização.")
        contract_mapping = ExternalMapping.objects.filter(
            connection=connection,
            entity_type=ExternalEntityType.CONTRACT,
            local_id=edge.target.contract_id,
        ).first()
        ci_mapping = ExternalMapping.objects.filter(
            connection=connection,
            entity_type=ExternalEntityType.CI,
            local_id=edge.source_id,
        ).first()
        if not contract_mapping or not ci_mapping:
            continue
        _create_mapping_for_local(connection, client, ExternalEntityType.CONTRACT_CI, "Contract_Item", edge)
        created += 1
    return created


@transaction.atomic
def reconcile_mapping(mapping: ExternalMapping, choice: str, client: BaseGLPIClient) -> ExternalMapping:
    mapping = ExternalMapping.objects.select_for_update(of=("self",)).select_related("connection").get(
        pk=mapping.pk
    )
    if not mapping.connection.enabled:
        raise ValidationError("A conexão está desabilitada.")
    if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
        raise ValidationError("O mapeamento não possui um conflito conciliável.")
    selected = mapping.conflict.get(choice)
    if not isinstance(selected, dict):
        raise ValidationError("O conteúdo escolhido não está disponível para conciliação.")
    external = mapping.conflict.get("external")
    previous_local = mapping.conflict.get("local")
    if not isinstance(external, dict) or not isinstance(previous_local, dict):
        raise ValidationError("O conflito não possui as duas versões necessárias para conciliação.")
    current_local = _project_local(local_payload(mapping), previous_local)
    if current_local != previous_local:
        return _mark_conflict(
            mapping, current_local, external,
            "O registro local mudou após a identificação do conflito. Revise as versões e escolha novamente.",
        )
    if choice == "external":
        apply_external(mapping, selected)
        return _mark_synced(mapping, selected)
    if mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
        raise ValidationError("Escolher a versão local exige uma conexão bidirecional.")
    client.update(
        mapping.external_type,
        mapping.external_id,
        to_glpi_payload(mapping, selected),
    )
    written_item = client.get(mapping.external_type, mapping.external_id)
    written_external = normalize_external(
        mapping.entity_type,
        mapping.external_type,
        written_item,
        mapping.external_id,
    )
    written_shared = _shared_external(mapping.entity_type, written_external)
    if written_shared != selected:
        return _mark_conflict(
            mapping,
            selected,
            written_shared,
            "O GLPI não persistiu a versão local escolhida na conciliação.",
        )
    return _mark_synced(mapping, written_external)
