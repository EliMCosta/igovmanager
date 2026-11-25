"""GLPI remains authoritative for incident, request and problem lifecycle."""

import logging
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlencode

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
from governance.service_management_models import ServiceImprovement, ServiceObservation
from governance.services.service_management import digest, ingest_observation
from integrations.glpi import resolve_by_external_id, validate_external_id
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


def _parse_priority(value) -> int:
    if value in (None, ""):
        return 3
    if isinstance(value, bool):
        raise ValidationError(_("The operational event contains an invalid priority."))
    try:
        # JSON may send whole numbers as floats (3.0); fractional values stay invalid.
        parsed = (
            int(value)
            if isinstance(value, int | str) or (isinstance(value, float) and value.is_integer())
            else None
        )
    except ValueError:
        parsed = None
    if parsed is None or parsed < 0 or parsed > 32_767:
        raise ValidationError(_("The operational event contains an invalid priority."))
    return parsed


def _parse_delay_minutes(value) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValidationError(_("The operational event contains an invalid delay statistic."))
    try:
        # JSON may send whole numbers as floats (3.0); fractional values stay invalid.
        seconds = (
            int(value)
            if isinstance(value, int | str) or (isinstance(value, float) and value.is_integer())
            else None
        )
    except ValueError:
        seconds = None
    if seconds is None or seconds < 0:
        raise ValidationError(_("The operational event contains an invalid delay statistic."))
    minutes = (seconds + 59) // 60
    if minutes > 2_147_483_647:
        raise ValidationError(_("The operational event contains an invalid delay statistic."))
    return minutes


def _record_url_with_id(url, external_id):
    return f"{url.partition('?')[0]}?{urlencode({'id': external_id})}"


def _observation_digest(record, external_id, values):
    """Keep the source event identity when the only change is the spelling of its ticket number."""
    previous = {field: getattr(record, field) for field in values}
    old_url = previous["source_url"]
    old_id = parse_qs(old_url.partition("?")[2]).get("id", [""])[0]
    if old_id != external_id and old_id.strip() == external_id:
        previous["source_url"] = _record_url_with_id(old_url, external_id)
        if previous["title"] == old_id and values["title"] == external_id:
            previous["title"] = external_id
    if previous == values and record.observation_digest:
        return record.observation_digest
    return digest(values)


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
    raw_id = item.get("id")
    if type(raw_id) is int:
        raw_id = str(raw_id)
    if (
        external_type not in {"Ticket", "Problem", "Change"}
        or raw_id is None
        or raw_id == ""
        or not isinstance(raw_id, str)
    ):
        raise ValidationError(_("Invalid operational record type or identifier."))
    external_id = validate_external_id(raw_id)
    kind = {"Problem": "PROBLEM", "Change": "CHANGE"}.get(external_type)
    if kind is None:
        if str(item.get("type")) not in {"1", "2"}:
            raise ValidationError(_("Tickets must identify incident or request type."))
        kind = "INCIDENT" if str(item["type"]) == "1" else "REQUEST"
    raw_status = item.get("status")
    values = {
        "title": str(item.get("name") or item.get("title") or external_id)[:220],
        "kind": kind,
        "status": ("" if raw_status is None else str(raw_status))[:80],
        "priority": _parse_priority(item.get("priority")),
        "opened_at": source_date(item.get("date")),
        "resolved_at": source_date(item.get("solvedate")),
        "source_updated_at": source_date(item.get("date_mod")),
        "source_responsible": str(item.get("users_id_recipient") or "")[:240],
        "source_url": _record_url_with_id(
            connection.base_url.rstrip("/") + f"/front/{external_type.lower()}.form.php", external_id
        ),
        "response_minutes": _parse_delay_minutes(item.get("takeintoaccount_delay_stat")),
        "resolution_minutes": _parse_delay_minutes(item.get("solve_delay_stat")),
    }
    identity = {"connection": connection, "external_type": external_type, "external_id": external_id}
    record = resolve_by_external_id(
        OperationalRecord.objects.select_for_update().filter(
            connection=connection, external_type=external_type
        ),
        external_id,
        error_message=_(
            "Multiple operational records match the normalized external identifier {value0}."
        ).format(value0=f"{external_id}"),
    )
    if record:
        legacy_external_id = record.external_id != external_id
        if legacy_external_id:
            record.external_id = external_id
        if record.unit_id != connection.operational_unit_id:
            raise ValidationError(_("The projection unit cannot change for existing operational records."))
        if (
            record.source_updated_at
            and values["source_updated_at"]
            and values["source_updated_at"] < record.source_updated_at
        ):
            if legacy_external_id:
                OperationalRecord.objects.filter(pk=record.pk).update(external_id=external_id)
            return record
        if record.source_updated_at and not values["source_updated_at"]:
            raise ValidationError(_("A dated operational record requires a source update timestamp."))
        record.observation_digest = _observation_digest(record, external_id, values)
        if record.opened_at != values["opened_at"] or record.kind != values["kind"]:
            record.correlation_confirmed, record.correlation_notes = False, ""
        for key, value in values.items():
            setattr(record, key, value)
    else:
        record = OperationalRecord(
            **identity,
            **values,
            observation_digest=digest(values),
            unit=connection.operational_unit,
            owner=owner,
        )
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
    source = f"GLPI:{record.connection_id}"
    prefix = f"{record.external_type}:"
    event_id = f"{prefix}{record.external_id}:{record.observation_digest}"
    title, evidence = record.title, record.source_url
    # Reuse a legacy key with the same source event digest and normalized ticket number.
    earlier_events = (
        ServiceObservation.objects.filter(
            unit_id=record.unit_id,
            source=source,
            external_id__startswith=prefix,
            external_id__endswith=f":{record.observation_digest}",
            period_start=record.opened_at,
            period_end=record.resolved_at,
        )
        .exclude(external_id=event_id)
        .order_by("pk")
        .values_list("external_id", "title")
    )
    for earlier_id, earlier_title in earlier_events:
        old_id = earlier_id.removeprefix(prefix).rsplit(":", 1)[0]
        if old_id.strip() == record.external_id:
            event_id = earlier_id
            evidence = _record_url_with_id(evidence, old_id)
            if title == record.external_id and earlier_title == old_id:
                title = earlier_title
            break
    ingest_observation(
        actor=record.owner,
        values={
            "title": title,
            "unit": record.unit,
            "owner": record.owner,
            "agreement": record.agreement,
            "source": source,
            "external_id": event_id,
            "period_start": record.opened_at,
            "period_end": record.resolved_at,
            "method": "GLPI calendar-aware response and resolution statistics, seconds rounded up to minutes. Service availability is not inferred from a ticket.",
            "evidence": evidence,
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


def _followup_id(result) -> str:
    from integrations.glpi import GLPIError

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
        raise GLPIError(_("GLPI did not confirm the follow-up identifier.")) from exc


def send_governance_update(update_id):
    from integrations.glpi import GLPIError, LegacyGLPIClient, close_client
    from integrations.security import sanitize_connection_error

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
            or not item.owner.is_active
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
    deadline = time.monotonic() + settings.GLPI_SYNC_MAX_SECONDS
    try:
        path = f"{item.record.external_type}/{external_id}/ITILFollowup"

        for page in range(settings.GLPI_SYNC_MAX_PAGES):
            entries = client.list(path, start=page * 200, limit=200, deadline=deadline)
            found = next((entry for entry in entries if marker in str(entry.get("content", ""))), None)
            if found:
                remote_id = _followup_id(found)
                item.remote_id, item.state, item.error = remote_id, "SENT", ""
                item.save(update_fields=["remote_id", "state", "error", "updated_at"])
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
                "items_id": int(external_id),
                "content": item.content + "\n" + marker,
                "is_private": 1,
            },
        )
        remote_id = _followup_id(result)
        item.remote_id, item.state, item.error = remote_id, "SENT", ""
        item.save(update_fields=["remote_id", "state", "error", "updated_at"])
        return {"state": "SENT"}
    except Exception as exc:
        OperationalUpdate.objects.filter(pk=item.pk).exclude(state="SENT").update(
            error=sanitize_connection_error(item.record.connection, exc),
            updated_at=timezone.now(),
        )
        raise
    finally:
        close_client(client)
