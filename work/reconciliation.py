from __future__ import annotations

import logging
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import organization_locale
from core.models import AuditEvent, BackgroundJob, JobStatus
from core.permissions import unit_tree_scope
from core.telemetry import timed_operation
from core.transaction_batches import TransactionBatch
from governance.models import ImportBatch, ImportStatus
from governance.services.responsibilities import collect_open_responsibilities
from integrations.models import ExternalMapping, SyncState

from .adapters import SourceTaskSpec
from .models import TERMINAL_TASK_STATUSES, Task, TaskFollower, TaskKind, TaskOrigin, WorkPriority
from .services import (
    ReconciliationResult,
    close_source_task,
    settle_task_requests,
    source_task_unchanged,
    upsert_source_task,
)
from .task_filters import MAX_DB_INT, bounded_pk

_DEFAULT_UPSERT_SOURCE_TASK = upsert_source_task
logger = logging.getLogger(__name__)

FUNCTIONAL_CAPABILITIES = {
    ("contratos", "execute"): "contracts.inspection.execute",
    ("documentos-direcionadores", "execute"): "governance.guiding_documents.execute",
    # Demand triage: the planning managers of the unit (planning update, as triage() checks).
    ("planejamento", "execute"): "governance.planning.update",
    # No designated reviewer: pool task for anyone with review capability.
    ("conformidade", "review"): "compliance.programs.review",
}


def _kind_for_group(group: str, legacy_kind: str = "") -> str:
    if legacy_kind == "followup":
        return TaskKind.FOLLOW_UP
    return {
        "review": TaskKind.REVIEW,
        "follow": TaskKind.FOLLOW_UP,
    }.get(group, TaskKind.EXECUTE)


def _priority_for_urgency(urgency: int, own: str | None = None) -> str:
    """Overdue and due-soon items raise the priority; otherwise the source's own priority stands."""
    return {0: WorkPriority.URGENT, 1: WorkPriority.HIGH}.get(urgency) or own or WorkPriority.NORMAL


def _candidate_records(users) -> tuple[dict[str, list[dict]], dict[int, set[str]]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    active_by_user: dict[int, set[str]] = defaultdict(set)
    period_owner_cache = {}
    generation = None
    for user in users:
        # The append-only chain serializes committed source changes. Don't reuse
        # an earlier reader's period owners across a concurrent audited change.
        # This is not a cache of grants or a snapshot of the whole worker pass.
        if len(users) > 1:
            latest = AuditEvent.objects.order_by("-pk").values_list("pk", flat=True).first()
            if latest != generation:
                period_owner_cache.clear()
                generation = latest
        context = collect_open_responsibilities(
            user, include_internal=True, period_owner_cache=period_owner_cache
        )
        if len(users) > 1:
            latest = AuditEvent.objects.order_by("-pk").values_list("pk", flat=True).first()
            if latest != generation:
                # A transfer can commit after the pre-check but before a cache
                # read. Discard that reader's candidates before stale-task cleanup.
                # Retry once with an empty cache, restoring an uncached reader's
                # semantics without starving under continuous concurrent writes.
                period_owner_cache.clear()
                generation = latest
                context = collect_open_responsibilities(
                    user, include_internal=True, period_owner_cache=period_owner_cache
                )
        for item in context["tasks"]:
            candidate = {**item, "_candidate_user_id": user.pk}
            grouped[item["_key"]].append(candidate)
            active_by_user[user.pk].add(item["_key"])
    return grouped, active_by_user


def _existing_responsibility_by_key(keys=None) -> dict[str, Task]:
    records = {}
    tasks = Task.objects.filter(source_type__in=["governance", "compliance"])
    if keys is not None:
        tasks = tasks.filter(source_snapshot__responsibility_key__in=list(keys))
    for task in tasks:
        key = task.source_snapshot.get("responsibility_key", "")
        if key:
            records[key] = task
    return records


def _sync_automatic_followers(task: Task, follower_ids: set[int], previous_ids: set[int]) -> None:
    remove_ids = previous_ids - follower_ids
    if not follower_ids and not remove_ids:
        return
    with transaction.atomic():
        if remove_ids:
            TaskFollower.objects.filter(task=task, user_id__in=remove_ids).delete()
        TaskFollower.objects.bulk_create(
            [TaskFollower(task=task, user_id=user_id) for user_id in follower_ids],
            ignore_conflicts=True,
        )


@unit_tree_scope()
def reconcile_responsibilities(user_ids: set[int] | None = None) -> dict[str, int]:
    from compliance.lifecycle import reconcile_archived_programs
    from work.project_services import lock_graph

    with transaction.atomic():
        lock_graph()
        reconcile_archived_programs()
        # Load the organization profile once, and build every row in its language: the stored title,
        # source status and labels then stay the same whichever reader's request runs the sync.
        with organization_locale():
            from governance.services.publication_corrections import reconcile_corrections

            # Targeted source services perform their own synchronous correction hand-off with
            # the real actor. A periodic full repair must not steal that audit attribution.
            if user_ids is None:
                reconcile_corrections()
            return _reconcile_responsibilities(user_ids)


_responsibility_batch = ContextVar("responsibility_batch", default=None)


def defer_responsibilities(user_ids):
    """Collect only inside an explicitly atomic business operation."""
    batch = _responsibility_batch.get()
    if batch is None:
        return False
    batch.add({pk for pk in user_ids if pk}, after_commit=False)
    return True


@contextmanager
def deferred_responsibilities():
    """Reconcile the final sources before committing, with savepoint-aware intents."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("deferred_responsibilities requires an atomic transaction")
    if _responsibility_batch.get() is not None:
        yield
        return

    def flush(users):
        if reconcile_responsibilities(users)["failures"]:
            raise ValidationError(gettext("Task synchronization failed."))

    batch = TransactionBatch(flush)
    token = _responsibility_batch.set(batch)
    try:
        yield
    except BaseException:
        batch.discard()
        raise
    finally:
        _responsibility_batch.reset(token)
    try:
        batch.finish()
    finally:
        batch.discard()


def reconcile_after_commit(user_ids) -> None:
    """Sync these users' tasks once the source change commits, outside the locks it holds.

    Every call of one transaction joins a single callback that syncs the union of its users, so a batch of
    saves (an import) reconciles once. A rolled-back callback leaves the registry, so the next call registers
    a new one instead of joining a callback that never runs.
    """
    ids = {pk for pk in user_ids if pk}
    if not ids:
        return
    if defer_responsibilities(ids):
        return
    connection = transaction.get_connection()
    pending = getattr(connection, "_work_pending_reconciliation", None)
    if pending and pending.pending:
        pending.add(ids)
        return

    def run(users):
        from .signals import _retry_reconciliation

        try:
            with timed_operation("work.reconcile.after_commit"):
                failed = reconcile_responsibilities(users)["failures"]
        except Exception:
            # The source change is committed; a later run retries the tasks.
            logger.exception("Task synchronization after commit failed for users %s.", sorted(users))
            failed = True
        if failed:
            _retry_reconciliation("after-commit")

    pending = connection._work_pending_reconciliation = TransactionBatch(run)
    pending.add(ids)


def _normalize_user_ids(user_ids) -> set[int]:
    normalized: set[int] = set()
    for value in user_ids:
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int):
            if 0 < value <= MAX_DB_INT:
                normalized.add(value)
        elif isinstance(value, str):
            if (parsed := bounded_pk(value.strip())) is not None:
                normalized.add(parsed)
    return normalized


def _reconcile_responsibilities(user_ids: set[int] | None) -> dict[str, int]:
    full = user_ids is None
    requested_ids = None if full else _normalize_user_ids(user_ids)
    if not full and not requested_ids:
        return ReconciliationResult().as_dict()
    users = get_user_model().objects.filter(is_active=True)
    if not full:
        users = users.filter(pk__in=requested_ids)
    users = list(users)
    affected_ids = {user.pk for user in users} if full else set(requested_ids)
    grouped, active_by_user = _candidate_records(users)
    open_tasks = Task.objects.filter(source_type__in=["governance", "compliance"]).exclude(
        status__in=TERMINAL_TASK_STATUSES
    )
    handover_ids = {}
    if not full:
        for task in open_tasks.filter(assignee_id__in=affected_ids):
            key = task.source_snapshot.get("responsibility_key", "")
            lead_ids = {
                item["_candidate_user_id"] for item in grouped.get(key, ()) if item["group"] != "follow"
            }
            if lead_ids:
                continue
            participants = {
                int(value)
                for value in task.source_snapshot.get("participant_ids", [])
                if str(value).isdigit()
            }
            remaining = participants - affected_ids
            if remaining:
                handover_ids[key] = affected_ids | remaining
        if handover_ids:
            # A replacement is reconciled only for the shared task that triggered its lookup.
            extra_ids = set().union(*handover_ids.values()) - affected_ids
            extra_users = list(get_user_model().objects.filter(is_active=True, pk__in=extra_ids))
            extra_grouped, _ = _candidate_records(extra_users)
            for key, participants in handover_ids.items():
                for item in extra_grouped.get(key, ()):
                    if item["_candidate_user_id"] in participants:
                        grouped[key].append(item)
    existing_by_key = _existing_responsibility_by_key(None if full else grouped)
    result = ReconciliationResult()
    active_source_keys: set[str] = set()

    for key, candidates in grouped.items():
        synced_ids = handover_ids.get(key, affected_ids)
        existing = existing_by_key.get(key)
        if existing and existing.source_key:
            active_source_keys.add(existing.source_key)
        try:
            old_snapshot = existing.source_snapshot if existing else {}
            old_participants = {
                int(value) for value in old_snapshot.get("participant_ids", []) if str(value).isdigit()
            }
            old_followers = {
                int(value) for value in old_snapshot.get("automatic_follower_ids", []) if str(value).isdigit()
            }
            holder = existing.assignee_id if existing else None
            current_participants = {item["_candidate_user_id"] for item in candidates}
            leads = [item for item in candidates if item["group"] != "follow"]
            primary = next((item for item in leads if item["_candidate_user_id"] == holder), None)
            if primary is None and leads:
                primary = min(leads, key=lambda item: item["_candidate_user_id"])
            # Co-holders (two managers of one contract) share a key: the holder keeps the task while
            # still a lead candidate, here or as a lead participant this partial run did not sync, so
            # syncs no longer hand it back and forth and reset it; else the lowest id takes it. A
            # follower who held a follow-up gives it up once leads exist.
            kept = primary is not None and (
                primary["_candidate_user_id"] == holder
                or (not full and holder in old_participants - old_followers - synced_ids)
            )
            if primary is None:
                primary = min(candidates, key=lambda item: item["_candidate_user_id"])
                assignee_id = holder if holder in current_participants else primary["_candidate_user_id"]
            else:
                assignee_id = holder if kept else primary["_candidate_user_id"]
            participants = (
                current_participants if full else (old_participants - synced_ids) | current_participants
            )
            current_followers = {
                item["_candidate_user_id"] for item in candidates if item["group"] == "follow"
            }
            if primary.get("_role_held"):
                # A role in a unit answers: its other holders follow the one shared task.
                current_followers |= {item["_candidate_user_id"] for item in leads} - {assignee_id}
            followers = current_followers if full else (old_followers - synced_ids) | current_followers
            if (
                not full
                and primary["group"] == "follow"
                and existing
                and existing.assignee_id not in synced_ids | {None}
            ):
                # Only followers were synced: the task stays as its holder's sync left it. Rebuilt from a
                # follower's row it turned into a follow-up and back on every sync, each time reopened
                # and logged as a handover (R4-PLAN-06).
                snapshot = {
                    **old_snapshot,
                    "participant_ids": sorted(participants),
                    "automatic_follower_ids": sorted(followers),
                }
                if snapshot != old_snapshot:
                    existing.source_snapshot = snapshot
                    existing.save(update_fields=["source_snapshot", "updated_at"])
                _sync_automatic_followers(existing, followers, old_followers)
                continue
            model_label = primary["_source_model"]
            assignment_field = primary["_assignment_field"]
            object_id = primary["_source_object_id"]
            required_capability_id = None
            if not assignment_field:
                required_capability_id = FUNCTIONAL_CAPABILITIES.get(
                    (primary["domain_key"], primary["group"])
                )
            functional = required_capability_id is not None
            snapshot = {
                **old_snapshot,
                "responsibility_key": key,
                "domain_key": primary["domain_key"],
                "domain_label": primary["domain"],
                "state": primary["state"],
                "participant_ids": sorted(participants),
                "automatic_follower_ids": sorted(followers),
                "model_label": model_label,
                "assignment_field": assignment_field,
                "functional": functional,
                "type_label": primary.get("type_label", ""),
            }
            spec = SourceTaskSpec(
                source_type=("compliance" if primary["domain_key"] == "conformidade" else "governance"),
                source_object_id=object_id,
                responsibility_key=key,
                title=primary["title"],
                # The source status shows apart ("Status at source"); it is no description (GRC-15).
                description=primary["_source_description"],
                unit_id=primary.get("_unit_id"),
                assignee_id=None if functional else assignee_id,
                required_capability_id=required_capability_id,
                priority=_priority_for_urgency(primary["urgency"], primary.get("_priority")),
                kind=_kind_for_group(primary["group"], primary.get("kind", "")),
                origin=TaskOrigin.MODULE,
                domain=primary["domain_key"],
                source_url=primary["url"],
                due_date=primary["due_date"],
                snapshot=snapshot,
            )
            active_source_keys.add(spec.source_key)
            if existing and source_task_unchanged(existing, spec):
                # Most of a user's items are unchanged; skip the lock, savepoint and re-read.
                task, outcome = existing, "unchanged"
            else:
                task, outcome = upsert_source_task(spec)
            _sync_automatic_followers(task, followers, old_followers)
            if outcome == "created":
                result.created += 1
            elif outcome == "updated":
                result.updated += 1
            elif outcome == "reopened":
                result.reopened += 1
        except Exception:
            logger.exception(gettext("Failure to reconcile responsibility %s."), key)
            result.failures += 1

    # Failed keys stay in active_source_keys, so their tasks are never closed as stale.
    if full:
        stale = open_tasks.exclude(source_key__in=active_source_keys)
        for source_key in stale.values_list("source_key", flat=True):
            if source_key and close_source_task(source_key=source_key):
                result.closed += 1
    else:
        from django.db.models import Q

        stale_candidates = open_tasks.exclude(source_key__in=active_source_keys)
        if transaction.get_connection().vendor == "postgresql":
            synced_universe = set(affected_ids)
            for members in handover_ids.values():
                synced_universe.update(members)
            if synced_universe:
                participant_match = Q(assignee_id__in=synced_universe)
                for uid in synced_universe:
                    # Top-level JSONB containment (@>) uses the jsonb_path_ops GIN index and matches legacy string IDs.
                    participant_match |= Q(source_snapshot__contains={"participant_ids": [uid]})
                    participant_match |= Q(source_snapshot__contains={"participant_ids": [str(uid)]})
                stale_candidates = stale_candidates.filter(participant_match)
        for task in stale_candidates:
            snapshot = dict(task.source_snapshot)
            participants = {
                int(value) for value in snapshot.get("participant_ids", []) if str(value).isdigit()
            }
            key = snapshot.get("responsibility_key", "")
            synced_ids = handover_ids.get(key, affected_ids)
            impacted = {
                user_id for user_id in participants & synced_ids if key not in active_by_user[user_id]
            }
            if not impacted:
                continue
            participants -= impacted
            if not participants:
                if task.source_key and close_source_task(source_key=task.source_key):
                    result.closed += 1
                continue
            # The task stays with the others; what it asked of those who left is answered.
            settle_task_requests(task, impacted)
            followers = {
                int(value) for value in snapshot.get("automatic_follower_ids", []) if str(value).isdigit()
            }
            old_followers = set(followers)
            followers -= impacted
            snapshot["participant_ids"] = sorted(participants)
            snapshot["automatic_follower_ids"] = sorted(followers)
            task.source_snapshot = snapshot
            task.save(update_fields=["source_snapshot", "updated_at"])
            _sync_automatic_followers(task, followers, old_followers)
            result.updated += 1
    return result.as_dict()


def _operation_specs() -> list[SourceTaskSpec]:
    from governance.management_views.operations import _sanitize_job_error

    specs: list[SourceTaskSpec] = []
    for job in BackgroundJob.objects.filter(status=JobStatus.DEAD):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(job.pk),
                responsibility_key="dead-job",
                title=format_lazy(
                    gettext_lazy("Work with definitive error: {value0}"), value0=f"{job.job_type}"
                ),
                description=_sanitize_job_error(job)[:2000],
                unit_id=None,
                required_capability_id="operation.jobs.execute",
                priority=WorkPriority.URGENT,
                kind=TaskKind.ALERT,
                origin=TaskOrigin.OPERATION,
                domain="processamento",
                source_url=reverse("management:job-detail", args=[job.pk]),
                snapshot={"access_capability": "operation.jobs.retry"},
            )
        )
    for mapping in ExternalMapping.objects.filter(state=SyncState.CONFLICT).select_related("connection"):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(mapping.pk),
                responsibility_key="glpi-conflict",
                title=format_lazy(
                    gettext_lazy("Solve GLPI conflict: {value0} {value1}"),
                    value0=f"{mapping.entity_type}",
                    value1=f"{mapping.external_id}",
                ),
                description=mapping.last_error
                or gettext("There are differences between the local registry and GLPI."),
                unit_id=None,
                required_capability_id="operation.synced-data.execute",
                priority=WorkPriority.HIGH,
                kind=TaskKind.ALERT,
                origin=TaskOrigin.OPERATION,
                domain="integracoes",
                source_url=reverse("management:integration-mapping-detail", args=[mapping.pk]),
                snapshot={"access_capability": "operation.synced-data.execute"},
            )
        )
    for batch in ImportBatch.objects.filter(status=ImportStatus.VALIDATED).select_related("uploaded_by"):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(batch.pk),
                responsibility_key="contract-import-confirmation",
                title=format_lazy(
                    gettext_lazy("Confirm import of contracts: {value0}"), value0=f"{batch.original_name}"
                ),
                description=gettext("The batch has been validated and is awaiting confirmation."),
                unit_id=None,
                assignee_id=batch.uploaded_by_id,
                priority=WorkPriority.HIGH,
                kind=TaskKind.EXECUTE,
                origin=TaskOrigin.OPERATION,
                domain="importacoes",
                source_url=reverse("management:import-detail", args=[batch.pk]),
                snapshot={
                    "access_capability": "operation.contract-imports.manage",
                    "participant_ids": [batch.uploaded_by_id],
                },
            )
        )
    return specs


def reconcile_operational_tasks() -> dict[str, int]:
    result = ReconciliationResult()
    active_keys = set()
    existing_open = {
        task.source_key: task
        for task in Task.objects.filter(source_type="operation").exclude(status__in=TERMINAL_TASK_STATUSES)
        if task.source_key
    }
    for spec in _operation_specs():
        active_keys.add(spec.source_key)
        try:
            existing = existing_open.get(spec.source_key)
            if upsert_source_task is _DEFAULT_UPSERT_SOURCE_TASK:
                task, outcome = upsert_source_task(spec, existing=existing)
            else:
                task, outcome = upsert_source_task(spec)
            if outcome == "created":
                result.created += 1
            elif outcome == "updated":
                result.updated += 1
            elif outcome == "reopened":
                result.reopened += 1
        except Exception:
            logger.exception(gettext("Failed to reconcile operational task %s."), spec.source_key)
            result.failures += 1
    stale = Task.objects.filter(source_type="operation").exclude(status__in=TERMINAL_TASK_STATUSES)
    if active_keys:
        stale = stale.exclude(source_key__in=active_keys)
    for source_key in stale.values_list("source_key", flat=True):
        retired_scf = bool(source_key and source_key.endswith(":scf-import-confirmation"))
        reason = gettext("SCF catalogs are now included with application upgrades.") if retired_scf else ""
        if source_key and close_source_task(source_key=source_key, cancelled=retired_scf, reason=reason):
            result.closed += 1
    return result.as_dict()


def reconcile_all_tasks() -> dict[str, int]:
    from governance.services.grc_work import close_stale

    responsibility = reconcile_responsibilities()
    operation = reconcile_operational_tasks()
    result = {key: responsibility[key] + operation[key] for key in ReconciliationResult().as_dict()}
    result["closed"] += close_stale()
    return result
