from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from core.audit import audit_request_id, audit_source
from core.models import AuditEvent, BackgroundJob
from integrations.glpi import client_for, close_client
from integrations.models import SyncDirection, SyncState


def test_connection(connection, *, actor) -> None:
    client = None
    try:
        client = client_for(connection)
        client.test_connection()
    except Exception as exc:
        connection.last_error = str(exc)[:8000]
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


def request_connection_sync(connection, *, request_id):
    if not connection.enabled:
        raise ValidationError(gettext("The connection is disabled."), code="disabled")
    job, _ = BackgroundJob.enqueue(
        "glpi.sync_connection",
        {"connection_id": str(connection.pk)},
        unique_key=f"glpi-manual:{connection.pk}:{request_id}",
        priority=20,
    )
    return job


def request_mapping_reconciliation(mapping, *, choice):
    if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
        raise ValidationError(
            gettext("Report local or external for a conflict mapping."), code="invalid_choice"
        )
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."), code="disabled")
    if choice == "local" and mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
        raise ValidationError(gettext("Read-only connections cannot send data to GLPI."), code="read_only")
    job, _ = BackgroundJob.enqueue(
        "glpi.reconcile_mapping",
        {"mapping_id": str(mapping.pk), "choice": choice},
        unique_key=f"glpi-reconcile:{mapping.pk}:{mapping.updated_at.isoformat()}:{choice}",
        priority=15,
    )
    return job
