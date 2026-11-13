"""GLPI remains authoritative for incident, request and problem lifecycle."""

import logging
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _

from core.models import AuditEvent, BackgroundJob, CapabilityCode
from core.permissions import authorized_queryset, has_action_capability
from core.review import record_transition
from governance.service_management_models import ServiceImprovement
from governance.services.service_management import digest, ingest_observation
from integrations.models import SyncDirection
from integrations.operational_models import (
    OperationalRecord,
    OperationalReferral,
    OperationalRule,
    OperationalUpdate,
)

logger = logging.getLogger(__name__)


def source_date(value):
    if not value:
        return None
    result = parse_datetime(str(value))
    if result is None:
        raise ValidationError(_("The operational event contains an invalid date."))
    return timezone.make_aware(result) if timezone.is_naive(result) else result


@transaction.atomic
def import_record(connection, external_type, item):
    from integrations.models import GLPIConnection

    # Graph and audit-trail locks before any row, the order audited source saves take them
    # (integrations may not import work's lock_graph).
    AuditEvent.lock_trail()
    connection = GLPIConnection.objects.select_for_update().get(pk=connection.pk)
    if not connection.operational_unit_id:
        return None  # Explicit opt-in; existing inventory integrations keep their contract.
    owner = connection.operational_owner
    if (
        not owner
        or not owner.is_active
        or not has_action_capability(
            owner, CapabilityCode.SERVICES_MANAGE, "create", unit_id=str(connection.operational_unit_id)
        )
    ):
        raise ValidationError(
            _("Configure an active operational owner with permission in the projection unit.")
        )
    if external_type not in {"Ticket", "Problem", "Change"} or not item.get("id"):
        raise ValidationError(_("Invalid operational record type or identifier."))
    kind = {"Problem": "PROBLEM", "Change": "CHANGE"}.get(external_type)
    if kind is None:
        if str(item.get("type")) not in {"1", "2"}:
            raise ValidationError(_("Tickets must identify incident or request type."))
        kind = "INCIDENT" if str(item["type"]) == "1" else "REQUEST"
    values = {
        "title": str(item.get("name") or item.get("title") or item["id"])[:220],
        "kind": kind,
        "status": str(item.get("status", ""))[:80],
        "priority": int(item.get("priority") or 3),
        "opened_at": source_date(item.get("date")),
        "resolved_at": source_date(item.get("solvedate")),
        "source_updated_at": source_date(item.get("date_mod")),
        "source_responsible": str(item.get("users_id_recipient") or "")[:240],
        "source_url": connection.base_url.rstrip("/")
        + f"/front/{external_type.lower()}.form.php?"
        + urlencode({"id": item["id"]}),
        "response_minutes": (int(item["takeintoaccount_delay_stat"]) + 59) // 60
        if item.get("takeintoaccount_delay_stat") is not None
        else None,
        "resolution_minutes": (int(item["solve_delay_stat"]) + 59) // 60
        if item.get("solve_delay_stat") is not None
        else None,
    }
    identity = {"connection": connection, "external_type": external_type, "external_id": str(item["id"])}
    record = OperationalRecord.objects.select_for_update().filter(**identity).first()
    if record:
        if record.unit_id != connection.operational_unit_id:
            raise ValidationError(_("The projection unit cannot change for existing operational records."))
        if (
            record.source_updated_at
            and values["source_updated_at"]
            and values["source_updated_at"] < record.source_updated_at
        ):
            return record
        if record.source_updated_at and not values["source_updated_at"]:
            raise ValidationError(_("A dated operational record requires a source update timestamp."))
        if record.opened_at != values["opened_at"] or record.kind != values["kind"]:
            record.correlation_confirmed, record.correlation_notes = False, ""
        for key, value in values.items():
            setattr(record, key, value)
    else:
        record = OperationalRecord(**identity, **values, unit=connection.operational_unit, owner=owner)
    record.observation_digest = digest(values)
    record.save()
    evaluate_rules(record)
    import_service_measurement(record)
    return record


def candidate_stages(record):
    from governance.release_models import ReleaseStage

    if record.kind != "INCIDENT" or not record.opened_at:
        return ReleaseStage.objects.none()
    condition = Q(pk__in=[])
    if record.service_id:
        condition |= Q(items__version__service_id=record.service_id)
    if record.component_id:
        for field in ("product", "service", "application", "configuration_item"):
            linked_id = getattr(record.component, f"{field}_id", None)
            if linked_id:
                condition |= Q(**{f"items__version__{field}_id": linked_id})
    return ReleaseStage.objects.filter(
        condition,
        release__unit_id=record.unit_id,
        actual_start__lte=record.opened_at,
        actual_start__gte=record.opened_at - timedelta(days=3),
    ).distinct()


@transaction.atomic
def confirm_correlation(*, actor, record, notes):
    AuditEvent.lock_trail()
    record = OperationalRecord.objects.select_for_update().get(pk=record.pk)
    if not has_action_capability(
        actor, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(record.unit_id)
    ):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    if (
        not notes.strip()
        or not record.stage_id
        or not candidate_stages(record).filter(pk=record.stage_id).exists()
    ):
        raise ValidationError(_("Select a candidate deployment and explain the confirmed association."))
    record.correlation_confirmed, record.correlation_notes = True, notes.strip()
    record.save()
    record_transition(
        record, actor, "CONFIRM_ASSOCIATION", metadata={"stage": str(record.stage_id), "notes": notes}
    )
    return record


def evaluate_rules(record):
    if not record.service_id or not record.opened_at:
        return
    for rule in OperationalRule.objects.filter(
        enabled=True,
        unit=record.unit,
        service=record.service,
        kind=record.kind,
        minimum_priority__lte=record.priority,
    ).select_related("owner"):
        if not rule.owner.is_active or not has_action_capability(
            rule.owner, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(rule.unit_id)
        ):
            # A stale automation grant must neither create work nor roll back a valid source fact.
            logger.warning("Skipping operational rule %s: its owner is no longer authorized.", rule.pk)
            continue
        if min(rule.occurrences, rule.period_days, rule.due_days) < 1:
            raise ValidationError(_("Operational rules require positive periods and occurrence counts."))
        count = OperationalRecord.objects.filter(
            unit=record.unit,
            service=record.service,
            kind=rule.kind,
            priority__gte=rule.minimum_priority,
            opened_at__gte=record.opened_at - timedelta(days=rule.period_days),
            opened_at__lte=record.opened_at,
        ).count()
        if count < rule.occurrences:
            continue
        improvement, _created = ServiceImprovement.objects.get_or_create(
            source_key=f"operation:{record.pk}:rule:{rule.pk}",
            defaults={
                "unit": record.unit,
                "owner": rule.owner,
                "title": rule.title,
                "service": record.service,
                "expected_result": rule.expected_result,
                "due_date": timezone.localdate() + timedelta(days=rule.due_days),
            },
        )
        OperationalReferral.objects.get_or_create(
            record=record,
            rule=rule,
            defaults={
                "unit": record.unit,
                "owner": rule.owner,
                "title": rule.title,
                "improvement": improvement,
            },
        )


def import_service_measurement(record):
    if (
        not record.service_id
        or not record.resolved_at
        or not record.opened_at
        or record.resolved_at <= record.opened_at
    ):
        return
    if not record.agreement_id:
        return
    agreement = record.agreement
    ingest_observation(
        actor=record.owner,
        values={
            "title": record.title,
            "unit": record.unit,
            "owner": record.owner,
            "agreement": agreement,
            "source": f"GLPI:{record.connection_id}",
            "external_id": f"{record.external_type}:{record.external_id}:{record.observation_digest}",
            "period_start": record.opened_at,
            "period_end": record.resolved_at,
            "method": "GLPI calendar-aware response and resolution statistics, seconds rounded up to minutes. Service availability is not inferred from a ticket.",
            "evidence": record.source_url,
            "quality": "INCOMPLETE",
            "availability": None,
            "response_minutes": record.response_minutes,
            "resolution_minutes": record.resolution_minutes,
        },
    )


@transaction.atomic
def refer_to_change(*, actor, record, change):
    from governance.models import ChangeAssessment

    AuditEvent.lock_trail()
    record = OperationalRecord.objects.select_for_update().get(pk=record.pk)
    if not has_action_capability(
        actor, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(record.unit_id)
    ):
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    if (
        record.kind not in {"PROBLEM", "REQUEST"}
        or change.unit_id != record.unit_id
        or not authorized_queryset(ChangeAssessment.objects.all(), actor).filter(pk=change.pk).exists()
    ):
        raise ValidationError(_("Refer a problem or request to a visible change in the same unit."))
    if record.change_id and record.change_id != change.pk:
        raise ValidationError(_("This source already has a linked change."))
    record.change = change
    record.save()
    record_transition(record, actor, "REFER_CHANGE", metadata={"change": str(change.pk)})
    queue_change_update(change)
    return record


def queue_change_update(change):
    for record in OperationalRecord.objects.filter(change=change):
        content = f"iGovManager {change.external_reference}: {change.status}\n{settings.RELEASE_CALLBACK_BASE_URL.rstrip('/')}{reverse('management:change-detail', args=[change.pk])}"
        key = digest(
            {
                "record": str(record.pk),
                "change": str(change.pk),
                "status": change.status,
                "decision": str(change.decision_at),
                "notes": change.implementation_notes,
            }
        )
        item, created = OperationalUpdate.objects.get_or_create(
            event_key=key,
            defaults={
                "title": change.title,
                "unit": record.unit,
                "owner": record.owner,
                "record": record,
                "content": content,
            },
        )
        if created:
            BackgroundJob.enqueue(
                "glpi.governance_update",
                {"update_id": str(item.pk)},
                unique_key=f"glpi-governance-update:{key}",
            )


def send_governance_update(update_id):
    from integrations.glpi import GLPIError, LegacyGLPIClient, close_client, validate_external_id

    with transaction.atomic():
        item = (
            OperationalUpdate.objects.select_for_update(of=("self", "record", "record__connection"))
            .select_related("record__connection", "owner")
            .get(pk=update_id)
        )
        if item.state == "SENT":
            return {"state": "SENT"}
        if (
            not item.record.connection.enabled
            or item.record.connection.direction != SyncDirection.BIDIRECTIONAL
            or not has_action_capability(
                item.owner, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(item.unit_id)
            )
        ):
            raise GLPIError("Operational writeback is disabled or its owner no longer has permission.")
        if item.record.external_type not in {"Ticket", "Problem", "Change"}:
            raise GLPIError("Invalid operational reference.")
        try:
            external_id = validate_external_id(item.record.external_id)
        except ValidationError as exc:
            raise GLPIError("Invalid operational reference.") from exc
        can_send = item.state == "QUEUED"
    client = LegacyGLPIClient(item.record.connection)
    marker = f"[GovTIC:{item.event_key}]"
    try:
        path = f"{item.record.external_type}/{external_id}/ITILFollowup"

        for page in range(settings.GLPI_SYNC_MAX_PAGES):
            entries = client.list(path, start=page * 200, limit=200)
            found = next((entry for entry in entries if marker in str(entry.get("content", ""))), None)
            if found:
                item.remote_id, item.state, item.error = str(found["id"]), "SENT", ""
                item.save()
                return {"state": "SENT"}
            if len(entries) < 200:
                break
        else:
            raise GLPIError("Follow-up reconciliation exceeded its page limit.")
        # Only a write attempt makes the outcome ambiguous; claim it atomically right before sending.
        if not can_send or not OperationalUpdate.objects.filter(pk=item.pk, state="QUEUED").update(
            state="VERIFYING", updated_at=timezone.now()
        ):
            raise GLPIError("The remote result remains unconfirmed; inspect GLPI before another submission.")
        item.state = "VERIFYING"
        result = client.create(
            "ITILFollowup",
            {
                "itemtype": item.record.external_type,
                "items_id": int(item.record.external_id),
                "content": item.content + "\n" + marker,
                "is_private": 1,
            },
        )
        if not isinstance(result, dict) or not result.get("id"):
            raise GLPIError("GLPI did not confirm the follow-up identifier.")
        item.remote_id, item.state, item.error = str(result["id"]), "SENT", ""
        item.save()
        return {"state": "SENT"}
    except Exception as exc:
        item.error = str(exc)[:8000]
        item.save(update_fields=["error", "updated_at"])
        raise
    finally:
        close_client(client)
