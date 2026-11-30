"""Durable GLPI decisions, short business transactions and per-mapping dispatch.

An advisory lock on a direct PostgreSQL session serializes emitters of one mapping.
The lock ends with the session, including if its worker dies during an uncertain send.
Recovery then reads back using the durable decision without repeating PUT.
"""

import logging
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from threading import Lock
from uuid import uuid4
from weakref import WeakValueDictionary

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, InterfaceError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext

from core.audit import audit_actor_id, digest
from core.models import BackgroundJob, CapabilityCode, JobStatus, lock_task_graph
from core.permissions import has_action_capability, read_capability_snapshot
from core.telemetry import job_attempt
from governance.services.execution_authority import require_source_execution
from integrations.glpi import GLPIError
from integrations.models import ExternalMapping, GLPIConnection, SyncDirection, SyncState

logger = logging.getLogger(__name__)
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


def _lease_target(name: str):
    job_timeout = max(60, int(getattr(settings, "JOB_LOCK_TIMEOUT_SECONDS", 900)))
    if name == "resolution":
        return (
            ExternalMapping,
            "reconciliation_lock_token",
            "reconciliation_locked_until",
            job_timeout,
        )
    if name == "sync":
        lease_seconds = max(60, int(getattr(settings, "GLPI_SYNC_MAX_SECONDS", 300)) + 120)
        return (GLPIConnection, "sync_lock_token", "sync_locked_until", lease_seconds)
    return None


@contextmanager
def advisory_guard(name: str, pk, message: str, *, outside_transaction: bool = False):
    """Run one ``name:pk`` at a time via a transactional DB lease (PgBouncer-safe) plus an
    in-process lock refusing same-process re-entry. Yields the acquired lease token (if any)."""
    connection = transaction.get_connection()
    if outside_transaction and (connection.in_atomic_block or not connection.get_autocommit()):
        raise RuntimeError(f"GLPI {name} must run outside an enclosing transaction")
    with _portable_guard:
        guard = _portable_locks.setdefault((connection.settings_dict["NAME"], name, str(pk)), Lock())
    if not guard.acquire(blocking=False):
        raise GLPIError(message)
    lease_target = _lease_target(name)
    token = str(uuid4())
    acquired_db_lease = False
    try:
        if lease_target is not None:
            model, token_field, until_field, lease_seconds = lease_target
            now = timezone.now()
            until = now + timedelta(seconds=lease_seconds)
            queryset = model.objects.filter(
                Q(**{f"{until_field}__isnull": True}) | Q(**{f"{until_field}__lt": now}),
                pk=pk,
            )
            # Operational lease only: bypass AuditQuerySetMixin so locking never acquires AUDIT_LOCK.
            updated = QuerySet.update(queryset, **{token_field: token, until_field: until})
            if updated == 0:
                if model.objects.filter(pk=pk).exists():
                    raise GLPIError(message)
            else:
                acquired_db_lease = True
        try:
            yield token if acquired_db_lease else ""
        finally:
            if acquired_db_lease and lease_target is not None and not connection.needs_rollback:
                model, token_field, until_field, _ = lease_target

                def _release() -> None:
                    QuerySet.update(
                        model.objects.filter(pk=pk, **{token_field: token}),
                        **{token_field: "", until_field: None},
                    )

                try:
                    _release()
                except (DatabaseError, InterfaceError):
                    try:
                        connection.close_if_unusable_or_obsolete()
                        _release()
                    except Exception:
                        logger.warning(
                            "Could not release GLPI %s lease for %s after database error.",
                            name,
                            pk,
                            exc_info=True,
                        )
                except Exception:
                    logger.warning(
                        "Unexpected error releasing GLPI %s lease for %s.",
                        name,
                        pk,
                        exc_info=True,
                    )
    finally:
        guard.release()


@contextmanager
def dispatch_guard(pk):
    message = gettext("This mapping is already being reconciled.")
    lost_session = gettext("The dispatch session was lost. Retry the conciliation readback.")
    connection = transaction.get_connection()
    if connection.vendor != "postgresql":
        with advisory_guard("resolution", pk, message, outside_transaction=True) as token:

            def verify(current):
                if current.reconciliation_lock_token != token:
                    raise GLPIError(lost_session)

            yield verify
        return

    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("GLPI resolution must run outside an enclosing transaction")
    with advisory_guard("dispatch", pk, message), _postgres_dispatch_session(connection) as session:
        key = int.from_bytes(sha256(f"govtic:glpi:resolution:{pk}".encode()).digest()[:8], "big", signed=True)
        with session.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            if not cursor.fetchone()[0]:
                raise GLPIError(message)

        def verify(_current):
            try:
                with session.cursor() as cursor:
                    cursor.execute("SELECT 1")
            except connection.Database.Error as exc:
                raise GLPIError(lost_session) from exc

        try:
            yield verify
        finally:
            if not session.closed:
                try:
                    with session.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_unlock(%s)", (key,))
                except connection.Database.Error:
                    # Close the session if its lock cannot be released explicitly.
                    session.close()


@contextmanager
def _postgres_dispatch_session(connection):
    if not settings.PGBOUNCER_ENABLED:
        connection.ensure_connection()
        yield connection.connection
        return

    if not settings.POSTGRES_DIRECT_HOST:
        raise GLPIError(gettext("PostgreSQL direct host is required for GLPI reconciliation with PgBouncer."))
    params = connection.get_connection_params()
    params.update(host=settings.POSTGRES_DIRECT_HOST, port=settings.POSTGRES_DIRECT_PORT, autocommit=True)
    with connection.Database.connect(**params) as session:
        yield session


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

    with dispatch_guard(mapping.pk) as verify_dispatch:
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
        if send:
            verify_dispatch(current)
            client.update(current.external_type, current.external_id, payload)
        written_item = client.get(current.external_type, current.external_id)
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
            verify_dispatch(current)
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
