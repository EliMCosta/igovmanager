from __future__ import annotations

import logging
from collections import defaultdict
from urllib.parse import urlsplit

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import Resolver404, resolve, reverse

from compliance.models import CatalogImportStatus, SCFCatalogImport
from core.models import BackgroundJob, CapabilityCode, JobStatus
from governance.models import ImportBatch, ImportStatus
from governance.services.dashboard import collect_open_responsibilities
from integrations.models import ExternalMapping, SyncState

from .adapters import SourceTaskSpec
from .models import TERMINAL_TASK_STATUSES, Task, TaskFollower, TaskKind, TaskOrigin, WorkPriority
from .services import ReconciliationResult, close_source_task, upsert_source_task

logger = logging.getLogger(__name__)

ROUTE_SOURCE_MAP = {
    "objective-detail": ("governance.ictstrategicobjective", "owner"),
    "decision-detail": ("governance.governancedecision", "owner"),
    "risk-detail": ("governance.governancerisk", "owner"),
    "indicator-detail": ("governance.performanceindicator", "owner"),
    "process-detail": ("governance.itprocess", "owner"),
    "continuity-detail": ("governance.continuityplan", "owner"),
    "guiding-document-detail": ("governance.guidingdocument", "owner"),
    "change-detail": ("governance.changeassessment", "owner"),
    "supplier-evaluation-detail": ("governance.supplierevaluation", "evaluator"),
    "publication-detail": ("governance.publication", ""),
    "assessment-detail": ("compliance.controlassessment", "executor"),
    "external-audit-diligence-detail": ("compliance.externalauditdiligence", "owner"),
    "finding-detail": ("compliance.compliancefinding", "owner"),
}

FUNCTIONAL_CAPABILITIES = {
    ("contratos", "execute"): CapabilityCode.CONTRACTS_INSPECT,
    ("documentos-direcionadores", "execute"): CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
    ("planejamento", "execute"): CapabilityCode.PLANNING_MANAGE,
    ("publicacoes", "execute"): CapabilityCode.PUBLICATIONS_PREPARE,
}

MARKER_SOURCE_MAP = {
    "workflow:measurement:": ("governance.indicatormeasurement", "measured_by", "reviewer"),
    "workflow:contract-review:": (
        "governance.contractperformancereview",
        "prepared_by",
        "reviewer",
    ),
    "workflow:guiding-document:": (
        "governance.guidingdocumentrevision",
        "",
        "reviewer",
    ),
    "workflow:continuity:": ("governance.continuityplan", "owner", "reviewer"),
    "workflow:supplier-evaluation:": (
        "governance.supplierevaluation",
        "evaluator",
        "reviewer",
    ),
    "workflow:planning-foundation:": (
        "governance.planningfoundationrevision",
        "",
        "decision_recorder",
    ),
    "workflow:planning-revision:": (
        "governance.ictplanrevision",
        "",
        "decision_recorder",
    ),
    "workflow:planning-period:": (
        "governance.planningmonitoringperiod",
        "",
        "decision_recorder",
    ),
    "workflow:planning-need:": ("governance.planningneed", "requester", ""),
    "workflow:publication:": ("governance.publication", "", "reviewer"),
}


def _route_name(url: str) -> str:
    try:
        return resolve(urlsplit(url).path).url_name or ""
    except Resolver404:
        return ""


def _source_meta(item: dict, candidate_user_id: int) -> tuple[str, str, str]:
    key = item["_key"]
    object_id = key.rsplit(":", 1)[-1]
    for marker, (model_label, execute_field, review_field) in MARKER_SOURCE_MAP.items():
        if marker in key:
            field = review_field if item["group"] == "review" else execute_field
            return model_label, field, object_id

    route_name = _route_name(item["url"])
    model_label, field = ROUTE_SOURCE_MAP.get(route_name, ("", ""))
    if item["domain_key"] == "obrigacoes":
        model_label, field = "governance.contractobligation", "owner"
    elif item["domain_key"] == "contratos" and route_name == "contract-detail":
        model_label, field = "", ""
    elif item["domain_key"] == "conformidade" and route_name == "finding-detail":
        if item["title"].startswith("Providência"):
            model_label, field = "compliance.findingaction", "owner"
    if model_label == "governance.changeassessment" and item["group"] == "review":
        field = "decision_reviewer"
    elif model_label == "governance.continuityplan" and item["group"] == "review":
        field = "reviewer"
    elif model_label == "governance.supplierevaluation" and item["group"] == "review":
        field = "reviewer"
    elif model_label == "governance.publication" and item["group"] == "review":
        field = "reviewer"
    elif model_label == "compliance.controlassessment":
        try:
            source = apps.get_model(model_label).objects.only("executor_id", "reviewer_id").get(
                pk=object_id
            )
            field = "reviewer" if source.reviewer_id == candidate_user_id else "executor"
        except (LookupError, apps.get_model(model_label).DoesNotExist):
            field = ""
    return model_label, field, object_id


def _kind_for_group(group: str, legacy_kind: str = "") -> str:
    if legacy_kind == "followup":
        return TaskKind.FOLLOW_UP
    return {
        "review": TaskKind.REVIEW,
        "follow": TaskKind.FOLLOW_UP,
    }.get(group, TaskKind.EXECUTE)


def _priority_for_urgency(urgency: int) -> str:
    return {
        0: WorkPriority.URGENT,
        1: WorkPriority.HIGH,
    }.get(urgency, WorkPriority.NORMAL)


def _candidate_records(users) -> tuple[dict[str, list[dict]], dict[int, set[str]]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    active_by_user: dict[int, set[str]] = defaultdict(set)
    for user in users:
        context = collect_open_responsibilities(user, include_internal=True)
        for item in context["tasks"]:
            candidate = {**item, "_candidate_user_id": user.pk}
            grouped[item["_key"]].append(candidate)
            active_by_user[user.pk].add(item["_key"])
    return grouped, active_by_user


def _existing_responsibility_by_key() -> dict[str, Task]:
    records = {}
    for task in Task.objects.filter(source_type__in=["governance", "compliance"]):
        key = task.source_snapshot.get("responsibility_key", "")
        if key:
            records[key] = task
    return records


@transaction.atomic
def _sync_automatic_followers(task: Task, follower_ids: set[int], previous_ids: set[int]) -> None:
    remove_ids = previous_ids - follower_ids
    if remove_ids:
        TaskFollower.objects.filter(task=task, user_id__in=remove_ids).delete()
    TaskFollower.objects.bulk_create(
        [TaskFollower(task=task, user_id=user_id) for user_id in follower_ids],
        ignore_conflicts=True,
    )


def reconcile_responsibilities(user_ids: set[int] | None = None) -> dict[str, int]:
    full = user_ids is None
    users = get_user_model().objects.filter(is_active=True)
    if user_ids is not None:
        users = users.filter(pk__in=user_ids)
    users = list(users)
    affected_ids = {user.pk for user in users}
    grouped, active_by_user = _candidate_records(users)
    existing_by_key = _existing_responsibility_by_key()
    result = ReconciliationResult()
    active_source_keys: set[str] = set()

    for key, candidates in grouped.items():
        existing = existing_by_key.get(key)
        if existing and existing.source_key:
            active_source_keys.add(existing.source_key)
        try:
            primary = next((item for item in candidates if item["group"] != "follow"), None)
            if primary is None:
                if existing and existing.assignee_id:
                    primary = min(candidates, key=lambda item: item["_candidate_user_id"])
                    assignee_id = existing.assignee_id
                else:
                    primary = min(candidates, key=lambda item: item["_candidate_user_id"])
                    assignee_id = primary["_candidate_user_id"]
            else:
                assignee_id = primary["_candidate_user_id"]

            old_snapshot = existing.source_snapshot if existing else {}
            old_participants = {
                int(value)
                for value in old_snapshot.get("participant_ids", [])
                if str(value).isdigit()
            }
            current_participants = {item["_candidate_user_id"] for item in candidates}
            participants = (
                current_participants
                if full
                else (old_participants - affected_ids) | current_participants
            )
            current_followers = {
                item["_candidate_user_id"] for item in candidates if item["group"] == "follow"
            }
            old_followers = {
                int(value)
                for value in old_snapshot.get("automatic_follower_ids", [])
                if str(value).isdigit()
            }
            followers = (
                current_followers
                if full
                else (old_followers - affected_ids) | current_followers
            )
            model_label, assignment_field, object_id = _source_meta(primary, assignee_id)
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
                source_type=(
                    "compliance"
                    if primary["domain_key"] == "conformidade"
                    else "governance"
                ),
                source_object_id=object_id,
                responsibility_key=key,
                title=primary["title"],
                description=primary["state"],
                unit_id=primary.get("_unit_id"),
                assignee_id=None if functional else assignee_id,
                required_capability_id=required_capability_id,
                priority=_priority_for_urgency(primary["urgency"]),
                kind=_kind_for_group(primary["group"], primary.get("kind", "")),
                origin=TaskOrigin.MODULE,
                domain=primary["domain_key"],
                source_url=primary["url"],
                due_date=primary["due_date"],
                snapshot=snapshot,
            )
            active_source_keys.add(spec.source_key)
            task, outcome = upsert_source_task(spec)
            _sync_automatic_followers(task, followers, old_followers)
            if outcome == "created":
                result.created += 1
            elif outcome == "updated":
                result.updated += 1
            elif outcome == "reopened":
                result.reopened += 1
        except Exception:
            logger.exception("Falha ao reconciliar a responsabilidade %s.", key)
            result.failures += 1

    if result.failures:
        return result.as_dict()

    open_tasks = Task.objects.filter(source_type__in=["governance", "compliance"]).exclude(
        status__in=TERMINAL_TASK_STATUSES
    )
    if full:
        stale = open_tasks.exclude(source_key__in=active_source_keys)
        for source_key in stale.values_list("source_key", flat=True):
            if source_key and close_source_task(source_key=source_key):
                result.closed += 1
    else:
        for task in open_tasks.exclude(source_key__in=active_source_keys):
            snapshot = dict(task.source_snapshot)
            participants = {
                int(value)
                for value in snapshot.get("participant_ids", [])
                if str(value).isdigit()
            }
            impacted = {
                user_id
                for user_id in participants & affected_ids
                if snapshot.get("responsibility_key", "") not in active_by_user[user_id]
            }
            if not impacted:
                continue
            participants -= impacted
            if not participants:
                if task.source_key and close_source_task(source_key=task.source_key):
                    result.closed += 1
                continue
            followers = {
                int(value)
                for value in snapshot.get("automatic_follower_ids", [])
                if str(value).isdigit()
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
    specs: list[SourceTaskSpec] = []
    for job in BackgroundJob.objects.filter(status=JobStatus.DEAD):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(job.pk),
                responsibility_key="dead-job",
                title=f"Trabalho com erro definitivo: {job.job_type}",
                description=job.last_error[:2000],
                unit_id=None,
                required_capability_id=CapabilityCode.JOBS_RETRY,
                priority=WorkPriority.URGENT,
                kind=TaskKind.ALERT,
                origin=TaskOrigin.OPERATION,
                domain="Fila de processamento",
                source_url=reverse("management:job-detail", args=[job.pk]),
                snapshot={"access_capability": CapabilityCode.JOBS_RETRY},
            )
        )
    for mapping in ExternalMapping.objects.filter(state=SyncState.CONFLICT).select_related("connection"):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(mapping.pk),
                responsibility_key="glpi-conflict",
                title=f"Resolver conflito GLPI: {mapping.entity_type} {mapping.external_id}",
                description=mapping.last_error or "Há divergências entre o registro local e o GLPI.",
                unit_id=None,
                required_capability_id=CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                priority=WorkPriority.HIGH,
                kind=TaskKind.ALERT,
                origin=TaskOrigin.OPERATION,
                domain="Integrações",
                source_url=reverse("management:integration-mapping-detail", args=[mapping.pk]),
                snapshot={"access_capability": CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE},
            )
        )
    for batch in ImportBatch.objects.filter(status=ImportStatus.VALIDATED).select_related("uploaded_by"):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(batch.pk),
                responsibility_key="contract-import-confirmation",
                title=f"Confirmar importação de contratos: {batch.original_name}",
                description="O lote foi validado e aguarda confirmação.",
                unit_id=None,
                assignee_id=batch.uploaded_by_id,
                priority=WorkPriority.HIGH,
                kind=TaskKind.EXECUTE,
                origin=TaskOrigin.OPERATION,
                domain="Importações",
                source_url=reverse("management:import-detail", args=[batch.pk]),
                snapshot={
                    "access_capability": CapabilityCode.CONTRACT_IMPORT_MANAGE,
                    "participant_ids": [batch.uploaded_by_id],
                },
            )
        )
    for batch in SCFCatalogImport.objects.filter(status=CatalogImportStatus.VALIDATED).select_related(
        "uploaded_by"
    ):
        specs.append(
            SourceTaskSpec(
                source_type="operation",
                source_object_id=str(batch.pk),
                responsibility_key="scf-import-confirmation",
                title=f"Confirmar importação SCF: {batch.original_name}",
                description="O catálogo foi validado e aguarda confirmação.",
                unit_id=None,
                assignee_id=batch.uploaded_by_id,
                priority=WorkPriority.HIGH,
                kind=TaskKind.EXECUTE,
                origin=TaskOrigin.OPERATION,
                domain="Importações",
                source_url=reverse("management:scf-import-detail", args=[batch.pk]),
                snapshot={
                    "access_capability": CapabilityCode.SCF_CATALOG_IMPORT,
                    "participant_ids": [batch.uploaded_by_id],
                },
            )
        )
    return specs


def reconcile_operational_tasks() -> dict[str, int]:
    result = ReconciliationResult()
    active_keys = set()
    for spec in _operation_specs():
        active_keys.add(spec.source_key)
        try:
            task, outcome = upsert_source_task(spec)
            if outcome == "created":
                result.created += 1
            elif outcome == "updated":
                result.updated += 1
            elif outcome == "reopened":
                result.reopened += 1
        except Exception:
            logger.exception("Falha ao reconciliar a tarefa operacional %s.", spec.source_key)
            result.failures += 1
    if result.failures:
        return result.as_dict()
    stale = Task.objects.filter(source_type="operation").exclude(
        status__in=TERMINAL_TASK_STATUSES
    )
    if active_keys:
        stale = stale.exclude(source_key__in=active_keys)
    for source_key in stale.values_list("source_key", flat=True):
        if source_key and close_source_task(source_key=source_key):
            result.closed += 1
    return result.as_dict()


def reconcile_all_tasks() -> dict[str, int]:
    responsibility = reconcile_responsibilities()
    operation = reconcile_operational_tasks()
    return {
        key: responsibility[key] + operation[key]
        for key in ReconciliationResult().as_dict()
    }
