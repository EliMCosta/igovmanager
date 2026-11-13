"""Durable GLPI decisions, short business transactions and per-mapping dispatch.

The session lock serializes emitters of ONE mapping, never the task graph or
its audit chain. It has no time-based takeover: a live sender keeps ownership.
After any uncertain send, recovery reads back; it never blindly repeats PUT.
"""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from core.audit import audit_actor_id, digest
from core.models import BackgroundJob, CapabilityCode, JobStatus, lock_task_graph
from core.permissions import has_action_capability, read_capability_snapshot
from core.telemetry import job_attempt
from governance.services.execution_authority import require_source_execution
from integrations.glpi import GLPIError
from integrations.models import ExternalMapping, SyncDirection, SyncState

_ACTIVE = {"prepared", "sending"}
_portable_locks = WeakValueDictionary()
_portable_guard = Lock()


def connection_version(connection):
    # HMAC, not a persisted copy of credentials. Token renewal doesn't change
    # the endpoint/authority/configuration of the decision.
    return digest(
        {
            name: getattr(connection, name)
            for name in (
                "id",
                "enabled",
                "base_url",
                "version",
                "api_version",
                "supplier_tax_country",
                "direction",
                "verify_tls",
                "app_token",
                "user_token",
                "client_id",
                "client_secret",
                "oauth_username",
                "oauth_password",
            )
        }
    )


def mapping_version(mapping):
    return digest(
        {
            name: getattr(mapping, name)
            for name in (
                "connection_id",
                "local_id",
                "entity_type",
                "external_type",
                "external_id",
                "state",
                "baseline_local",
                "baseline_external",
                "conflict",
            )
        }
    )


def locked_mapping(pk):
    """Caller is atomic; graph must precede both mapping and source task rows."""
    lock_task_graph()
    mapping = ExternalMapping.objects.select_for_update(of=("self",)).select_related("connection").get(pk=pk)
    require_source_execution(mapping)
    return mapping


def validate_choice(mapping, choice):
    if not mapping.connection.enabled:
        raise ValidationError(gettext("The connection is disabled."))
    if mapping.state != SyncState.CONFLICT or choice not in {"local", "external"}:
        raise ValidationError(gettext("The mapping does not have a conciliable conflict."))
    if not all(isinstance(mapping.conflict.get(key), dict) for key in ("local", "external")):
        raise ValidationError(
            gettext("The conflict does not have the two versions necessary for conciliation.")
        )
    if choice == "local" and mapping.connection.direction != SyncDirection.BIDIRECTIONAL:
        raise ValidationError(gettext("Choosing the local version requires a bidirectional connection."))


def _can_execute(actor_id):
    actor = get_user_model().objects.filter(pk=actor_id, is_active=True).first()
    if actor is None:
        return False
    with read_capability_snapshot(actor, enabled=False):
        return has_action_capability(actor, CapabilityCode.SYNCED_DATA_MANAGE, "execute", unit_id="")


def authorize(intent):
    actor_id = intent["actor_id"]
    if actor_id != audit_actor_id.get() or (actor_id is not None and not _can_execute(actor_id)):
        raise PermissionDenied(gettext("No permission."))


def reserve_resolution(mapping, choice):
    """Persist a decision under the mapping lock, before queueing or sending."""
    intent = mapping.reconciliation
    previous = {}
    if intent.get("phase") in _ACTIVE:
        actor_id = audit_actor_id.get()
        takeover = (
            actor_id is not None
            and intent["actor_id"] is not None
            and actor_id != intent["actor_id"]
            and not _can_execute(intent["actor_id"])
            and _can_execute(actor_id)
        )
        if intent["choice"] != choice and (not takeover or intent["phase"] == "sending"):
            raise ValidationError(gettext("A conciliation decision is already pending for this mapping."))
        if not takeover:
            # A valid first actor keeps the decision, even when another operator
            # requests the same choice. Revocation must not strand it forever.
            return intent
        previous = {"previous_id": intent["id"], "previous_actor_id": intent["actor_id"]}
        if intent["phase"] == "sending":
            # New explicit consent permits readback, never a second uncertain PUT.
            intent = {
                **deepcopy(intent),
                **previous,
                "id": str(uuid4()),
                "actor_id": actor_id,
                "created_at": timezone.now().isoformat(),
            }
            mapping.reconciliation = intent
            mapping.save(update_fields=["reconciliation", "updated_at"])
            return intent
    # Existing decisions must reach authorization and version checks even if
    # configuration changes now forbid a new send (e.g. switching to read-only).
    validate_choice(mapping, choice)
    intent = {
        "id": str(uuid4()),
        "phase": "prepared",
        "choice": choice,
        "actor_id": audit_actor_id.get(),
        "created_at": timezone.now().isoformat(),
        "mapping_version": mapping_version(mapping),
        "connection_version": connection_version(mapping.connection),
        "selected": deepcopy(mapping.conflict[choice]),
        "external": deepcopy(mapping.conflict["external"]),
        **previous,
    }
    mapping.reconciliation = intent
    mapping.save(update_fields=["reconciliation", "updated_at"])
    return intent


def _check_attempt():
    attempt = job_attempt.get()
    if attempt is None:
        return
    pk, number, locked_at, worker = attempt
    # Queue recovery can hold this row before deriving operational tasks (graph).
    # Never wait for that row while holding the graph: yield to recovery instead.
    connection = transaction.get_connection()
    jobs = BackgroundJob.objects.select_for_update(nowait=connection.features.has_select_for_update_nowait)
    job = jobs.get(pk=pk)
    if (job.status, job.attempts, job.locked_at, job.locked_by) != (
        JobStatus.RUNNING,
        number,
        locked_at,
        worker,
    ):
        raise GLPIError(
            gettext("The conciliation attempt expired; its result must be read back by the current worker.")
        )


@contextmanager
def advisory_guard(name: str, pk, message: str, *, outside_transaction: bool = False):
    """Run one ``name:pk`` at a time: a PostgreSQL session advisory lock across processes, plus an
    in-process lock (also refusing re-entry from the same session, which the advisory lock allows)."""
    connection = transaction.get_connection()
    if outside_transaction and (connection.in_atomic_block or not connection.get_autocommit()):
        raise RuntimeError(f"GLPI {name} must run outside an enclosing transaction")
    with _portable_guard:
        guard = _portable_locks.setdefault((connection.settings_dict["NAME"], name, str(pk)), Lock())
    if not guard.acquire(blocking=False):
        raise GLPIError(message)
    try:
        if connection.vendor != "postgresql":
            yield
            return
        key = int.from_bytes(sha256(f"govtic:glpi:{name}:{pk}".encode()).digest()[:8], signed=True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
            if not cursor.fetchone()[0]:
                raise GLPIError(message)
        session = connection.connection
        try:
            yield
        finally:
            # A broken transaction cannot run the unlock; the lock then ends with the session.
            if connection.connection is session and not session.closed and not connection.needs_rollback:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
    finally:
        guard.release()


def dispatch_guard(pk):
    return advisory_guard(
        "resolution", pk, gettext("This mapping is already being reconciled."), outside_transaction=True
    )


def _review(mapping, intent, reason, *, external=None):
    from integrations.sync import _mark_conflict, _project_local, local_payload

    intent["phase"] = "review"
    intent["reason"] = reason
    mapping.reconciliation = intent
    mapping.save(update_fields=["reconciliation", "updated_at"])
    if external is None:
        if mapping.state == SyncState.CONFLICT:
            # Keep the current versions and any independent error, but make the
            # rejected decision's reason visible in the conflict UI as well.
            mapping.conflict = {**mapping.conflict, "reason": reason}
            mapping.save(update_fields=["conflict", "updated_at"])
        return mapping
    return _mark_conflict(mapping, _project_local(local_payload(mapping), external), external, reason)


def reconcile_local(mapping, client, *, resolution_id=None):
    from integrations.sync import (
        _mark_synced,
        _project_local,
        _shared_external,
        local_payload,
        normalize_external,
        to_glpi_payload,
    )

    with dispatch_guard(mapping.pk):
        with transaction.atomic():
            current = locked_mapping(mapping.pk)
            _check_attempt()
            if resolution_id and current.reconciliation.get("id") != resolution_id:
                raise ValidationError(gettext("The conciliation decision is no longer current."))
            if resolution_id and current.reconciliation.get("phase") in {"completed", "review"}:
                return current  # retry after a committed result, before job.succeed
            intent = reserve_resolution(current, "local")
            authorize(intent)
            send = intent["phase"] == "prepared"
            if (
                connection_version(current.connection) != intent["connection_version"]
                or connection_version(mapping.connection) != intent["connection_version"]
            ):
                return _review(
                    current,
                    intent,
                    gettext("The source or connection changed. Review the versions and choose again."),
                )
            selected = intent["selected"]
            if send and mapping_version(current) != intent["mapping_version"]:
                return _review(
                    current,
                    intent,
                    gettext("The source or connection changed. Review the versions and choose again."),
                )
            if send and _project_local(local_payload(current), selected) != selected:
                return _review(
                    current,
                    intent,
                    gettext(
                        "The local record changed after the conflict was identified. Review the versions and choose again."
                    ),
                    external=intent["external"],
                )
            intent["phase"] = "sending"
            current.reconciliation = intent
            current.save(update_fields=["reconciliation", "updated_at"])
            payload = to_glpi_payload(current, selected)
        # Both network operations are outside all database transactions. If PUT,
        # readback or the final commit fails, the durable phase stays 'sending'.
        session = transaction.get_connection().connection
        if send:
            client.update(current.external_type, current.external_id, payload)
        written_item = client.get(current.external_type, current.external_id)
        if transaction.get_connection().connection is not session:
            raise GLPIError(gettext("The dispatch session was lost. Retry the conciliation readback."))
        written = normalize_external(
            current.entity_type,
            current.external_type,
            written_item,
            current.external_id,
            tax_country=current.connection.supplier_tax_country,
        )
        shared = _shared_external(current.entity_type, written)
        with transaction.atomic():
            current = locked_mapping(mapping.pk)
            _check_attempt()
            authorize(intent)
            if current.reconciliation.get("id") != intent["id"]:
                raise ValidationError(gettext("The conciliation decision is no longer current."))
            if current.state != SyncState.CONFLICT:
                return _review(
                    current, intent, gettext("The mapping changed during conciliation. Review its state.")
                )
            if connection_version(current.connection) != intent["connection_version"]:
                return _review(
                    current,
                    intent,
                    gettext("The connection changed during conciliation. Review the decision."),
                )
            if (
                mapping_version(current) != intent["mapping_version"]
                or _project_local(local_payload(current), selected) != selected
            ):
                return _review(
                    current,
                    intent,
                    gettext(
                        "The local record changed during conciliation. Review the versions and choose again."
                    ),
                    external=shared,
                )
            if shared != selected:
                return _review(
                    current,
                    intent,
                    gettext(
                        "GLPI readback differs from the chosen version. Review the conflict before sending again."
                    ),
                    external=shared,
                )
            intent["phase"] = "completed"
            current.reconciliation = intent
            return _mark_synced(current, written)
