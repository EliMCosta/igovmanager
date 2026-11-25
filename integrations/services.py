from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.admission import AdmissionLimited
from core.audit import audit_request_id, audit_source
from core.models import AuditEvent, BackgroundJob
from integrations.glpi import client_for, close_client
from integrations.models import GLPIConnection, SyncDirection, SyncState
from integrations.security import sanitize_connection_error


def test_connection(connection, *, actor) -> None:
    client = None
    try:
        client = client_for(connection)
        client.test_connection()
    except Exception as exc:
        connection.last_error = sanitize_connection_error(connection, exc)
        connection.save(update_fields=["last_error", "updated_at"])
        raise ValidationError(gettext("Could not authenticate or consult GLPI.")) from exc
    finally:
        if client is not None:
            close_client(client)
    connection.last_error = ""
    connection.save(update_fields=["last_error", "updated_at"])
    AuditEvent.append(
        action="GLPI_CONNECTION_TESTED",
        object_type=connection._meta.label_lower,
        object_id=str(connection.pk),
        actor=actor,
        source=audit_source.get(),
        request_id=audit_request_id.get(),
        after={"success": True, "version": connection.version},
    )


@transaction.atomic
def request_connection_sync(connection, *, request_id=None):
    connection = GLPIConnection.objects.select_for_update().get(pk=connection.pk)
    if not connection.enabled:
        raise ValidationError(gettext("The connection is disabled."), code="disabled")
    active = check_sync_admission(connection)
    if active:
        return active
    job, _ = BackgroundJob.enqueue("glpi.sync_connection", {"connection_id": str(connection.pk)}, priority=20)
    return job


def check_sync_admission(connection):
    """Reuse an active job or enforce cooldown while the caller holds the connection lock."""
    jobs = BackgroundJob.objects.filter(
        job_type="glpi.sync_connection", payload__connection_id=str(connection.pk)
    )
    active = jobs.filter(status__in=["PENDING", "RUNNING", "RETRY"]).order_by("created_at").first()
    if active:
        return active
    latest = jobs.order_by("-created_at").first()
    if latest:
        wait = (latest.created_at + timedelta(minutes=5) - timezone.now()).total_seconds()
        if wait > 0:
            raise AdmissionLimited(wait=wait)
    return None


@transaction.atomic
def request_mapping_reconciliation(mapping, *, choice):
    from integrations.reconciliation import locked_mapping, reserve_resolution

    mapping = locked_mapping(mapping.pk)
    if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
        raise ValidationError(
            gettext("Report local or external for a conflict mapping."), code="invalid_choice"
        )
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."), code="disabled")
    if choice == "local" and mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
        raise ValidationError(gettext("Read-only connections cannot send data to GLPI."), code="read_only")
    intent = reserve_resolution(mapping, choice)
    job, _ = BackgroundJob.enqueue(
        "glpi.reconcile_mapping",
        {"mapping_id": str(mapping.pk), "choice": choice, "resolution_id": intent["id"]},
        unique_key=f"glpi-reconcile:{mapping.pk}:{intent['id']}",
        priority=15,
    )
    return job
