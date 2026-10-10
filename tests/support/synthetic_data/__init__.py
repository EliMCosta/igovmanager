"""Realistic synthetic dataset for the acceptance environment.

Entry points and load orchestration live here; each domain seeder lives in its own module.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ControlAssessment,
    ControlResponsibility,
    EvidenceArtifact,
    ProgramControl,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
)
from compliance.services.catalog import (
    confirm_catalog_import,
    create_catalog_import,
    parse_scf_csv,
    stage_catalog_import,
)
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    Capability,
    CapabilityCode,
    OrganizationUnit,
    RoleAssignment,
    UserIdentity,
)
from core.permissions import action_capability_candidates
from governance.models import (
    Application,
    ConfigurationItem,
    Contract,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTPlanKind,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorMeasurement,
    InstitutionalIndicatorTarget,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    ITProcess,
    MeasurementState,
    PlanningBudgetExecution,
    PlanningCycle,
    PlanningGuidingDocument,
    PlanningImprovement,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeedAlignment,
    Product,
    Publication,
    PublicationState,
    PublishedSnapshot,
    Service,
    Supplier,
)
from integrations.models import ExternalEntityType, ExternalMapping, SyncState, WebhookEvent, WebhookState
from tests.support.acceptance import GLPI_CONNECTION_NAME as GLPI_CONNECTION_NAME
from tests.support.acceptance import require_acceptance_mode as require_acceptance_mode
from tests.support.synthetic_data._shared import (
    CURRENT_PLANNING_CODE,
    DATASET_ACTION,
    DATASET_OBJECT_ID,
    DATASET_VERSION,
    EXPECTED_SCF_SHA256,
    EXPECTED_SCF_SUMMARY,
    EXPECTED_SCF_VERSION,
    SEED_OPERATOR_ROLE,
    SEED_OPERATOR_USERNAME,
    SyntheticContext,
)
from tests.support.synthetic_data._shared import INSTITUTIONAL_CONTROL_CODES as INSTITUTIONAL_CONTROL_CODES
from tests.support.synthetic_data._shared import SMOKE_CONTROLS as SMOKE_CONTROLS
from tests.support.synthetic_data._shared import _smoke_controls as _smoke_controls
from tests.support.synthetic_data.compliance import _pdf_upload as _pdf_upload
from tests.support.synthetic_data.compliance import _seed_compliance
from tests.support.synthetic_data.contracts import _seed_contracts, _seed_operations
from tests.support.synthetic_data.glpi import _bind_acceptance_mapping as _bind_acceptance_mapping
from tests.support.synthetic_data.glpi import _glpi_named as _glpi_named
from tests.support.synthetic_data.glpi import _seed_glpi
from tests.support.synthetic_data.governance import (
    _finish_governance_execution,
    _seed_governance,
    _seed_publications,
)
from tests.support.synthetic_data.planning import _seed_monitoring, _seed_planning
from tests.support.synthetic_data.portfolio import _seed_portfolio, _seed_references
from tests.support.synthetic_data.work import FLOW_TEMPLATES as FLOW_TEMPLATES
from tests.support.synthetic_data.work import _seed_flows_and_pools, _seed_work
from work.flow_models import FlowTemplate
from work.models import BacklogItem, Project, Sprint, Task, TaskOrigin, TaskPoolPolicy
from work.project_models import TaskDependency


def _dataset_marker():
    return (
        AuditEvent.objects.filter(
            action=DATASET_ACTION,
            object_type="acceptance.dataset",
            object_id=DATASET_OBJECT_ID,
        )
        .order_by("-id")
        .first()
    )


def _domain_content_exists() -> bool:
    checks = (
        SCFCatalogImport.objects.exists,
        SCFCatalogRelease.objects.exists,
        Service.objects.exists,
        ITProcess.objects.exists,
        Supplier.objects.exists,
        Contract.objects.exists,
        ICTStrategicObjective.objects.exists,
        PlanningCycle.objects.exists,
        Publication.objects.exists,
        ComplianceProgram.objects.exists,
        ExternalMapping.objects.exists,
        WebhookEvent.objects.exists,
    )
    return any(check() for check in checks)


def _validate_scf(path: Path) -> bytes:
    if not path.is_file():
        raise CommandError(f"SCF_CSV_PATH does not point to a regular file: {path}")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise CommandError(f"Could not read the SCF catalog: {path}") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != EXPECTED_SCF_SHA256:
        raise CommandError(
            "The SCF file does not match the expected 2026.2 distribution: "
            f"expected sha256={EXPECTED_SCF_SHA256}, received={digest}."
        )
    parsed = parse_scf_csv(content)
    if parsed.version != EXPECTED_SCF_VERSION:
        raise CommandError(
            f"Unexpected SCF version: expected={EXPECTED_SCF_VERSION}, received={parsed.version}."
        )
    mismatches = {
        key: (expected, parsed.summary.get(key))
        for key, expected in EXPECTED_SCF_SUMMARY.items()
        if parsed.summary.get(key) != expected
    }
    if mismatches:
        raise CommandError(f"Unexpected structural totals in SCF 2026.2: {mismatches}.")
    return content


def _import_catalog(content: bytes, filename: str, actor) -> SCFCatalogRelease:
    batch = create_catalog_import(content, filename, actor)
    batch = stage_catalog_import(batch)
    if batch.status != CatalogImportStatus.VALIDATED:
        raise CommandError(f"The SCF catalog could not be validated: {batch.error}")
    release = confirm_catalog_import(batch)
    if release.version != EXPECTED_SCF_VERSION or release.source_hash != EXPECTED_SCF_SHA256:
        raise CommandError("The stored SCF version does not match the validated file.")
    return release


def _ensure_seed_operator():
    """Create the explicit data role used by the acceptance data loader.

    The local Administrator is deliberately configuration-only.  The loader
    still needs an actor with the same business permissions it exercises, so
    it uses a dedicated, non-privileged fixture account instead of relying on
    an implicit administrator bypass.
    """
    user_model = get_user_model()
    operator, _ = user_model.objects.get_or_create(username=SEED_OPERATOR_USERNAME)
    operator.first_name = "Operator"
    operator.last_name = "Synthetic data load"
    operator.email = "acceptance.seed@govtic.local"
    operator.is_active = True
    operator.is_staff = False
    operator.is_superuser = False
    operator.set_unusable_password()
    operator.save(
        update_fields=[
            "first_name",
            "last_name",
            "email",
            "is_active",
            "is_staff",
            "is_superuser",
            "password",
            "updated_at",
        ]
        if hasattr(operator, "updated_at")
        else ["first_name", "last_name", "email", "is_active", "is_staff", "is_superuser", "password"]
    )
    UserIdentity.objects.update_or_create(user=operator, defaults={"technical_account": True})
    role, _ = AccessRole.objects.update_or_create(
        code=SEED_OPERATOR_ROLE,
        defaults={
            "name": "Synthetic data operator",
            "description": "Technical role restricted to the acceptance environment for loading demonstration data.",
            "active": True,
            "protected": False,
        },
    )
    role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.update_or_create(
        user=operator,
        role=role,
        unit=None,
        defaults={"source": AssignmentSource.LOCAL},
    )
    return operator


@transaction.atomic
def _seed_domain(release: SCFCatalogRelease) -> SyntheticContext:
    user_model = get_user_model()
    seed_operator = _ensure_seed_operator()
    usernames = (
        "admin.local",
        "bruno.governanca",
        "carla.conformidade",
        "diego.arquiteto",
        "elena.contratos",
        "gina.editorial",
        "joao.multifuncao",
        "katia.tic",
    )
    users = {item.username: item for item in user_model.objects.filter(username__in=usernames)}
    missing = sorted(set(usernames) - set(users))
    if missing:
        raise CommandError(f"Run bootstrap_acceptance before loading data: missing={missing}.")
    users[SEED_OPERATOR_USERNAME] = seed_operator
    units = {item.code: item for item in OrganizationUnit.objects.filter(code__in=["ORG", "TIC", "ADM"])}
    if set(units) != {"ORG", "TIC", "ADM"}:
        raise CommandError("ORG, TIC, and ADM units must exist before synthetic data loading.")
    context = SyntheticContext(
        today=timezone.localdate(),
        now=timezone.now(),
        units=units,
        users=users,
        release=release,
        references=_seed_references(),
        services={},
        processes={},
        suppliers={},
        contracts={},
    )
    _seed_portfolio(context)
    _seed_contracts(context)
    _seed_governance(context)
    _seed_planning(context)
    _seed_compliance(context)
    _finish_governance_execution(context)
    _seed_work(context)
    _seed_flows_and_pools(context)
    _seed_monitoring(context)
    _verify_execution_data()
    _seed_publications(context)
    _seed_operations(context)
    return context


def _verify_execution_data() -> None:
    from governance.services.pdca import require_project

    software = Project.objects.filter(code="ACE-PRJ-03", approach="SCRUM", scrum_enabled=True).first()
    if software is None or software.manager_role != "SCRUM_MASTER" or not software.product_managers.exists():
        raise CommandError("Scrum software project missing or incomplete in the dataset.")
    if not (
        software.backlog_items.count() >= 8
        and software.sprints.filter(state="CLOSED", items__result__outcome="DONE").exists()
        and software.sprints.filter(state="ACTIVE", items__allocated=True).exists()
        and software.sprints.filter(state="PLANNED").count() >= 2
        and software.backlog_items.filter(state="PENDING").exclude(sprint_entries__allocated=True).exists()
    ):
        raise CommandError("Scrum software project backlog and sprints are incomplete.")
    for item in software.backlog_items.all():
        item.full_clean()
        if item.state == "DONE" and item.tasks.exclude(status__in=["DONE", "CANCELLED"]).exists():
            raise CommandError("Accepted Scrum delivery contains open tasks.")
    for sprint in software.sprints.all():
        sprint.full_clean()
        for entry in sprint.items.all():
            entry.full_clean()
    projects = Project.objects.filter(code__startswith="ACE-PRJ-")
    for project in projects:
        project.full_clean()
        try:
            require_project(project)
        except ValidationError as exc:
            raise CommandError(
                f"Execution planning is not ready for {project.code}: {' '.join(exc.messages)}"
            ) from exc
        if not (
            project.tasks.filter(structure_type="PACKAGE", children__isnull=False).exists()
            and project.tasks.filter(structure_type="MILESTONE").exists()
            and project.schedule_baselines.exists()
            and hasattr(project, "charter")
            and project.stakeholders.exists()
            and project.costs.exists()
            and project.project_risks.exists()
            and project.change_requests.exists()
            and TaskDependency.objects.filter(predecessor__project=project).exists()
        ):
            raise CommandError(f"Detailed planning incomplete in project {project.code}.")
        for dependency in TaskDependency.objects.filter(predecessor__project=project):
            dependency.full_clean()
        for task in project.tasks.all():
            task.full_clean()
            if task.is_terminal != (task.closed_at is not None):
                raise CommandError(f"Inconsistent closure in task {task.title}.")
            if task.status == "DONE" and task.checklist.filter(completed_at__isnull=True).exists():
                raise CommandError(f"Incomplete checklist in completed task {task.title}.")
    for improvement in PlanningImprovement.objects.filter(
        review__period__plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
    ).select_related("task"):
        if improvement.task and (
            improvement.owner_id != improvement.task.assignee_id
            or improvement.due_date != improvement.task.due_date
        ):
            raise CommandError("The PDCA action differs from the linked task owner or deadline.")
    for execution in PlanningBudgetExecution.objects.filter(
        period__plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
    ).select_related("budget_item"):
        execution.full_clean()
        if execution.budget_item.fiscal_year != execution.period.period_start.year:
            raise CommandError("Budget execution belongs to another fiscal year.")
        if (
            not Decimal("0")
            <= execution.executed_amount
            <= execution.committed_amount
            <= execution.budget_item.planned_amount
        ):
            raise CommandError("Demonstration budget execution exceeds the planned amount.")
    if not PlanningMonitoringPeriod.objects.filter(
        plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE,
        state="APPROVED",
        indicator_measurements__measurement__source_reference="MON-ACE-001",
        indicator_measurements__measurement__state=MeasurementState.APPROVED,
    ).exists():
        raise CommandError("Monitoring must reuse the approved performance measurement.")


def _dataset_counts() -> dict[str, int]:
    return {
        "projects": Project.objects.filter(code__startswith="ACE-PRJ-").count(),
        "manual_tasks": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", origin=TaskOrigin.MANUAL
        ).count(),
        "project_packages": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", structure_type="PACKAGE"
        ).count(),
        "project_milestones": Task.objects.filter(
            project__code__startswith="ACE-PRJ-", structure_type="MILESTONE"
        ).count(),
        "project_dependencies": TaskDependency.objects.filter(
            predecessor__project__code__startswith="ACE-PRJ-"
        ).count(),
        "scrum_backlog_items": BacklogItem.objects.filter(project__code="ACE-PRJ-03").count(),
        "scrum_sprints": Sprint.objects.filter(project__code="ACE-PRJ-03").count(),
        "estimated_backlog_items": BacklogItem.objects.filter(
            project__code="ACE-PRJ-03", story_points__isnull=False
        ).count(),
        "default_flow_templates": FlowTemplate.objects.filter(is_default=True, active=True).count(),
        "self_claim_pool_policies": TaskPoolPolicy.objects.filter(self_claim_enabled=True).count(),
        "monitoring_reports": PlanningMonitoringPeriod.objects.filter(state="APPROVED").count(),
        "planning_improvements": PlanningImprovement.objects.count(),
        "services": Service.objects.count(),
        "products": Product.objects.count(),
        "applications": Application.objects.count(),
        "configuration_items": ConfigurationItem.objects.count(),
        "processes": ITProcess.objects.count(),
        "suppliers": Supplier.objects.count(),
        "contracts": Contract.objects.count(),
        "guiding_documents": GuidingDocument.objects.count(),
        "institutional_objectives": InstitutionalObjectiveVersion.objects.count(),
        "institutional_themes": InstitutionalTheme.objects.count(),
        "institutional_indicator_targets": InstitutionalIndicatorTarget.objects.count(),
        "planning_guiding_documents": PlanningGuidingDocument.objects.count(),
        "need_alignments": PlanningNeedAlignment.objects.count(),
        "planning_cycles": PlanningCycle.objects.count(),
        "planning_objectives": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision__plan__cycle__code=CURRENT_PLANNING_CODE
        ).count(),
        "publications": Publication.objects.count(),
        "snapshots": PublishedSnapshot.objects.count(),
        "programs": ComplianceProgram.objects.count(),
        "assessments": ProgramControl.objects.filter(assessments__isnull=False).distinct().count(),
        "findings": ComplianceFinding.objects.count(),
        "evidence": EvidenceArtifact.objects.count(),
        "glpi_mappings": ExternalMapping.objects.count(),
    }


def verify_synthetic_data() -> dict[str, int]:
    release = SCFCatalogRelease.objects.filter(
        version=EXPECTED_SCF_VERSION,
        source_hash=EXPECTED_SCF_SHA256,
    ).first()
    if release is None:
        raise CommandError("The validated SCF 2026.2 catalog is unavailable.")
    if (
        release.controls.count() != EXPECTED_SCF_SUMMARY["controls"]
        or release.domains.count() != EXPECTED_SCF_SUMMARY["domains"]
    ):
        raise CommandError("Stored SCF catalog totals are inconsistent.")
    counts = _dataset_counts()
    minimums = {
        "projects": 3,
        "manual_tasks": 44,
        "project_packages": 13,
        "project_milestones": 4,
        "project_dependencies": 12,
        "scrum_backlog_items": 8,
        "scrum_sprints": 4,
        "estimated_backlog_items": 8,
        "default_flow_templates": 2,
        "self_claim_pool_policies": 4,
        "monitoring_reports": 1,
        "planning_improvements": 1,
        "services": 2,
        "products": 1,
        "applications": 1,
        "configuration_items": 1,
        "processes": 2,
        "suppliers": 4,
        "contracts": 5,
        "guiding_documents": 3,
        "institutional_objectives": 1,
        "institutional_themes": 2,
        "institutional_indicator_targets": 3,
        "planning_guiding_documents": 1,
        "need_alignments": 1,
        "planning_cycles": 1,
        "planning_objectives": 1,
        "publications": 10,
        "snapshots": 7,
        "programs": 2,
        "assessments": 3,
        "findings": 3,
        "evidence": 2,
        "glpi_mappings": 10,
    }
    # Minimums only: testers add their own records (a planning cycle too) between restarts.
    failures = {key: (minimum, counts[key]) for key, minimum in minimums.items() if counts[key] < minimum}
    if failures:
        raise CommandError(f"Synthetic data loading is incomplete: {failures}.")
    state_checks = {
        "measurement_returned": IndicatorMeasurement.objects.filter(state=MeasurementState.RETURNED).exists(),
        "guiding_document_returned": GuidingDocumentRevision.objects.filter(
            state=GuidingDocumentRevisionState.RETURNED
        ).exists(),
        "institutional_plan_approved": GuidingDocumentRevision.objects.filter(
            document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
            state=GuidingDocumentRevisionState.APPROVED,
        ).exists(),
        "institutional_plan_selected": PlanningGuidingDocument.objects.filter(
            document_revision__document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
            document_revision__state=GuidingDocumentRevisionState.APPROVED,
        ).exists(),
        "assessment_returned": ControlAssessment.objects.filter(state=AssessmentState.RETURNED).exists(),
        "publication_draft": Publication.objects.filter(state=PublicationState.DRAFT).exists(),
        "publication_review": Publication.objects.filter(state=PublicationState.REVIEW).exists(),
        "publication_returned": Publication.objects.filter(state=PublicationState.RETURNED).exists(),
        "publication_published": Publication.objects.filter(state=PublicationState.PUBLISHED).count() >= 7,
        "planning_consolidated": PlanningCycle.objects.filter(
            code=CURRENT_PLANNING_CODE,
            active=True,
            mode=PlanningMode.CONSOLIDATED,
            plans__kind=ICTPlanKind.CONSOLIDATED,
        ).exists(),
        "planning_contributor_authorized": RoleAssignment.objects.filter(
            user__username="katia.tic",
            unit__code="TIC",
            role__active=True,
            role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.PLANNING_CONTRIBUTE, "create"
            ),
        ).exists(),
        "rasci_complete": set(ControlResponsibility.objects.values_list("responsibility", flat=True))
        >= set(ResponsibilityKind.values),
        "glpi_conflict": ExternalMapping.objects.filter(state=SyncState.CONFLICT).exists(),
        "ticket_mapping": ExternalMapping.objects.filter(entity_type=ExternalEntityType.TICKET).exists(),
        "change_mapping": ExternalMapping.objects.filter(entity_type=ExternalEntityType.CHANGE).exists(),
        "failed_webhook": WebhookEvent.objects.filter(state=WebhookState.FAILED).exists(),
    }
    missing_states = sorted(key for key, present in state_checks.items() if not present)
    if missing_states:
        raise CommandError(f"Diagnostic states missing from synthetic data: {missing_states}.")
    _verify_execution_data()
    return counts


@transaction.atomic
def load_synthetic_data(scf_path: str | Path) -> dict[str, object]:
    require_acceptance_mode()
    marker = _dataset_marker()
    if marker:
        marker_version = marker.metadata.get("dataset_version")
        if marker_version != DATASET_VERSION:
            raise CommandError(
                f"The database contains dataset {marker_version!r}, but the code requires {DATASET_VERSION!r}. "
                "Recreate the environment with podman compose -f compose.acceptance.yml down -v."
            )
        try:
            counts = verify_synthetic_data()
        except CommandError as exc:
            raise CommandError(
                f"The dataset marker exists, but the load is incomplete: {exc} "
                "Recreate the environment with podman compose -f compose.acceptance.yml down -v."
            ) from exc
        return {"created": False, "counts": counts}
    if _domain_content_exists():
        raise CommandError(
            "The database contains domain data without the synthetic load completion marker. "
            "This indicates a partial load or reused database. Recreate the volumes with "
            "podman compose -f compose.acceptance.yml down -v."
        )
    path = Path(scf_path)
    content = _validate_scf(path)
    actor = _ensure_seed_operator()
    if actor is None:
        raise CommandError("Run bootstrap_acceptance before load_synthetic_data.")
    release = _import_catalog(content, path.name, actor)
    context = _seed_domain(release)
    _seed_glpi(context)
    counts = verify_synthetic_data()
    AuditEvent.append(
        action=DATASET_ACTION,
        object_type="acceptance.dataset",
        object_id=DATASET_OBJECT_ID,
        actor=actor,
        source="SYSTEM",
        metadata={
            "dataset_version": DATASET_VERSION,
            "scf_version": release.version,
            "scf_sha256": release.source_hash,
            "counts": counts,
        },
    )
    return {"created": True, "counts": counts}
