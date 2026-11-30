from __future__ import annotations

import hashlib
import logging
import re
import uuid
import weakref
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, connections, models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext, gettext_lazy

from .encryption import EncryptedTextField
from .identity import ImmutableIdentityModel
from .languages import language_choices, preferred_language_choices
from .localization import default_time_zone

User = get_user_model()
logger = logging.getLogger(__name__)
# PostgreSQL advisory lock registry (734_821_0xx):
# - 047: Audit trail (AuditEvent.lock_trail, core/models.py)
# - 048: Topology closure (governance/services/topology.py)
# - 049: Access control (lock_access_changes, core/sod.py)
# - 057: Task graph (TASK_GRAPH_LOCK, core/models.py)
# - 060: Releases (governance/services/releases.py)
# - 061: Architecture (governance/services/architecture.py)
# - 062: Scheduler (SCHEDULER_LOCK, core/scheduler.py)
# Lock order: {049 access, 062 scheduler} -> 061 architecture -> 057 task graph ->
# {060 releases, 048 topology closure, 047 audit, rows}.
TASK_GRAPH_LOCK = 734_821_057
SCHEDULER_LOCK = 734_821_062


def lock_task_graph(*, using: str = DEFAULT_DB_ALIAS) -> None:
    """Take the task-graph lock (held until the transaction ends) before any row lock."""
    database = connections[using]
    if database.vendor == "postgresql":
        with database.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [TASK_GRAPH_LOCK])


class ModuleConfiguration(ImmutableIdentityModel):
    id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False, verbose_name=gettext_lazy("Id")
    )
    disabled_keys = models.JSONField(default=list, blank=True, verbose_name=gettext_lazy("Disabled keys"))

    class Meta:
        verbose_name = gettext_lazy("Module configuration")
        verbose_name_plural = gettext_lazy("Module configurations")
        constraints = [models.CheckConstraint(condition=Q(id=1), name="module_configuration_singleton")]

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def clean(self):
        from core.module_access import MODULES

        if self.pk != 1:
            raise ValidationError(gettext("The module configuration must be global and unique."))
        if not isinstance(self.disabled_keys, list) or any(
            not isinstance(key, str) or key not in MODULES for key in self.disabled_keys
        ):
            raise ValidationError({"disabled_keys": gettext("Select only valid configurable modules.")})


_monetary_locale_guard: ContextVar[tuple[str, weakref.ReferenceType[Any], tuple[str, ...], Any] | None] = (
    ContextVar("monetary_locale_guard", default=None)
)


class TimeStampedUUIDModel(ImmutableIdentityModel):
    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False, verbose_name=gettext_lazy("Id")
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=gettext_lazy("Created at"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        from core.localization import monetary_fields, organization_locale

        if not monetary_fields(type(self)):
            return super().save(*args, **kwargs)
        from django.utils.translation import get_language

        using = kwargs.get("using") or self._state.db or DEFAULT_DB_ALIAS
        db_conn = connections[using]
        guard = _monetary_locale_guard.get()
        if guard is not None:
            enclosing = guard[1]()
            if (
                db_conn.in_atomic_block
                and not db_conn.needs_rollback
                and guard[0] == using
                and enclosing is not None
                and any(block is enclosing for block in db_conn.atomic_blocks)
                and tuple(db_conn.savepoint_ids[: len(guard[2])]) == guard[2]
            ):
                with organization_locale(guard[3], language=get_language()):
                    return super().save(*args, **kwargs)
            _monetary_locale_guard.set(None)

        with transaction.atomic(using=using):
            # Graph before the settings row: the audit event of this save takes the graph after it.
            lock_task_graph(using=using)
            GovernanceSettings.load()
            profile = GovernanceSettings.objects.using(using).select_for_update().get(singleton=1)
            with organization_locale(profile, language=get_language()):
                result = super().save(*args, **kwargs)
        # Reuse the held lock/profile only after the inner savepoint succeeded inside an active outer atomic block.
        if db_conn.in_atomic_block and not db_conn.needs_rollback and db_conn.atomic_blocks:
            enclosing = db_conn.atomic_blocks[-1]
            base_sp = tuple(db_conn.savepoint_ids)
            _monetary_locale_guard.set((using, weakref.ref(enclosing), base_sp, profile))
            db_conn.on_commit(lambda: _monetary_locale_guard.set(None))
        return result


class OrganizationUnit(TimeStampedUUIDModel):
    code = models.CharField(max_length=32, unique=True, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name=gettext_lazy("Upper unit"),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Organization unit")
        verbose_name_plural = gettext_lazy("Organization units")
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"

    def _leader(self, leadership: str):
        # Lists prefetch "positions" (with occupant) to avoid one query per unit.
        cache = getattr(self, "_prefetched_objects_cache", {})
        if "positions" in cache:
            positions = [p for p in cache["positions"] if p.leadership == leadership]
            return positions[0].occupant if positions else None
        position = self.positions.select_related("occupant").filter(leadership=leadership).first()
        return position.occupant if position else None

    @property
    def head(self):
        return self._leader("HEAD")

    @property
    def deputy_head(self):
        return self._leader("DEPUTY")

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def clean(self) -> None:
        self.code = self.code.strip().upper()
        if self.parent_id and self.parent_id == self.pk:
            raise ValidationError({"parent": gettext("A unit cannot be subordinated to itself.")})
        ancestor = self.parent
        visited = {self.pk}
        while ancestor is not None:
            if ancestor.pk in visited:
                raise ValidationError({"parent": gettext("The unit hierarchy cannot contain cycles.")})
            visited.add(ancestor.pk)
            ancestor = ancestor.parent


class Role(models.TextChoices):
    ADMIN = "ADMIN", gettext_lazy("Administrator")
    GOVERNANCE_MANAGER = "GOVERNANCE_MANAGER", gettext_lazy("Governance manager")
    COMPLIANCE_MANAGER = "COMPLIANCE_MANAGER", gettext_lazy("Compliance manager")
    COMPLIANCE_EXECUTOR = "COMPLIANCE_EXECUTOR", gettext_lazy("Compliance executor")
    SERVICE_ARCHITECT = "SERVICE_ARCHITECT", gettext_lazy("Service architect")
    CONTRACT_MANAGER = "CONTRACT_MANAGER", gettext_lazy("Contract manager")
    CONTRACT_INSPECTOR = "CONTRACT_INSPECTOR", gettext_lazy("Contract reviewer")
    PROJECT_MANAGER = "PROJECT_MANAGER", gettext_lazy("Project manager")
    BUDGET_MANAGER = "BUDGET_MANAGER", gettext_lazy("Budget manager")
    FINANCIAL_EXECUTOR = "FINANCIAL_EXECUTOR", gettext_lazy("Financial executor")
    PAYMENT_OFFICER = "PAYMENT_OFFICER", gettext_lazy("Payment officer")
    EDITOR = "EDITOR", gettext_lazy("Editor")
    PUBLISHER = "PUBLISHER", gettext_lazy("Publisher")
    AUDITOR = "AUDITOR", gettext_lazy("Auditor")
    VIEWER = "VIEWER", gettext_lazy("Reader")


class CapabilityCategory(models.TextChoices):
    PORTFOLIO = "PORTFOLIO", gettext_lazy("Portfolio and architecture")
    MANAGEMENT = "MANAGEMENT", gettext_lazy("Management of work")
    CONTRACTS = "CONTRACTS", gettext_lazy("Contracts and suppliers")
    GOVERNANCE = "GOVERNANCE", gettext_lazy("Governance")
    PUBLICATION = "PUBLICATION", gettext_lazy("Publication")
    COMPLIANCE = "COMPLIANCE", gettext_lazy("Compliance")
    OPERATION = "OPERATION", gettext_lazy("Operation")
    SETTINGS = "SETTINGS", gettext_lazy("Settings")


class CapabilityCode(models.TextChoices):
    ARCHITECTURE_MANAGE = "governance.architecture.manage", gettext_lazy("Maintain enterprise architecture")
    ARCHITECTURE_REVIEW = "governance.architecture.review", gettext_lazy("Validate enterprise architecture")
    PRODUCTS_MANAGE = "portfolio.products.manage", gettext_lazy("Manage products")
    APPLICATIONS_MANAGE = "portfolio.applications.manage", gettext_lazy("Manage applications")
    CONFIGURATION_ITEMS_MANAGE = (
        "portfolio.configuration_items.manage",
        gettext_lazy("Manage configuration items"),
    )
    SERVICES_MANAGE = "portfolio.services.manage", gettext_lazy("Manage services")
    PROCESSES_MANAGE = "portfolio.processes.manage", gettext_lazy("Manage processes")
    PROCESSES_REVIEW = "portfolio.processes.review", gettext_lazy("Review process models and outcomes")
    PROJECTS_MANAGE = "portfolio.projects.manage", gettext_lazy("Manage projects")
    PROGRAMS_MANAGE = "portfolio.programs.manage", gettext_lazy("Manage project programs")
    MANAGEMENT_PORTFOLIOS_MANAGE = (
        "portfolio.management_portfolios.manage",
        gettext_lazy("Manage management portfolios"),
    )
    TASKS_MANAGE = "management.tasks.manage", gettext_lazy("Manage tasks")
    TOPOLOGY_MANAGE = "portfolio.topology.manage", gettext_lazy("Manage topology")
    SUPPLIERS_MANAGE = "contracts.suppliers.manage", gettext_lazy("Manage suppliers")
    CONTRACTS_MANAGE = "contracts.records.manage", gettext_lazy("Manage contracts")
    CONTRACTS_INSPECT = "contracts.inspection.manage", gettext_lazy("Supervise contracts")
    CONTRACTS_INSPECT_REVIEW = "contracts.inspection.review", gettext_lazy("Review monitoring records")
    GOVERNANCE_MANAGE = "governance.strategy.manage", gettext_lazy("Managing strategy and governance")
    PLANNING_MANAGE = "governance.planning.manage", gettext_lazy("Elaborate ICT planning")
    PLANNING_CONTRIBUTE = "governance.planning.contribute", gettext_lazy("Contribute to ICT planning")
    PLANNING_APPROVE = "governance.planning.approve", gettext_lazy("Approving ICT planning")
    PLANNING_MONITOR = "governance.planning.monitor", gettext_lazy("Monitor ICT planning")
    GUIDING_DOCUMENTS_MANAGE = (
        "governance.guiding_documents.manage",
        gettext_lazy("Manage guiding documents"),
    )
    GUIDING_DOCUMENTS_REVIEW = (
        "governance.guiding_documents.review",
        gettext_lazy("Review guiding documents"),
    )
    INDICATORS_MANAGE = "governance.indicators.manage", gettext_lazy("Manage indicators")
    INDICATORS_REVIEW = "governance.indicators.review", gettext_lazy("Review indicators")
    CHANGES_MANAGE = "governance.changes.manage", gettext_lazy("Manage changes")
    CHANGES_REVIEW = "governance.changes.review", gettext_lazy("Review changes")
    CONTINUITY_MANAGE = "governance.continuity.manage", gettext_lazy("Manage continuity")
    CONTINUITY_REVIEW = "governance.continuity.review", gettext_lazy("Review continuity")
    SUPPLIER_EVALUATIONS_MANAGE = (
        "governance.supplier-evaluations.manage",
        gettext_lazy("Manage supplier reviews"),
    )
    SUPPLIER_EVALUATIONS_REVIEW = (
        "governance.supplier-evaluations.review",
        gettext_lazy("Review supplier reviews"),
    )
    FINANCIAL_EXECUTE = (
        "governance.financial-execution.manage",
        gettext_lazy("Record commitments and recognized obligations"),
    )
    FINANCIAL_PAY = "governance.payments.manage", gettext_lazy("Record payments")
    BUDGET_MANAGE = "governance.budget.manage", gettext_lazy("Manage budget and finance")
    PAGES_MANAGE = "publication.pages.manage", gettext_lazy("Manage organizational pages")
    PUBLICATIONS_PREPARE = "publication.content.prepare", gettext_lazy("Prepare publications")
    PUBLICATIONS_REVIEW = "publication.content.review", gettext_lazy("Review and publish content")
    COMPLIANCE_VIEW = "compliance.access", gettext_lazy("Access compliance")
    COMPLIANCE_ASSURANCE_READ = "compliance.assurance.read", gettext_lazy("Consult evidence of compliance")
    COMPLIANCE_PROGRAMS_MANAGE = "compliance.programs.manage", gettext_lazy("Manage programs and baselines")
    COMPLIANCE_PROGRAMS_REVIEW = "compliance.programs.review", gettext_lazy("Review programs and assessments")
    COMPLIANCE_EXTERNAL_AUDIT_MANAGE = (
        "compliance.external-audits.manage",
        gettext_lazy("Manage external audits"),
    )
    COMPLIANCE_FINDINGS_MANAGE = (
        "compliance.findings.manage",
        gettext_lazy("Coordinate findings and arrangements"),
    )
    ACQUISITION_CONDITIONS = (
        "management.acquisition-conditions.update",
        gettext_lazy("Manage acquisition supply conditions"),
    )
    ACQUISITION_CONSUMPTION = (
        "management.acquisition-consumption.create",
        gettext_lazy("Record acquisition consumption"),
    )
    ACQUISITION_REVERSALS = (
        "management.acquisition-reversals.create",
        gettext_lazy("Reverse acquisition consumption"),
    )
    ACQUISITION_OPERATIONS = (
        "management.acquisition-operations.update",
        gettext_lazy("Manage acquisition operations"),
    )
    ACQUISITION_CATALOG_READ = (
        "management.acquisition-catalogs.read",
        gettext_lazy("Consult acquisition catalogs"),
    )
    ACQUISITION_CATALOG_IMPORT = (
        "management.acquisition-catalogs.import",
        gettext_lazy("Import acquisition catalogs"),
    )
    ACQUISITION_CATALOG_PUBLISH = (
        "management.acquisition-catalogs.publish",
        gettext_lazy("Publish acquisition catalogs"),
    )
    ACQUISITION_CATALOG_RECONCILE = (
        "management.acquisition-catalogs.execute",
        gettext_lazy("Reconcile acquisition classifications"),
    )
    SCF_CATALOG_IMPORT = "compliance.catalog.import", gettext_lazy("Import and consult SCF catalogs")
    SCF_CATALOG_TRANSLATIONS = (
        "compliance.catalog.translations.manage",
        gettext_lazy("Translate SCF catalogs"),
    )
    CONTRACT_IMPORT_VIEW = "operation.contract-imports.view", gettext_lazy("Consult contractual imports")
    CONTRACT_IMPORT_MANAGE = "operation.contract-imports.manage", gettext_lazy("Execute contractual imports")
    JOBS_VIEW = "operation.jobs.view", gettext_lazy("Consult processing queue")
    JOBS_RETRY = "operation.jobs.retry", gettext_lazy("Repeat jobs with error")
    AUDIT_VIEW = "operation.audit.view", gettext_lazy("Consult audit trail")
    SYNCED_DATA_VIEW = "operation.synced-data.view", gettext_lazy("View synchronized data")
    SYNCED_DATA_MANAGE = "operation.synced-data.manage", gettext_lazy("Operate synchronized data")
    SETTINGS_UNITS_MANAGE = "settings.units.manage", gettext_lazy("Manage organizational units")
    SETTINGS_REFERENCE_DATA_MANAGE = (
        "settings.reference-data.manage",
        gettext_lazy("Manage auxiliary lists"),
    )
    SETTINGS_FLOWS_MANAGE = "settings.flows.manage", gettext_lazy("Manage record flows")
    SETTINGS_INTEGRATIONS_VIEW = "settings.integrations.view", gettext_lazy("See integrations")
    SETTINGS_INTEGRATIONS_MANAGE = "settings.integrations.manage", gettext_lazy("Manage integrations")
    SETTINGS_ACCESS_CATALOG_VIEW = "settings.access-catalog.view", gettext_lazy("View permissions catalog")
    SETTINGS_ACCESS_ROLES_MANAGE = (
        "settings.access-roles.manage",
        gettext_lazy("Administer roles and permissions"),
    )
    SETTINGS_ACCESS_ASSIGNMENTS_MANAGE = (
        "settings.access-assignments.manage",
        gettext_lazy("Administer role assignments"),
    )
    SETTINGS_SOD_MANAGE = "settings.sod.manage", gettext_lazy("Administer segregation matrix")
    SETTINGS_USERS_MANAGE = "settings.users.manage", gettext_lazy("Administer users")


CAPABILITY_METADATA = {
    CapabilityCode.PROCESSES_REVIEW: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Independently review process models and effectiveness."),
    ),
    CapabilityCode.ARCHITECTURE_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Maintain architecture records and scenarios."),
    ),
    CapabilityCode.ARCHITECTURE_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Validate the realized enterprise architecture."),
    ),
    CapabilityCode.PRODUCTS_MANAGE: (CapabilityCategory.PORTFOLIO, gettext_lazy("Manage products.")),
    CapabilityCode.APPLICATIONS_MANAGE: (CapabilityCategory.PORTFOLIO, gettext_lazy("Manage applications.")),
    CapabilityCode.CONFIGURATION_ITEMS_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Manage configuration items."),
    ),
    CapabilityCode.SERVICES_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Create and change services."),
    ),
    CapabilityCode.PROCESSES_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Create and change processes."),
    ),
    CapabilityCode.PROJECTS_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Create and manage projects within the authorized scope."),
    ),
    CapabilityCode.PROGRAMS_MANAGE: (CapabilityCategory.PORTFOLIO, gettext_lazy("Manage project programs.")),
    CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Manage management portfolios."),
    ),
    CapabilityCode.TASKS_MANAGE: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Create, distribute and reassign tasks and configure task pools."),
    ),
    CapabilityCode.TOPOLOGY_MANAGE: (
        CapabilityCategory.PORTFOLIO,
        gettext_lazy("Change nodes, scopes and relationships."),
    ),
    CapabilityCode.SUPPLIERS_MANAGE: (
        CapabilityCategory.CONTRACTS,
        gettext_lazy("Create and change suppliers."),
    ),
    CapabilityCode.CONTRACTS_MANAGE: (
        CapabilityCategory.CONTRACTS,
        gettext_lazy("Create and amend contracts."),
    ),
    CapabilityCode.CONTRACTS_INSPECT: (
        CapabilityCategory.CONTRACTS,
        gettext_lazy("Register instruments, guardians, measurements and monitoring records."),
    ),
    CapabilityCode.CONTRACTS_INSPECT_REVIEW: (
        CapabilityCategory.CONTRACTS,
        gettext_lazy("Review and approve monitoring records."),
    ),
    CapabilityCode.GOVERNANCE_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Manage objectives, decisions, risks and governance instances."),
    ),
    CapabilityCode.PLANNING_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Configure cycles, develop strategic/tactical IT plan and maintain its revisions."),
    ),
    CapabilityCode.PLANNING_CONTRIBUTE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Submit needs and update items under your responsibility."),
    ),
    CapabilityCode.PLANNING_APPROVE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Register collegiate deliberations of ICT planning."),
    ),
    CapabilityCode.PLANNING_MONITOR: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Consolidate and monitor the implementation of a strategic/tactical IT plan."),
    ),
    CapabilityCode.GUIDING_DOCUMENTS_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Elaborate guiding documents and their reviews."),
    ),
    CapabilityCode.GUIDING_DOCUMENTS_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Review and approve guiding documents."),
    ),
    CapabilityCode.INDICATORS_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Create indicators and measurements."),
    ),
    CapabilityCode.INDICATORS_REVIEW: (CapabilityCategory.GOVERNANCE, gettext_lazy("Review measurements.")),
    CapabilityCode.CHANGES_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Record and assess changes."),
    ),
    CapabilityCode.CHANGES_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Deciding change assessments."),
    ),
    CapabilityCode.CONTINUITY_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Elaborate plans and exercises."),
    ),
    CapabilityCode.CONTINUITY_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Review continuity plans."),
    ),
    CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Elaborate supplier reviews."),
    ),
    CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Review supplier reviews."),
    ),
    CapabilityCode.FINANCIAL_EXECUTE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Record commitments, recognized obligations, adjustments and their reversals."),
    ),
    CapabilityCode.FINANCIAL_PAY: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Record payments and their reversals."),
    ),
    CapabilityCode.BUDGET_MANAGE: (
        CapabilityCategory.GOVERNANCE,
        gettext_lazy("Manage appropriations and spending projections."),
    ),
    CapabilityCode.PAGES_MANAGE: (
        CapabilityCategory.PUBLICATION,
        gettext_lazy("Manage organizational pages."),
    ),
    CapabilityCode.PUBLICATIONS_PREPARE: (
        CapabilityCategory.PUBLICATION,
        gettext_lazy("Prepare public content."),
    ),
    CapabilityCode.PUBLICATIONS_REVIEW: (
        CapabilityCategory.PUBLICATION,
        gettext_lazy("Approve and withdraw publications."),
    ),
    CapabilityCode.COMPLIANCE_VIEW: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Consult the compliance module."),
    ),
    CapabilityCode.COMPLIANCE_ASSURANCE_READ: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Consult records, evidence and compliance reports for independent assurance."),
    ),
    CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Configure programs, baselines, campaigns and controls."),
    ),
    CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Run the second line and decide revisions."),
    ),
    CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Record external audits, audit requests and reports."),
    ),
    CapabilityCode.COMPLIANCE_FINDINGS_MANAGE: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Coordinate findings, responses, and extensions."),
    ),
    CapabilityCode.ACQUISITION_CONDITIONS: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Manage acquisition supply conditions."),
    ),
    CapabilityCode.ACQUISITION_CONSUMPTION: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Record acquisition consumption."),
    ),
    CapabilityCode.ACQUISITION_REVERSALS: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Reverse acquisition consumption."),
    ),
    CapabilityCode.ACQUISITION_OPERATIONS: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Manage acquisition operations."),
    ),
    CapabilityCode.ACQUISITION_CATALOG_READ: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Consult acquisition catalogs."),
    ),
    CapabilityCode.ACQUISITION_CATALOG_IMPORT: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Import acquisition catalogs."),
    ),
    CapabilityCode.ACQUISITION_CATALOG_PUBLISH: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Publish acquisition catalogs."),
    ),
    CapabilityCode.ACQUISITION_CATALOG_RECONCILE: (
        CapabilityCategory.MANAGEMENT,
        gettext_lazy("Reconcile acquisition classifications."),
    ),
    CapabilityCode.SCF_CATALOG_IMPORT: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy(
            "Upload, validate, and publish official SCF Excel workbooks (.xlsx) and consult import history."
        ),
    ),
    CapabilityCode.SCF_CATALOG_TRANSLATIONS: (
        CapabilityCategory.COMPLIANCE,
        gettext_lazy("Initialize and edit local translations of SCF catalogs."),
    ),
    CapabilityCode.CONTRACT_IMPORT_VIEW: (
        CapabilityCategory.OPERATION,
        gettext_lazy("Consult lots of contracts."),
    ),
    CapabilityCode.CONTRACT_IMPORT_MANAGE: (
        CapabilityCategory.OPERATION,
        gettext_lazy("Import contractual data."),
    ),
    CapabilityCode.JOBS_VIEW: (CapabilityCategory.OPERATION, gettext_lazy("Consult work and errors.")),
    CapabilityCode.JOBS_RETRY: (CapabilityCategory.OPERATION, gettext_lazy("Line up dead jobs.")),
    CapabilityCode.AUDIT_VIEW: (CapabilityCategory.OPERATION, gettext_lazy("Consult the audit trail.")),
    CapabilityCode.SYNCED_DATA_VIEW: (
        CapabilityCategory.OPERATION,
        gettext_lazy("Consult business content received by integrations."),
    ),
    CapabilityCode.SYNCED_DATA_MANAGE: (
        CapabilityCategory.OPERATION,
        gettext_lazy("Conciliate and operate business content received by integrations."),
    ),
    CapabilityCode.SETTINGS_UNITS_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Maintain unit structure."),
    ),
    CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Maintain values used in selection fields."),
    ),
    CapabilityCode.SETTINGS_FLOWS_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy(
            "Set the default process of each kind of record and maintain the institutional calendar, task pool "
            "policies, task templates and project templates."
        ),
    ),
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Consult connections, synchronizations and conflicts."),
    ),
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Configure and operate external connections."),
    ),
    CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Please refer to the available permissions catalog."),
    ),
    CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Create, edit, activate and disable roles and their permissions."),
    ),
    CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Assign and remove user roles."),
    ),
    CapabilityCode.SETTINGS_SOD_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Edit the role incompatibility matrix."),
    ),
    CapabilityCode.SETTINGS_USERS_MANAGE: (
        CapabilityCategory.SETTINGS,
        gettext_lazy("Administer users and their reference data."),
    ),
}


# Capabilities in this set operate the access-control configuration itself.  They
# intentionally never imply access to business records.  This distinction is
# used for the emergency/superuser account as well as for the built-in Admin
# role.
CONFIGURATION_CAPABILITIES = frozenset(
    {
        CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW,
        CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
        CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
        CapabilityCode.SETTINGS_SOD_MANAGE,
        CapabilityCode.SETTINGS_USERS_MANAGE,
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
        CapabilityCode.SETTINGS_FLOWS_MANAGE,
        CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    }
)


CAPABILITY_METADATA.update(
    {
        "portfolio.versions.manage": (CapabilityCategory.PORTFOLIO, gettext_lazy("Manage catalog versions")),
        "portfolio.technical_documents.manage": (
            CapabilityCategory.PORTFOLIO,
            gettext_lazy("Manage technical documents"),
        ),
        "governance.releases.manage": (CapabilityCategory.GOVERNANCE, gettext_lazy("Manage releases")),
        "governance.release_execution.manage": (
            CapabilityCategory.GOVERNANCE,
            gettext_lazy("Execute releases"),
        ),
        "governance.release_reversals.manage": (
            CapabilityCategory.GOVERNANCE,
            gettext_lazy("Revert releases"),
        ),
        "operation.release_executors.manage": (
            CapabilityCategory.OPERATION,
            gettext_lazy("Configure release executors"),
        ),
    }
)


class Capability(ImmutableIdentityModel):
    id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, verbose_name=gettext_lazy("Id"))
    # The application owns the catalog, but action-level entries are generated
    # from the resource catalog and therefore are intentionally not constrained
    # by a static enum at the database/model validation layer.
    code = models.CharField(primary_key=True, max_length=80, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=160, verbose_name=gettext_lazy("Name"))
    description = models.TextField(verbose_name=gettext_lazy("Description"))
    category = models.CharField(
        max_length=20, choices=CapabilityCategory.choices, verbose_name=gettext_lazy("Category")
    )

    class Meta:
        verbose_name = gettext_lazy("Capability")
        verbose_name_plural = gettext_lazy("Capabilities")
        ordering = ["category", "name"]

    def __str__(self) -> str:
        return self.display_name

    @property
    def display_name(self):
        from django.utils.translation import get_language

        from core.localization import builtin_capabilities

        return builtin_capabilities(get_language() or "en").get(self.code, ("", self.name, ""))[1]

    @property
    def display_description(self):
        from django.utils.translation import get_language

        from core.localization import builtin_capabilities

        return builtin_capabilities(get_language() or "en").get(self.code, ("", "", self.description))[2]

    @property
    def resource(self) -> str:
        """Stable resource part of a capability code (for permission editors)."""
        return self.code.rsplit(".", 1)[0]

    @property
    def action(self) -> str:
        """Stable action part of a capability code (for permission editors)."""
        return self.code.rsplit(".", 1)[-1]

    @property
    def is_configuration(self) -> bool:
        return self.code in CONFIGURATION_CAPABILITIES or self.category == CapabilityCategory.SETTINGS

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("The permission catalog is unchangeable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        raise ValidationError(gettext("The permission catalog is unchangeable."))


class AccessRole(ImmutableIdentityModel):
    id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, verbose_name=gettext_lazy("Id"))
    code = models.CharField(primary_key=True, max_length=32, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=120, verbose_name=gettext_lazy("Name"))
    description = models.TextField(blank=True, verbose_name=gettext_lazy("Description"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))
    protected = models.BooleanField(default=False, verbose_name=gettext_lazy("Protected"))
    capabilities = models.ManyToManyField(
        Capability, blank=True, related_name="roles", verbose_name=gettext_lazy("Capabilities")
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=gettext_lazy("Created at"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))

    class Meta:
        verbose_name = gettext_lazy("Access role")
        verbose_name_plural = gettext_lazy("Access roles")
        ordering = ["name", "code"]

    def __str__(self) -> str:
        return self.display_name

    @property
    def display_name(self):
        from core.localization import builtin_role_label

        return builtin_role_label(self, 0)

    @property
    def display_description(self):
        from core.localization import builtin_role_label

        return builtin_role_label(self, 1)

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        original_code = getattr(self, "_original_code", self.code)
        if not self._state.adding and self.code != original_code:
            raise ValidationError({"code": gettext("The role code is unchangeable.")})
        if not self._state.adding and getattr(self, "_original_protected", self.protected):
            if not self.protected:
                raise ValidationError(
                    {"protected": gettext("Protected standard roles cannot be unprotected.")}
                )
        # Disabling a standard role would lock out everyone the directory maps to it, ADMIN included.
        if self.protected and not self.active and getattr(self, "_original_active", False):
            raise ValidationError(gettext("Protected standard roles cannot be disabled."))
        from .sod import lock_access_changes

        with transaction.atomic():
            lock_access_changes()
            self.full_clean()
            super().save(*args, **kwargs)
            self._original_code = self.code
            self._original_active = self.active

    def delete(self, *args: Any, **kwargs: Any):
        if self.protected:
            raise ValidationError(gettext("Protected standard roles cannot be deleted."))
        raise ValidationError(gettext("Disable the role to preserve the history."))

    def clean(self) -> None:
        # Capability changes are validated by the M2M access-control signal,
        # because the relation is not available while Model.full_clean() runs.
        if self.active and not self._state.adding:
            from .sod import users_with_activation_conflict

            conflict_users = users_with_activation_conflict(self.pk)
            if conflict_users:
                raise ValidationError(
                    {
                        "active": (
                            gettext(
                                "The role cannot be reactivated as long as there are users in conflict ({value0})."
                            ).format(value0=f"{', '.join(conflict_users[:10])}")
                        )
                    }
                )
        return None

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_code = instance.code
        instance._original_protected = instance.protected
        instance._original_active = instance.active
        return instance


class SegregationRule(TimeStampedUUIDModel):
    """An editable, organization-wide incompatibility between two roles."""

    role_a = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        related_name="segregation_rules_a",
        verbose_name=gettext_lazy("Role a"),
    )
    role_b = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        related_name="segregation_rules_b",
        verbose_name=gettext_lazy("Role b"),
    )
    reason = models.TextField(verbose_name=gettext_lazy("Reason"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Segregation rule")
        verbose_name_plural = gettext_lazy("Segregation rules")
        ordering = ["role_a__name", "role_b__name"]
        constraints = [
            models.UniqueConstraint(fields=["role_a", "role_b"], name="uniq_segregation_role_pair"),
        ]

    def __str__(self) -> str:
        return gettext("{value0} × {value1}").format(
            value0=f"{self.role_a.display_name}", value1=f"{self.role_b.display_name}"
        )

    def clean(self) -> None:
        if not self.role_a_id or not self.role_b_id:
            return
        if self.role_a_id == self.role_b_id:
            raise ValidationError({"role_b": gettext("A role cannot be incompatible with itself.")})
        if self.role_a_id > self.role_b_id:
            self.role_a_id, self.role_b_id = self.role_b_id, self.role_a_id
        duplicate = type(self).objects.filter(
            role_a_id=self.role_a_id,
            role_b_id=self.role_b_id,
        )
        if self.pk:
            duplicate = duplicate.exclude(pk=self.pk)
        if duplicate.exists():
            raise ValidationError(gettext("This incompatibility already exists in the matrix."))
        if self.active:
            from .sod import users_with_conflict

            conflict_users = users_with_conflict(self.role_a_id, self.role_b_id)
            if conflict_users:
                usernames = ", ".join(conflict_users[:10])
                raise ValidationError(
                    {
                        "active": (
                            gettext(
                                "The matrix cannot create this conflict while users {value0} have both roles."
                            ).format(value0=f"{usernames}")
                        )
                    }
                )

    def save(self, *args: Any, **kwargs: Any) -> None:
        from .sod import lock_access_changes

        with transaction.atomic():
            lock_access_changes()
            self.full_clean()
            super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        from .sod import lock_access_changes

        with transaction.atomic():
            lock_access_changes()
            return super().delete(*args, **kwargs)


# Public name used by integrations that refer to the matrix as role
# incompatibilities.  Keeping the alias avoids coupling clients to wording.
RoleIncompatibility = SegregationRule


class AssignmentSource(models.TextChoices):
    LOCAL = "LOCAL", gettext_lazy("Local")
    LDAP = "LDAP", "LDAP"
    POSITION = "POSITION", gettext_lazy("Staff position")


class RoleAssignmentManager(models.Manager):
    @staticmethod
    def _normalize_role(kwargs: dict[str, Any]) -> dict[str, Any]:
        role = kwargs.get("role")
        if isinstance(role, str):
            kwargs = dict(kwargs)
            kwargs["role_id"] = kwargs.pop("role")
        return kwargs

    def create(self, **kwargs):
        return super().create(**self._normalize_role(kwargs))

    def get_or_create(self, defaults=None, **kwargs):
        return super().get_or_create(defaults=defaults, **self._normalize_role(kwargs))

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        return super().update_or_create(
            defaults=defaults,
            create_defaults=create_defaults,
            **self._normalize_role(kwargs),
        )


class RoleAssignment(TimeStampedUUIDModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="role_assignments",
        verbose_name=gettext_lazy("User"),
    )
    role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        related_name="assignments",
        db_column="role",
        verbose_name=gettext_lazy("Role"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="role_assignments",
        help_text=gettext_lazy("Empty indicates global scope for role."),
        verbose_name=gettext_lazy("Unit"),
    )
    source = models.CharField(
        max_length=12,
        choices=AssignmentSource.choices,
        default=AssignmentSource.LOCAL,
        verbose_name=gettext_lazy("Origin"),
    )

    objects = RoleAssignmentManager()

    class Meta:
        verbose_name = gettext_lazy("Role assignment")
        verbose_name_plural = gettext_lazy("Role assignments")
        constraints = [
            models.UniqueConstraint(
                fields=["user", "role", "unit"],
                condition=Q(unit__isnull=False),
                name="uniq_user_role_unit",
            ),
            models.UniqueConstraint(
                fields=["user", "role"],
                condition=Q(unit__isnull=True),
                name="uniq_user_global_role",
            ),
        ]
        ordering = ["user__username", "role", "unit__code"]

    def __str__(self) -> str:
        scope = self.unit.code if self.unit else "global"
        return f"{self.user.username}: {self.role_id} ({scope})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Lock the user row while checking the full role set. This closes the
        # race where two concurrent assignments each pass validation alone but
        # together violate the segregation matrix.
        with transaction.atomic():
            from .sod import lock_access_changes

            lock_access_changes()
            lock_user(self.user_id)
            self.full_clean()
            super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any):
        from .sod import lock_access_changes

        with transaction.atomic():
            lock_access_changes()
            return super().delete(*args, **kwargs)

    def get_role_display(self) -> str:
        return self.role.display_name

    def clean(self) -> None:
        if not self.user_id:
            return

        other_assignments = type(self).objects.filter(user_id=self.user_id).exclude(pk=self.pk)
        role_id = self.role_id or ""
        if role_id == Role.ADMIN and self.unit_id is not None:
            raise ValidationError({"unit": gettext("The administrator role is only global.")})
        from .sod import assignment_conflicts

        existing_role_ids = set(other_assignments.filter(role__active=True).values_list("role_id", flat=True))
        if self.role_id and AccessRole.objects.filter(pk=self.role_id, active=True).exists():
            conflicts = assignment_conflicts(self.user_id, include_role=self.role_id)
            # assignment_conflicts sees the persisted assignment; include the
            # candidate explicitly so edits and replacements are checked too.
            conflicts = [
                rule
                for rule in conflicts
                if rule.role_a_id in existing_role_ids | {self.role_id}
                and rule.role_b_id in existing_role_ids | {self.role_id}
            ]
            if conflicts:
                labels = ", ".join(
                    gettext("{value0} × {value1}").format(
                        value0=f"{item.role_a.display_name}", value1=f"{item.role_b.display_name}"
                    )
                    for item in conflicts
                )
                message = gettext(
                    "The assignment violates the Separation of duties matrix: {value0}; incompatible roles cannot be attributed to the same person."
                ).format(value0=f"{labels}")
                raise ValidationError({"role": message})


class UserIdentitySource(models.TextChoices):
    REFERENCE = "REFERENCE", gettext_lazy("Local reference")
    LOCAL = "LOCAL", gettext_lazy("Local account")
    LDAP = "LDAP", gettext_lazy("LDAP directory")


class ThemePreference(models.TextChoices):
    SYSTEM = "system", gettext_lazy("System")
    LIGHT = "light", gettext_lazy("Light")
    DARK = "dark", gettext_lazy("Dark")


class DensityPreference(models.TextChoices):
    COMFORTABLE = "comfortable", gettext_lazy("Comfortable")
    COMPACT = "compact", gettext_lazy("Compact")


class UserIdentity(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="identity_metadata",
        verbose_name=gettext_lazy("User"),
    )
    source = models.CharField(
        max_length=12,
        choices=UserIdentitySource.choices,
        default=UserIdentitySource.REFERENCE,
        verbose_name=gettext_lazy("Origin"),
    )
    provider = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Provider"))
    subject = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Subject"))
    last_directory_sync_at = models.DateTimeField(
        null=True, blank=True, verbose_name=gettext_lazy("Last directory sync at")
    )
    preferred_language = models.CharField(
        max_length=35,
        choices=preferred_language_choices,
        blank=True,
        verbose_name=gettext_lazy("Preferred language"),
    )
    # Blank until the person picks one; meanwhile each device keeps its own stored choice.
    theme = models.CharField(
        max_length=6, choices=ThemePreference.choices, blank=True, verbose_name=gettext_lazy("Theme")
    )
    density = models.CharField(
        max_length=11, choices=DensityPreference.choices, blank=True, verbose_name=gettext_lazy("Density")
    )
    registration = models.CharField(
        max_length=32, blank=True, verbose_name=gettext_lazy("Registration number")
    )
    technical_account = models.BooleanField(
        default=False,
        verbose_name=gettext_lazy("Technical account"),
        help_text=gettext_lazy(
            "Hidden from people pickers and requests; for integrations, seed and contingency accounts."
        ),
    )
    must_change_password = models.BooleanField(
        default=False,
        verbose_name=gettext_lazy("Must change password"),
        help_text=gettext_lazy("Requires setting a new personal password on the next sign-in."),
    )

    class Meta:
        verbose_name = gettext_lazy("User identity")
        verbose_name_plural = gettext_lazy("User identities")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "subject"],
                condition=~Q(subject=""),
                name="uniq_directory_identity_subject",
            ),
            models.UniqueConstraint(
                fields=["registration"],
                condition=~Q(registration=""),
                name="uniq_identity_registration",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user.username} ({self.get_source_display()})"


class JobPositionKind(models.TextChoices):
    CAREER = "CAREER", gettext_lazy("Career position")
    FUNCTION = "FUNCTION", gettext_lazy("Commissioned function")


class JobPosition(TimeStampedUUIDModel):
    kind = models.CharField(max_length=12, choices=JobPositionKind.choices, verbose_name=gettext_lazy("Kind"))
    code = models.CharField(max_length=32, verbose_name=gettext_lazy("Code"))
    name = models.CharField(max_length=180, verbose_name=gettext_lazy("Name"))
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Career position or function")
        verbose_name_plural = gettext_lazy("Career positions and functions")
        ordering = ["kind", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "code"],
                name="uniq_job_position_kind_code",
                violation_error_message=gettext_lazy(
                    "A career position or function with this code already exists."
                ),
            )
        ]

    def __str__(self) -> str:
        return f"{self.code} — {self.name}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def clean(self) -> None:
        self.code = self.code.strip().upper()


class PositionLeadership(models.TextChoices):
    NONE = "NONE", gettext_lazy("None")
    HEAD = "HEAD", gettext_lazy("Unit head")
    DEPUTY = "DEPUTY", gettext_lazy("Deputy head")


class Position(TimeStampedUUIDModel):
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        related_name="positions",
        verbose_name=gettext_lazy("Unit"),
    )
    career_position = models.ForeignKey(
        JobPosition,
        on_delete=models.PROTECT,
        related_name="career_seats",
        limit_choices_to={"kind": JobPositionKind.CAREER},
        verbose_name=gettext_lazy("Career position"),
    )
    function = models.ForeignKey(
        JobPosition,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="function_seats",
        limit_choices_to={"kind": JobPositionKind.FUNCTION},
        verbose_name=gettext_lazy("Commissioned function"),
    )
    leadership = models.CharField(
        max_length=8,
        choices=PositionLeadership.choices,
        default=PositionLeadership.NONE,
        verbose_name=gettext_lazy("Leadership"),
    )
    occupant = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="position",
        verbose_name=gettext_lazy("Occupant"),
    )
    temporarily_absent = models.BooleanField(
        default=False,
        verbose_name=gettext_lazy("Occupant temporarily absent"),
        help_text=gettext_lazy(
            "During leave, open position assignments follow the substitution order. Clear on return."
        ),
    )
    default_roles = models.ManyToManyField(
        AccessRole,
        blank=True,
        related_name="positions",
        verbose_name=gettext_lazy("Default roles"),
        help_text=gettext_lazy("Granted to the occupant in the position's unit."),
    )
    active = models.BooleanField(default=True, verbose_name=gettext_lazy("Active"))

    class Meta:
        verbose_name = gettext_lazy("Staff position")
        verbose_name_plural = gettext_lazy("Positions")
        ordering = ["unit__code", "leadership", "career_position__code", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["unit"],
                condition=Q(leadership="HEAD"),
                name="uniq_position_unit_head",
                violation_error_message=gettext_lazy("The unit already has a head position."),
            ),
            models.UniqueConstraint(
                fields=["unit"],
                condition=Q(leadership="DEPUTY"),
                name="uniq_position_unit_deputy",
                violation_error_message=gettext_lazy("The unit already has a deputy head position."),
            ),
        ]

    def __str__(self) -> str:
        label = str(self.career_position.name)
        if self.function_id:
            label = f"{label} / {self.function.name}"
        return f"{self.unit.code} — {label}"

    def clean(self) -> None:
        errors: dict[str, str] = {}
        if self.career_position_id and self.career_position.kind != JobPositionKind.CAREER:
            errors["career_position"] = gettext("Select a career position.")
        if self.function_id and self.function.kind != JobPositionKind.FUNCTION:
            errors["function"] = gettext("Select a commissioned function.")
        if self.occupant_id:
            if not self.active:
                errors["occupant"] = gettext("An inactive position cannot have an occupant.")
            elif not self.occupant.is_active:
                errors["occupant"] = gettext("The occupant must be an active user.")
        if errors:
            raise ValidationError(errors)


class Holder(TimeStampedUUIDModel):
    """Who holds an assignment when it is not a fixed person: a position (whoever occupies it, see
    ``core.holders.resolve_position``) or an access role in a unit (everyone holding it there)."""

    position = models.OneToOneField(
        Position,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="holder",
        verbose_name=gettext_lazy("Position"),
    )
    role = models.ForeignKey(
        AccessRole,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="holders",
        verbose_name=gettext_lazy("Access role"),
    )
    unit = models.ForeignKey(
        OrganizationUnit,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="holders",
        verbose_name=gettext_lazy("Unit"),
    )

    class Meta:
        verbose_name = gettext_lazy("Position or role")
        verbose_name_plural = gettext_lazy("Positions and roles")
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(position__isnull=False, role__isnull=True, unit__isnull=True)
                    | Q(position__isnull=True, role__isnull=False, unit__isnull=False)
                ),
                name="holder_position_xor_role_unit",
            ),
            models.UniqueConstraint(fields=["role", "unit"], name="uniq_holder_role_unit"),
        ]

    def __str__(self) -> str:
        if self.position_id:
            position = self.position
            if position.leadership != PositionLeadership.NONE:
                return f"{position.get_leadership_display()} — {position.unit.code}"
            return str(position)
        return gettext("{role} in {unit}").format(role=self.role.display_name, unit=self.unit.code)


class TotpCredential(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_credential",
        verbose_name=gettext_lazy("User"),
    )
    secret = EncryptedTextField(max_length=64, editable=False, verbose_name=gettext_lazy("Secret"))
    confirmed_at = models.DateTimeField(editable=False, verbose_name=gettext_lazy("Confirmed at"))
    last_counter = models.BigIntegerField(
        default=-1, editable=False, verbose_name=gettext_lazy("Last counter")
    )

    class Meta:
        verbose_name = gettext_lazy("Totp credential")
        verbose_name_plural = gettext_lazy("Totp credentials")
        ordering = ["user__username"]

    def __str__(self) -> str:
        return gettext("TOTP {value0}").format(value0=f"{self.user.get_username()}")


class AuthenticationThrottle(ImmutableIdentityModel):
    key = models.CharField(max_length=64, primary_key=True, editable=False, verbose_name=gettext_lazy("Key"))
    failures = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Failures"))
    window_started_at = models.DateTimeField(verbose_name=gettext_lazy("Window started at"))
    blocked_until = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Blocked until"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))

    class Meta:
        verbose_name = gettext_lazy("Authentication throttle")
        verbose_name_plural = gettext_lazy("Authentication throttles")
        indexes = [models.Index(fields=["blocked_until"], name="auth_throttle_block_idx")]


def enrollment_expiry():
    return timezone.now() + timedelta(hours=24)


class TotpEnrollmentAuthorization(TimeStampedUUIDModel):
    expires_at = models.DateTimeField(default=enrollment_expiry)
    failures = models.PositiveSmallIntegerField(default=0)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_enrollment_authorization",
        verbose_name=gettext_lazy("User"),
    )

    class Meta:
        verbose_name = gettext_lazy("Totp enrollment authorization")
        verbose_name_plural = gettext_lazy("Totp enrollment authorizations")
        ordering = ["user__username"]

    def __str__(self) -> str:
        return gettext("TOTP registration authorized for {value0}").format(
            value0=f"{self.user.get_username()}"
        )


class ServiceAccount(TimeStampedUUIDModel):
    """A named, non-interactive API identity owned by the administrator who created it."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="service_account",
        verbose_name=gettext_lazy("User"),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        editable=False,
        related_name="owned_service_accounts",
        verbose_name=gettext_lazy("Responsible owner"),
    )
    purpose = models.TextField(verbose_name=gettext_lazy("Purpose"))

    class Meta:
        verbose_name = gettext_lazy("Service account")
        verbose_name_plural = gettext_lazy("Service accounts")
        ordering = ["user__username"]

    def __str__(self) -> str:
        return self.user.get_username()

    @classmethod
    def provision(cls, *, owner, username: str, display_name: str, purpose: str) -> ServiceAccount:
        with transaction.atomic():
            user = User(username=username, first_name=display_name)
            user.set_unusable_password()
            user.save()
            UserIdentity.objects.update_or_create(user=user, defaults={"technical_account": True})
            return cls.objects.create(user=user, owner=owner, purpose=purpose)

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk).exclude(owner_id=self.owner_id).exists()
        ):
            raise ValidationError({"owner": gettext("The owner of a service account cannot be transferred.")})
        return super().save(*args, **kwargs)

    @cached_property
    def owner_has_access(self) -> bool:
        from core.permissions import has_action_capability

        return self.owner.is_active and has_action_capability(
            self.owner, CapabilityCode.SETTINGS_USERS_MANAGE, "read", unit_id=""
        )


class AccessTokenKind(models.TextChoices):
    SERVICE = "SERVICE", gettext_lazy("Service account token")
    MCP = "MCP", gettext_lazy("MCP key")


KEY_ID_BYTES = 6
TOKEN_PREFIXES = {AccessTokenKind.SERVICE: "gtc_sa", AccessTokenKind.MCP: "gtc_mcp"}
API_PREFIX = "/api/v1/"
MCP_PATH = "/mcp"
# Access control and integration secrets stay out of reach of AI agents, even for administrators.
MCP_DENIED_API_PREFIXES = (
    f"{API_PREFIX}settings/",
    f"{API_PREFIX}integrations/",
    f"{API_PREFIX}management/releases/executors",  # No slash: also covers the .json suffix route.
)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def token_digest(secret: str) -> str:
    # The secret is 256 random bits, so a fast unsalted hash is enough.
    return hashlib.sha256(secret.encode()).hexdigest()


class AccessTokenQuerySet(models.QuerySet):
    def active(self):
        return self.filter(active_token_filter())


def active_token_filter(prefix: str = "") -> Q:
    """Tokens that still work; keep in step with AccessToken.is_active."""
    return Q(**{f"{prefix}revoked_at": None, f"{prefix}expires_at__gt": timezone.now()})


class AccessToken(ImmutableIdentityModel):
    """A bearer credential; only the SHA-256 of its secret is stored."""

    objects = AccessTokenQuerySet.as_manager()

    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="access_tokens",
        verbose_name=gettext_lazy("User"),
    )
    kind = models.CharField(max_length=8, choices=AccessTokenKind.choices, verbose_name=gettext_lazy("Kind"))
    name = models.CharField(max_length=80, verbose_name=gettext_lazy("Name"))
    key_id = models.CharField(max_length=16, unique=True, editable=False, verbose_name=gettext_lazy("Key id"))
    hashed_secret = models.CharField(
        max_length=64, editable=False, verbose_name=gettext_lazy("Hashed secret")
    )
    allow_write = models.BooleanField(default=False, verbose_name=gettext_lazy("Allow changes"))
    # SET_NULL: a person who issued or revoked a token can still be deleted; the audit trail keeps who.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
        verbose_name=gettext_lazy("Created by"),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=gettext_lazy("Created at"))
    expires_at = models.DateTimeField(verbose_name=gettext_lazy("Expires at"))
    revoked_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Revoked at"))
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Revoked by"),
    )
    last_used_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Last used at"))
    last_used_ip = models.GenericIPAddressField(
        null=True, blank=True, verbose_name=gettext_lazy("Last used from")
    )

    class Meta:
        verbose_name = gettext_lazy("Access token")
        verbose_name_plural = gettext_lazy("Access tokens")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name} ({self.key_id})"

    @classmethod
    def issue(cls, *, user, kind, name, days, allow_write, created_by, key_id="") -> tuple[AccessToken, str]:
        import secrets

        key_id = key_id or secrets.token_hex(KEY_ID_BYTES)
        secret = secrets.token_urlsafe(32)
        token = cls.objects.create(
            user=user,
            kind=kind,
            name=name,
            key_id=key_id,
            hashed_secret=token_digest(secret),
            allow_write=allow_write,
            created_by=created_by,
            expires_at=timezone.now() + timedelta(days=days),
        )
        return token, f"{TOKEN_PREFIXES[kind]}_{key_id}_{secret}"

    @classmethod
    def authenticate(cls, raw: str) -> AccessToken | None:
        """The token matching the plaintext, whatever its state; None for unknown or forged keys."""
        import hmac

        for kind, prefix in TOKEN_PREFIXES.items():
            if raw.startswith(f"{prefix}_"):
                key_id, _, secret = raw.removeprefix(f"{prefix}_").partition("_")
                token = (
                    cls.objects.select_related("user__service_account__owner")
                    .filter(kind=kind, key_id=key_id)
                    .first()
                )
                if token and secret and hmac.compare_digest(token.hashed_secret, token_digest(secret)):
                    return token
        return None

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and self.expires_at > timezone.now()

    def permits(self, method: str, path: str) -> bool:
        if self.kind == AccessTokenKind.MCP and path == MCP_PATH:
            return True  # The JSON-RPC transport is POST; its API sub-requests are checked here too.
        if method not in SAFE_METHODS and not self.allow_write:
            return False
        if self.kind == AccessTokenKind.SERVICE:
            return path.startswith(API_PREFIX)
        return (
            path.startswith(API_PREFIX)
            and not path.startswith(MCP_DENIED_API_PREFIXES)
            and method != "DELETE"
        )

    def revoke(self, by) -> None:
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.revoked_by = by
            self.save(update_fields=["revoked_at", "revoked_by"])


def _normalize_request_id(request_id: uuid.UUID | str | None) -> uuid.UUID | None:
    if request_id is None or request_id == "":
        return None
    if isinstance(request_id, uuid.UUID):
        return request_id
    if isinstance(request_id, str):
        try:
            return uuid.UUID(request_id)
        except ValueError as exc:
            raise ValidationError(
                gettext("“%(value)s” is not a valid UUID.") % {"value": request_id}
            ) from exc
    raise ValidationError(gettext("“%(value)s” is not a valid UUID.") % {"value": request_id})


class AuditEvent(ImmutableIdentityModel):
    id = models.BigAutoField(primary_key=True, verbose_name=gettext_lazy("Id"))
    occurred_at = models.DateTimeField(
        default=timezone.now, editable=False, db_index=True, verbose_name=gettext_lazy("Occurred at")
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="audit_events",
        verbose_name=gettext_lazy("Actor"),
    )
    actor_identifier = models.CharField(
        max_length=150, blank=True, editable=False, verbose_name=gettext_lazy("Actor identifier")
    )
    action = models.CharField(
        max_length=64, editable=False, db_index=True, verbose_name=gettext_lazy("Plan action")
    )
    object_type = models.CharField(
        max_length=160, editable=False, db_index=True, verbose_name=gettext_lazy("Object type")
    )
    object_id = models.CharField(
        max_length=64, blank=True, editable=False, db_index=True, verbose_name=gettext_lazy("Object id")
    )
    source = models.CharField(
        max_length=32, default="WEB", editable=False, verbose_name=gettext_lazy("Origin")
    )
    request_id = models.UUIDField(
        null=True, blank=True, editable=False, db_index=True, verbose_name=gettext_lazy("Request id")
    )
    before = models.JSONField(default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Before"))
    after = models.JSONField(default=dict, blank=True, editable=False, verbose_name=gettext_lazy("After"))
    metadata = models.JSONField(
        default=dict, blank=True, editable=False, verbose_name=gettext_lazy("Metadata")
    )
    previous_hash = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Previous hash")
    )
    entry_hash = models.CharField(
        max_length=64, unique=True, editable=False, verbose_name=gettext_lazy("Entry hash")
    )

    class Meta:
        verbose_name = gettext_lazy("Audit event")
        verbose_name_plural = gettext_lazy("Audit events")
        ordering = ["-id"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise ValidationError(gettext("Audit events are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise ValidationError(gettext("Audit events cannot be deleted."))

    @classmethod
    def lock_trail(cls) -> None:
        """Serialize appends to the hash chain; held until the transaction ends.

        The task graph comes first: audited saves of task sources take it before their audit event.
        """
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [TASK_GRAPH_LOCK])
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_047])

    @classmethod
    def append(
        cls,
        *,
        action: str,
        object_type: str,
        object_id: str = "",
        actor: User | None = None,
        source: str = "WEB",
        request_id: uuid.UUID | str | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        from core.audit import (
            audit_access_key,
            canonical_audit_json,
            notify_audit_observers,
            redact_and_normalize,
        )

        request_id = _normalize_request_id(request_id)
        if access_key := audit_access_key.get():
            metadata = {**(metadata or {}), "access_key": access_key}
        with transaction.atomic():
            cls.lock_trail()
            previous = cls.objects.order_by("-id").only("entry_hash").first()
            occurred_at = timezone.now()
            safe_before, ok_before = redact_and_normalize(before or {})
            safe_after, ok_after = redact_and_normalize(after or {})
            safe_metadata, ok_metadata = redact_and_normalize(metadata or {})
            actor_name = actor.get_username() if actor else ""
            object_id_str = str(object_id)
            request_id_str = str(request_id or "")
            payload = {
                "occurred_at": occurred_at.isoformat(),
                "actor": actor_name,
                "action": action,
                "object_type": object_type,
                "object_id": object_id_str,
                "source": source,
                "request_id": request_id_str,
                "before": safe_before,
                "after": safe_after,
                "metadata": safe_metadata,
                "previous_hash": previous.entry_hash if previous else "",
            }
            orjson_safe = (
                ok_before
                and ok_after
                and ok_metadata
                and actor_name.isascii()
                and object_id_str.isascii()
                and action.isascii()
                and object_type.isascii()
                and source.isascii()
                and request_id_str.isascii()
            )
            encoded = canonical_audit_json(payload, orjson_safe=orjson_safe)
            event = cls.objects.create(
                occurred_at=occurred_at,
                actor=actor,
                actor_identifier=payload["actor"],
                action=action,
                object_type=object_type,
                object_id=str(object_id),
                source=source,
                request_id=request_id,
                before=safe_before,
                after=safe_after,
                metadata=safe_metadata,
                previous_hash=payload["previous_hash"],
                entry_hash=hashlib.sha256(encoded).hexdigest(),
            )
            notify_audit_observers(event)
            return event


def lock_user(pk):
    """Lock a user row the way an audited user save does: audit trail first, then the row."""
    AuditEvent.lock_trail()
    return User.objects.select_for_update(no_key=True).get(pk=pk)


class NotificationSeverity(models.TextChoices):
    INFO = "INFO", gettext_lazy("Information")
    ACTION = "ACTION", gettext_lazy("Action required")
    WARNING = "WARNING", gettext_lazy("Warning")
    CRITICAL = "CRITICAL", gettext_lazy("Critical")


class EmailState(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    DIGEST = "DIGEST", gettext_lazy("Waiting for the daily digest")
    SENT = "SENT", gettext_lazy("Sent")
    FAILED = "FAILED", gettext_lazy("Failed")
    SKIPPED = "SKIPPED", gettext_lazy("Ignored")


class NotificationCategory(models.TextChoices):
    WORK = "WORK", gettext_lazy("Tasks, projects and releases")
    PLANNING = "PLANNING", gettext_lazy("ICT planning")
    COMPLIANCE = "COMPLIANCE", gettext_lazy("Compliance and audits")
    CONTRACTS = "CONTRACTS", gettext_lazy("Contracts and suppliers")
    GOVERNANCE = "GOVERNANCE", gettext_lazy("Risks and governance")
    SYSTEM = "SYSTEM", gettext_lazy("System and integrations")


class EmailDelivery(models.TextChoices):
    IMMEDIATE = "IMMEDIATE", gettext_lazy("E-mail each notification")
    DIGEST = "DIGEST", gettext_lazy("One daily digest")
    OFF = "OFF", gettext_lazy("No e-mail (in-app only)")


class NotificationEventType(models.TextChoices):
    WORK_TASK_ASSIGNED = "WORK_TASK_ASSIGNED", gettext_lazy("New task assigned or reassigned")
    WORK_TASK_DUE_SOON = "WORK_TASK_DUE_SOON", gettext_lazy("Task approaching due date")
    WORK_TASK_OVERDUE = "WORK_TASK_OVERDUE", gettext_lazy("Task due today or overdue")
    WORK_TASK_STATUS = "WORK_TASK_STATUS", gettext_lazy("Task status changed")
    WORK_PROJECT_RELEASE = "WORK_PROJECT_RELEASE", gettext_lazy("Project changes, releases and process steps")
    DISCUSSION_MENTION = "DISCUSSION_MENTION", gettext_lazy("Mentions in comments")
    DISCUSSION_COMMENT = "DISCUSSION_COMMENT", gettext_lazy("Comments on followed items")
    PLANNING_DEADLINE = "PLANNING_DEADLINE", gettext_lazy("Planning deadlines and urgency alerts")
    PLANNING_WORKFLOW = "PLANNING_WORKFLOW", gettext_lazy("Planning reviews, demands and links")
    COMPLIANCE_ASSIGNED = "COMPLIANCE_ASSIGNED", gettext_lazy("Assessments, findings and diligences assigned")
    COMPLIANCE_DEADLINE = "COMPLIANCE_DEADLINE", gettext_lazy("Compliance deadlines and expiring exceptions")
    COMPLIANCE_REVIEW = "COMPLIANCE_REVIEW", gettext_lazy("Compliance reviews, approvals and exceptions")
    CONTRACT_RENEWAL = "CONTRACT_RENEWAL", gettext_lazy("Contract renewal and expiration alerts")
    CONTRACT_WORKFLOW = "CONTRACT_WORKFLOW", gettext_lazy("Contract assignments, receipts and reviews")
    GOVERNANCE_RISK = "GOVERNANCE_RISK", gettext_lazy("Risks, treatments and risk reviews")
    GOVERNANCE_REVIEW = "GOVERNANCE_REVIEW", gettext_lazy("Documents, publications, changes and continuity")
    SYSTEM_INTEGRATION = "SYSTEM_INTEGRATION", gettext_lazy("Integrations, exports and system jobs")


NOTIFICATION_EVENT_METADATA: dict[str, tuple[str | None, Any]] = {
    NotificationEventType.WORK_TASK_ASSIGNED: (
        NotificationCategory.WORK,
        gettext_lazy("When a task or process delivery is created for you or reassigned to you."),
    ),
    NotificationEventType.WORK_TASK_DUE_SOON: (
        NotificationCategory.WORK,
        gettext_lazy("Advance reminder before a task reaches its due date or deadline."),
    ),
    NotificationEventType.WORK_TASK_OVERDUE: (
        NotificationCategory.WORK,
        gettext_lazy("When a task is due today or becomes overdue."),
    ),
    NotificationEventType.WORK_TASK_STATUS: (
        NotificationCategory.WORK,
        gettext_lazy(
            "When a task you follow or manage is blocked, completed, returned, cancelled or reopened."
        ),
    ),
    NotificationEventType.WORK_PROJECT_RELEASE: (
        NotificationCategory.WORK,
        gettext_lazy("Project change requests, releases, version approvals and automated process steps."),
    ),
    NotificationEventType.DISCUSSION_MENTION: (
        None,
        gettext_lazy(
            "When someone mentions you in a comment on a task, risk, contract, decision or finding."
        ),
    ),
    NotificationEventType.DISCUSSION_COMMENT: (
        None,
        gettext_lazy("New comments on tasks or records you follow."),
    ),
    NotificationEventType.PLANNING_DEADLINE: (
        NotificationCategory.PLANNING,
        gettext_lazy("Upcoming planning reviews, monitoring deadlines and urgency alerts."),
    ),
    NotificationEventType.PLANNING_WORKFLOW: (
        NotificationCategory.PLANNING,
        gettext_lazy("Work plan decisions, demands, realignments and project links."),
    ),
    NotificationEventType.COMPLIANCE_ASSIGNED: (
        NotificationCategory.COMPLIANCE,
        gettext_lazy(
            "When assessments, findings, actions, diligences or planned controls are assigned to you."
        ),
    ),
    NotificationEventType.COMPLIANCE_DEADLINE: (
        NotificationCategory.COMPLIANCE,
        gettext_lazy("Compliance due dates, overdue assessments, escalations and expiring exceptions."),
    ),
    NotificationEventType.COMPLIANCE_REVIEW: (
        NotificationCategory.COMPLIANCE,
        gettext_lazy("Submissions for review, approvals, returns, extensions and exception decisions."),
    ),
    NotificationEventType.CONTRACT_RENEWAL: (
        NotificationCategory.CONTRACTS,
        gettext_lazy("Contract renewal windows and expiration alerts."),
    ),
    NotificationEventType.CONTRACT_WORKFLOW: (
        NotificationCategory.CONTRACTS,
        gettext_lazy("Contract assignments, monitoring records, receipts and supplier evaluations."),
    ),
    NotificationEventType.GOVERNANCE_RISK: (
        NotificationCategory.GOVERNANCE,
        gettext_lazy("Risk referrals, treatment returns, acceptances and scheduled risk reviews."),
    ),
    NotificationEventType.GOVERNANCE_REVIEW: (
        NotificationCategory.GOVERNANCE,
        gettext_lazy("Guiding documents, publications, changes, continuity plans and indicators."),
    ),
    NotificationEventType.SYSTEM_INTEGRATION: (
        NotificationCategory.SYSTEM,
        gettext_lazy("GLPI synchronization issues, exports and background job alerts."),
    ),
}


DISCUSSION_CATEGORIES = {
    "work": NotificationCategory.WORK,
    "risk": NotificationCategory.GOVERNANCE,
    "decision": NotificationCategory.GOVERNANCE,
    "finding": NotificationCategory.COMPLIANCE,
    "contract": NotificationCategory.CONTRACTS,
}


def notification_category(key: str, event_type=None) -> str:
    event_type = event_type or notification_event_type(key)
    category, _ = NOTIFICATION_EVENT_METADATA[event_type]
    return category or DISCUSSION_CATEGORIES.get(
        key.lower().partition(":")[0], NotificationCategory.GOVERNANCE
    )


def event_delivery_by_category(event_type, defaults, override=""):
    category, _ = NOTIFICATION_EVENT_METADATA[event_type]
    categories = [category] if category else dict.fromkeys(DISCUSSION_CATEGORIES.values())
    return {category: override or defaults.get(category, EmailDelivery.IMMEDIATE) for category in categories}


def notification_event_type(key: str) -> str:
    lowered = (key or "").lower()
    if ":comment:" in lowered:
        if ":mention:" in lowered:
            return NotificationEventType.DISCUSSION_MENTION
        return NotificationEventType.DISCUSSION_COMMENT
    if lowered.startswith(("work:due_date:", "work:deadline:")):
        if ":d-" in lowered:
            return NotificationEventType.WORK_TASK_DUE_SOON
        return NotificationEventType.WORK_TASK_OVERDUE
    if lowered.startswith("work:task:"):
        if ":assigned:" in lowered:
            return NotificationEventType.WORK_TASK_ASSIGNED
        return NotificationEventType.WORK_TASK_STATUS
    if lowered.startswith("work-reconcile:"):
        return NotificationEventType.WORK_TASK_STATUS
    if lowered.startswith("bpm-referral:"):
        return NotificationEventType.WORK_TASK_ASSIGNED
    if lowered.startswith(("work", "release", "version-", "bpm", "capacity")):
        return NotificationEventType.WORK_PROJECT_RELEASE
    if lowered.startswith("planning"):
        if lowered.partition(":")[0] in {
            "planning-campaign-due",
            "planning-campaign-closing",
            "planning-action-overdue",
            "planning-milestone-overdue",
            "planning-period-due",
            "planning-period-overdue",
            "planning-review-due",
            "planning-urgency-request",
            "planning-urgency-request-expired",
            "planning-urgency-expired",
        }:
            return NotificationEventType.PLANNING_DEADLINE
        return NotificationEventType.PLANNING_WORKFLOW
    if lowered.startswith(
        (
            "compliance",
            "procedure",
            "external",
            "finding",
            "grc",
            "scf",
            "baseline",
            "triage-risk",
            "verify-correction",
        )
    ):
        if any(token in lowered for token in ("assigned", "reassigned", "baseline-planned")):
            return NotificationEventType.COMPLIANCE_ASSIGNED
        if any(
            token in lowered
            for token in (
                "-due",
                "overdue",
                "expir",
                "escalation",
                "finding-response:",
                "finding-action:",
            )
        ):
            return NotificationEventType.COMPLIANCE_DEADLINE
        return NotificationEventType.COMPLIANCE_REVIEW
    if lowered.startswith(("renewal", "contract-renewal")):
        return NotificationEventType.CONTRACT_RENEWAL
    if lowered.startswith(("contract", "supplier", "measurement", "acquisition")):
        return NotificationEventType.CONTRACT_WORKFLOW
    if lowered.startswith(("glpi", "export", "dead", "email")):
        return NotificationEventType.SYSTEM_INTEGRATION
    if lowered.startswith(("risk-", "governance:risk:")):
        return NotificationEventType.GOVERNANCE_RISK
    return NotificationEventType.GOVERNANCE_REVIEW


class NotificationPreference(TimeStampedUUIDModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preferences",
        verbose_name=gettext_lazy("User"),
    )
    category = models.CharField(
        max_length=16, choices=NotificationCategory.choices, verbose_name=gettext_lazy("Category")
    )
    delivery = models.CharField(
        max_length=12,
        choices=EmailDelivery.choices,
        default=EmailDelivery.IMMEDIATE,
        verbose_name=gettext_lazy("E-mail delivery"),
    )

    class Meta:
        verbose_name = gettext_lazy("Notification preference")
        verbose_name_plural = gettext_lazy("Notification preferences")
        constraints = [
            models.UniqueConstraint(fields=["user", "category"], name="uniq_notification_preference")
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.category}: {self.delivery}"


class NotificationEventPreference(TimeStampedUUIDModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_event_preferences",
        verbose_name=gettext_lazy("User"),
    )
    event_type = models.CharField(
        max_length=32,
        choices=NotificationEventType.choices,
        verbose_name=gettext_lazy("Event type"),
    )
    delivery = models.CharField(
        max_length=12,
        choices=EmailDelivery.choices,
        default=EmailDelivery.IMMEDIATE,
        verbose_name=gettext_lazy("E-mail delivery"),
    )

    class Meta:
        verbose_name = gettext_lazy("Notification event preference")
        verbose_name_plural = gettext_lazy("Notification event preferences")
        constraints = [
            models.UniqueConstraint(fields=["user", "event_type"], name="uniq_notification_event_preference")
        ]

    def __str__(self) -> str:
        return f"{self.user} · {self.event_type}: {self.delivery}"


DEFAULT_TASK_DUE_SOON_DAYS = 3
MIN_TASK_DUE_SOON_DAYS = 1
MAX_TASK_DUE_SOON_DAYS = 30


class NotificationUserSettings(TimeStampedUUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_user_settings",
        verbose_name=gettext_lazy("User"),
    )
    task_due_soon_days = models.PositiveSmallIntegerField(
        default=DEFAULT_TASK_DUE_SOON_DAYS,
        verbose_name=gettext_lazy("Task due-date reminder (days before)"),
        help_text=gettext_lazy(
            "How many days before a task's due date or deadline to send the advance reminder (1 to 30)."
        ),
    )

    class Meta:
        verbose_name = gettext_lazy("User notification settings")
        verbose_name_plural = gettext_lazy("User notification settings")
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    task_due_soon_days__gte=MIN_TASK_DUE_SOON_DAYS,
                    task_due_soon_days__lte=MAX_TASK_DUE_SOON_DAYS,
                ),
                name="notification_due_soon_days_range",
            )
        ]

    def clean(self) -> None:
        if (
            self.task_due_soon_days is None
            or not MIN_TASK_DUE_SOON_DAYS <= int(self.task_due_soon_days) <= MAX_TASK_DUE_SOON_DAYS
        ):
            raise ValidationError(
                {
                    "task_due_soon_days": gettext(
                        "Choose between {min} and {max} days before the due date."
                    ).format(min=MIN_TASK_DUE_SOON_DAYS, max=MAX_TASK_DUE_SOON_DAYS)
                }
            )

    def __str__(self) -> str:
        return f"{self.user} · D-{self.task_due_soon_days}"


class Notification(TimeStampedUUIDModel):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        verbose_name=gettext_lazy("Recipient"),
    )
    title = models.CharField(max_length=180, verbose_name=gettext_lazy("Title"))
    message = models.TextField(verbose_name=gettext_lazy("Message"))
    severity = models.CharField(
        max_length=12,
        choices=NotificationSeverity.choices,
        default=NotificationSeverity.INFO,
        verbose_name=gettext_lazy("Severity"),
    )
    category = models.CharField(
        max_length=16,
        choices=NotificationCategory.choices,
        default=NotificationCategory.GOVERNANCE,
        verbose_name=gettext_lazy("Category"),
    )
    event_type = models.CharField(
        max_length=32,
        choices=NotificationEventType.choices,
        blank=True,
        default="",
        db_index=True,
        verbose_name=gettext_lazy("Event type"),
    )
    link = models.CharField(max_length=500, blank=True, verbose_name=gettext_lazy("Link"))
    dedup_key = models.CharField(max_length=255, unique=True, verbose_name=gettext_lazy("Dedup key"))
    # "<label_lower>:<pk>" of the record the recipient must act on: its task closing settles the request.
    about = models.CharField(max_length=100, blank=True, default="", db_index=True, editable=False)
    read_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Read at"))
    email_state = models.CharField(
        max_length=12,
        choices=EmailState.choices,
        default=EmailState.PENDING,
        verbose_name=gettext_lazy("Email state"),
    )
    email_error = models.TextField(blank=True, verbose_name=gettext_lazy("Email error"))
    # Recipes of lazy title/message, re-rendered in the reader's language (core.localization.freeze_text).
    i18n = models.JSONField(default=dict, blank=True, editable=False)

    class Meta:
        verbose_name = gettext_lazy("Notification")
        verbose_name_plural = gettext_lazy("Notifications")
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["recipient"],
                condition=Q(read_at__isnull=True),
                name="notif_unread_recipient_idx",
            )
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        from core.localization import freeze_text, organization_locale, user_language

        if not self.event_type and self.dedup_key:
            self.event_type = notification_event_type(self.dedup_key)
        if self._state.adding:
            with organization_locale(language=user_language(self.recipient)):
                self.i18n = {
                    field: node
                    for field in ("title", "message")
                    if isinstance(node := freeze_text(getattr(self, field)), dict)
                }
                self.title = str(self.title)
                self.message = str(self.message)
        max_length = self._meta.get_field("title").max_length
        self.title = self.title[:max_length]
        super().save(*args, **kwargs)

    @property
    def display_title(self) -> str:
        from core.localization import render_text

        return render_text(self.i18n.get("title"), self.title)

    @property
    def display_message(self) -> str:
        from core.localization import render_text

        return render_text(self.i18n.get("message"), self.message)


class JobStatus(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    RUNNING = "RUNNING", gettext_lazy("Running")
    RETRY = "RETRY", gettext_lazy("Retry")
    SUCCEEDED = "SUCCEEDED", gettext_lazy("Completed")
    DEAD = "DEAD", gettext_lazy("Failed")


class JobQueue(models.TextChoices):
    REALTIME = "realtime", gettext_lazy("Realtime")
    HEAVY = "heavy", gettext_lazy("Heavy")


def _notify_job_queue(queue: str) -> None:
    """Wake idle PostgreSQL LISTEN/NOTIFY workers after the enqueuing transaction commits."""
    if queue not in {JobQueue.REALTIME, JobQueue.HEAVY}:
        return

    def _emit() -> None:
        if connection.vendor != "postgresql":
            return
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_notify(%s, '')", [f"govtic_jobs_{queue}"])
        except DatabaseError:
            logger.debug("Skipping pg_notify for queue %s.", queue, exc_info=True)

    transaction.on_commit(_emit)


class BackgroundJob(ImmutableIdentityModel):
    id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False, verbose_name=gettext_lazy("Id")
    )
    trace_context = models.JSONField(default=dict, blank=True, editable=False)
    actor_id = models.BigIntegerField(null=True, blank=True, editable=False)
    request_id = models.UUIDField(null=True, blank=True, editable=False)
    job_type = models.CharField(max_length=100, db_index=True, verbose_name=gettext_lazy("Job type"))
    queue = models.CharField(
        max_length=24,
        choices=JobQueue.choices,
        default=JobQueue.REALTIME,
        verbose_name=gettext_lazy("Queue"),
    )
    payload = models.JSONField(default=dict, verbose_name=gettext_lazy("Payload"))
    priority = models.SmallIntegerField(default=100, db_index=True, verbose_name=gettext_lazy("Priority"))
    status = models.CharField(
        max_length=12,
        choices=JobStatus.choices,
        default=JobStatus.PENDING,
        db_index=True,
        verbose_name=gettext_lazy("Status"),
    )
    run_at = models.DateTimeField(default=timezone.now, db_index=True, verbose_name=gettext_lazy("Run at"))
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name=gettext_lazy("Attempts"))
    max_attempts = models.PositiveSmallIntegerField(
        default=settings.JOB_MAX_ATTEMPTS, verbose_name=gettext_lazy("Max attempts")
    )
    locked_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Locked at"))
    heartbeat_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Heartbeat at"))
    locked_by = models.CharField(max_length=120, blank=True, verbose_name=gettext_lazy("Locked by"))
    last_error = models.TextField(blank=True, verbose_name=gettext_lazy("Last error"))
    result = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Result"))
    unique_key = models.CharField(
        max_length=255, null=True, blank=True, verbose_name=gettext_lazy("Unique key")
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=gettext_lazy("Created at"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Finished at"))

    class Meta:
        verbose_name = gettext_lazy("Background job")
        verbose_name_plural = gettext_lazy("Background jobs")
        ordering = ["priority", "run_at", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["unique_key"], condition=Q(unique_key__isnull=False), name="uniq_job_key"
            )
        ]
        indexes = [
            models.Index(
                fields=["queue", "priority", "run_at", "created_at"],
                condition=Q(status__in=[JobStatus.PENDING, JobStatus.RETRY]),
                name="job_claim_ready_idx",
            )
        ]

    @classmethod
    def enqueue(
        cls,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        unique_key: str | None = None,
        run_at: Any | None = None,
        priority: int = 100,
        queue: str | None = None,
    ) -> tuple[BackgroundJob, bool]:
        if job_type in {"planning.generate_artifacts", "grc.report.generate", "compliance.report.generate"}:
            from core.localization import locale_snapshot

            payload = {**(payload or {}), "_locale": locale_snapshot()}
        from core.audit import audit_actor_id, audit_request_id
        from core.jobs import job_queue_for
        from core.telemetry import capture_context

        resolved_queue = queue or job_queue_for(job_type)
        defaults = {
            "trace_context": capture_context(),
            "actor_id": audit_actor_id.get(),
            "request_id": audit_request_id.get(),
            "job_type": job_type,
            "queue": resolved_queue,
            "payload": payload or {},
            "run_at": run_at or timezone.now(),
            "priority": priority,
        }
        if unique_key:
            job, created = cls.objects.get_or_create(unique_key=unique_key, defaults=defaults)
        else:
            job, created = cls.objects.create(**defaults), True
        if created:
            _notify_job_queue(job.queue)
        return job, created

    @transaction.atomic
    def requeue(self, *, actor, reason: str, request_id: uuid.UUID | str | None = None) -> None:
        """Put a dead job back in line from its first attempt, and record who did it and why."""
        normalized_request_id = _normalize_request_id(request_id)
        self.status = JobStatus.RETRY
        self.attempts = 0
        self.run_at = timezone.now()
        self.locked_at = None
        self.heartbeat_at = None
        self.locked_by = ""
        self.finished_at = None
        self.save(
            update_fields=[
                "status",
                "attempts",
                "run_at",
                "locked_at",
                "heartbeat_at",
                "locked_by",
                "finished_at",
                "updated_at",
            ]
        )
        AuditEvent.append(
            action="BACKGROUND_JOB_RETRY",
            object_type="core.backgroundjob",
            object_id=str(self.pk),
            actor=actor,
            request_id=normalized_request_id,
            metadata={"job_type": self.job_type, "reason": reason},
        )
        _notify_job_queue(self.queue)

    @classmethod
    @transaction.atomic
    def recover_stale(cls) -> int:
        now = timezone.now()
        cutoff = now - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS)
        queryset = cls.objects.filter(
            Q(heartbeat_at__lt=cutoff) | Q(heartbeat_at__isnull=True, locked_at__lt=cutoff),
            status=JobStatus.RUNNING,
        ).order_by("pk")
        if connection.features.has_select_for_update_skip_locked:
            queryset = queryset.select_for_update(skip_locked=True)
        else:
            queryset = queryset.select_for_update()
        stale = list(queryset)
        if not stale:
            return 0
        retry_jobs = [job for job in stale if job.attempts < job.max_attempts]
        retry_ids = [job.pk for job in retry_jobs]
        exhausted = [job for job in stale if job.attempts >= job.max_attempts]
        if retry_ids:
            cls.objects.filter(pk__in=retry_ids).update(
                status=JobStatus.RETRY,
                finished_at=None,
                locked_at=None,
                heartbeat_at=None,
                locked_by="",
                run_at=now,
                last_error=gettext("Lock expired; work recovered automatically."),
                updated_at=now,
            )
            for queue in {job.queue for job in retry_jobs}:
                _notify_job_queue(queue)
        # Keep model .save() for DEAD jobs so operational-task signals fire.
        for job in exhausted:
            job.status = JobStatus.DEAD
            job.finished_at = now
            job.locked_at = None
            job.heartbeat_at = None
            job.locked_by = ""
            job.run_at = now
            job.last_error = gettext("Lock expired; limit of attempts reached.")
            job.save(
                update_fields=[
                    "status",
                    "finished_at",
                    "locked_at",
                    "heartbeat_at",
                    "locked_by",
                    "run_at",
                    "last_error",
                    "updated_at",
                ]
            )
        return len(stale)

    @classmethod
    def claim(cls, worker_id: str, *, queues: Sequence[str] | None = None) -> BackgroundJob | None:
        with transaction.atomic():
            queryset = cls.objects.filter(
                status__in=[JobStatus.PENDING, JobStatus.RETRY], run_at__lte=timezone.now()
            )
            if queues:
                queryset = queryset.filter(queue__in=list(queues))
            queryset = queryset.order_by("priority", "run_at", "created_at")
            if connection.features.has_select_for_update_skip_locked:
                queryset = queryset.select_for_update(skip_locked=True)
            else:
                queryset = queryset.select_for_update()
            job = queryset.first()
            if not job:
                return None
            now = timezone.now()
            job.status = JobStatus.RUNNING
            job.locked_at = now
            job.heartbeat_at = None
            job.locked_by = worker_id
            job.attempts += 1
            job.save(
                update_fields=["status", "locked_at", "heartbeat_at", "locked_by", "attempts", "updated_at"]
            )
            return job

    def renew_lease(self) -> bool:
        """Refresh the running attempt heartbeat without mutating claim-time locked_at."""
        now = timezone.now()
        updated = (
            type(self)
            .objects.filter(
                pk=self.pk,
                status=JobStatus.RUNNING,
                attempts=self.attempts,
                locked_by=self.locked_by,
                locked_at=self.locked_at,
            )
            .update(heartbeat_at=now, updated_at=now)
        )
        if updated:
            self.heartbeat_at = now
        return bool(updated)

    def _owns_locked_attempt(self) -> bool:
        current = type(self).objects.select_for_update().get(pk=self.pk)
        owns_attempt = (
            current.status == JobStatus.RUNNING
            and current.attempts == self.attempts
            and current.locked_by == self.locked_by
            and current.locked_at == self.locked_at
        )
        if not owns_attempt:
            logger.warning(gettext("Result discarded for expired attempt of work %s."), self.pk)
        return owns_attempt

    @transaction.atomic
    def succeed(self, result: dict[str, Any] | None = None) -> None:
        if not self._owns_locked_attempt():
            return
        self.status = JobStatus.SUCCEEDED
        self.result = result or {}
        self.last_error = ""
        self.finished_at = timezone.now()
        self.locked_at = None
        self.heartbeat_at = None
        self.locked_by = ""
        self.save(
            update_fields=[
                "status",
                "result",
                "last_error",
                "finished_at",
                "locked_at",
                "heartbeat_at",
                "locked_by",
                "updated_at",
            ]
        )

    @transaction.atomic
    def fail(self, error: Exception) -> None:
        if not self._owns_locked_attempt():
            return
        from .audit import redact_secret_text

        self.last_error = redact_secret_text(str(error), marker="[protected]")[:8000]
        self.locked_at = None
        self.heartbeat_at = None
        self.locked_by = ""
        if self.attempts >= self.max_attempts:
            self.status = JobStatus.DEAD
            self.finished_at = timezone.now()
        else:
            self.status = JobStatus.RETRY
            delay = min(3600, 30 * (2 ** max(0, self.attempts - 1)))
            self.run_at = timezone.now() + timedelta(seconds=delay)
        self.save(
            update_fields=[
                "status",
                "last_error",
                "locked_at",
                "heartbeat_at",
                "locked_by",
                "run_at",
                "finished_at",
                "updated_at",
            ]
        )


def default_alert_days() -> list[int]:
    return [360, 180, 120, 90, 60, 30]


class GovernanceSettings(ImmutableIdentityModel):
    singleton = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False, verbose_name=gettext_lazy("Singleton")
    )
    organization_name = models.CharField(
        max_length=255, default=gettext_lazy("Organization"), verbose_name=gettext_lazy("Organization name")
    )
    logo = models.ImageField(
        upload_to="branding/",
        blank=True,
        verbose_name=gettext_lazy("Logo"),
        help_text=gettext_lazy(
            "PNG, JPEG or WebP up to 512 KiB and 2048 pixels on a side. A square emblem fits best."
        ),
    )
    institutional_description = models.TextField(
        blank=True, verbose_name=gettext_lazy("Organizational description")
    )
    access_to_information_url = models.URLField(
        blank=True,
        verbose_name=gettext_lazy("Access to information service address"),
        help_text=gettext_lazy(
            "Linked in the public portal footer (e.g. the access to information service)."
        ),
    )
    ombudsman_url = models.URLField(
        blank=True,
        verbose_name=gettext_lazy("Ombudsman address"),
        help_text=gettext_lazy("Linked in the public portal footer."),
    )
    default_language = models.CharField(
        max_length=35, choices=language_choices, default="en", verbose_name=gettext_lazy("Default language")
    )
    time_zone = models.CharField(
        max_length=64, default=default_time_zone, verbose_name=gettext_lazy("Time zone")
    )
    currency = models.CharField(max_length=3, blank=True, verbose_name=gettext_lazy("Currency"))
    payment_term_days = models.PositiveSmallIntegerField(
        default=30, verbose_name=gettext_lazy("Payment term (days)")
    )
    require_tax_id = models.BooleanField(default=False, verbose_name=gettext_lazy("Require tax id"))
    require_procurement_reference = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require procurement reference")
    )
    require_technical_reviewer = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require technical reviewer")
    )
    require_administrative_reviewer = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Require administrative reviewer")
    )
    require_procurement_documents = models.BooleanField(
        default=True, verbose_name=gettext_lazy("Require procurement planning documents")
    )
    # The renewal decision window: it opens start_renewal_days before the end of the term
    # and the decision is overdue from urgent_renewal_days.
    start_renewal_days = models.PositiveSmallIntegerField(
        default=360, verbose_name=gettext_lazy("Renewal decision window opens (days before end)")
    )
    urgent_renewal_days = models.PositiveSmallIntegerField(
        default=180, verbose_name=gettext_lazy("Renewal decision deadline (days before end)")
    )
    alert_days = models.JSONField(default=default_alert_days, verbose_name=gettext_lazy("Alert days"))
    mcp_enabled = models.BooleanField(
        default=True,
        verbose_name=gettext_lazy("Allow MCP access"),
        help_text=gettext_lazy(
            "People can create personal keys that let AI agents act with their permissions."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))

    def clean(self) -> None:
        from core.localization import validate_organization_settings

        validate_organization_settings(self)
        if self.urgent_renewal_days > self.start_renewal_days:
            raise ValidationError(gettext("The urgent deadline must be on or before the recommended start."))
        if not isinstance(self.alert_days, list) or not all(
            isinstance(value, int) and not isinstance(value, bool) and value > 0 for value in self.alert_days
        ):
            raise ValidationError({"alert_days": gettext("Please provide a list of whole positive days.")})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self._state.adding:
                # Graph before the settings row, as in TimeStampedUUIDModel.save. Not on creation: there
                # is no row to wait for, and concurrent first loads rely on the unique key (get_or_create).
                lock_task_graph()
                type(self).objects.select_for_update().get(pk=self.pk)
            self.full_clean()
            _monetary_locale_guard.set(None)
            result = super().save(*args, **kwargs)
            from . import cache_epochs

            cache_epochs.invalidate("settings")
            return result

    @classmethod
    def load(cls) -> GovernanceSettings:
        from copy import copy

        from . import cache_epochs

        def _fetch() -> GovernanceSettings:
            instance, _ = cls.objects.get_or_create(singleton=1)
            return instance

        copied = copy(cache_epochs.get_or_load("settings", _fetch))
        if isinstance(copied.alert_days, list):
            copied.alert_days = list(copied.alert_days)
        return copied

    class Meta:
        # Created by governance; the table keeps its name so identity triggers and data stay intact.
        db_table = "governance_governancesettings"
        verbose_name = gettext_lazy("Organization settings")
        verbose_name_plural = gettext_lazy("Organization settings")


class EmailTransport(models.TextChoices):
    ENVIRONMENT = "ENVIRONMENT", gettext_lazy("Server environment (default)")
    SMTP = "SMTP", gettext_lazy("SMTP server")
    REST_API = "REST_API", gettext_lazy("REST API")
    DISABLED = "DISABLED", gettext_lazy("Disabled (in-app only)")


class EmailSmtpSecurity(models.TextChoices):
    STARTTLS = "STARTTLS", gettext_lazy("STARTTLS (recommended)")
    SSL = "SSL", gettext_lazy("SSL/TLS")
    NONE = "NONE", gettext_lazy("None (unencrypted)")


class EmailApiProvider(models.TextChoices):
    RESEND = "RESEND", gettext_lazy("Resend")
    SENDGRID = "SENDGRID", gettext_lazy("SendGrid")
    BREVO = "BREVO", gettext_lazy("Brevo")
    MAILGUN = "MAILGUN", gettext_lazy("Mailgun")
    POSTMARK = "POSTMARK", gettext_lazy("Postmark")
    GENERIC = "GENERIC", gettext_lazy("Generic HTTPS JSON API")


class EmailApiAuthType(models.TextChoices):
    BEARER = "BEARER", gettext_lazy("Bearer token (Authorization: Bearer)")
    HEADER = "HEADER", gettext_lazy("Custom API key header")
    BASIC = "BASIC", gettext_lazy("HTTP Basic authentication")
    NONE = "NONE", gettext_lazy("None")


EMAIL_API_DEFAULT_ENDPOINTS: dict[str, str] = {
    EmailApiProvider.RESEND: "https://api.resend.com/emails",
    EmailApiProvider.SENDGRID: "https://api.sendgrid.com/v3/mail/send",
    EmailApiProvider.BREVO: "https://api.brevo.com/v3/smtp/email",
    EmailApiProvider.MAILGUN: "https://api.mailgun.net/v3/{domain}/messages",
    EmailApiProvider.POSTMARK: "https://api.postmarkapp.com/email",
    EmailApiProvider.GENERIC: "",
}

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,79}$")
_DOMAIN_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_FORBIDDEN_CUSTOM_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "content-length",
        "transfer-encoding",
        "connection",
        "cookie",
        "content-type",
        "accept-encoding",
    }
)
_FORBIDDEN_AUTH_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "cookie"})


class EmailServiceConfiguration(ImmutableIdentityModel):
    singleton = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False, verbose_name=gettext_lazy("Singleton")
    )
    transport = models.CharField(
        max_length=16,
        choices=EmailTransport.choices,
        default=EmailTransport.ENVIRONMENT,
        verbose_name=gettext_lazy("Delivery transport"),
    )
    from_email = models.EmailField(
        blank=True,
        verbose_name=gettext_lazy("Sender e-mail address"),
        help_text=gettext_lazy("Address shown in the From header of outgoing notifications."),
    )
    from_name = models.CharField(
        max_length=120,
        blank=True,
        verbose_name=gettext_lazy("Sender display name"),
        help_text=gettext_lazy("Optional display name shown alongside the sender address."),
    )
    reply_to_email = models.EmailField(
        blank=True,
        verbose_name=gettext_lazy("Reply-to e-mail address"),
        help_text=gettext_lazy("Optional address that receives replies to notifications."),
    )
    timeout_seconds = models.PositiveSmallIntegerField(
        default=10,
        verbose_name=gettext_lazy("Timeout (seconds)"),
        help_text=gettext_lazy("Maximum time to wait for the mail server or API (1 to 60 seconds)."),
    )
    # SMTP settings
    smtp_host = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=gettext_lazy("SMTP host"),
        help_text=gettext_lazy("Hostname or IP address of the institutional SMTP relay."),
    )
    smtp_port = models.PositiveIntegerField(
        default=587,
        verbose_name=gettext_lazy("SMTP port"),
    )
    smtp_security = models.CharField(
        max_length=12,
        choices=EmailSmtpSecurity.choices,
        default=EmailSmtpSecurity.STARTTLS,
        verbose_name=gettext_lazy("SMTP encryption"),
    )
    smtp_username = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=gettext_lazy("SMTP username"),
    )
    smtp_password = EncryptedTextField(
        blank=True,
        verbose_name=gettext_lazy("SMTP password"),
    )
    # REST API settings
    api_provider = models.CharField(
        max_length=16,
        choices=EmailApiProvider.choices,
        default=EmailApiProvider.RESEND,
        blank=True,
        verbose_name=gettext_lazy("REST API provider"),
    )
    api_endpoint = models.URLField(
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("API endpoint URL"),
        help_text=gettext_lazy(
            "HTTPS endpoint used to send messages. Preset providers fill this automatically unless customized."
        ),
    )
    api_domain = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=gettext_lazy("Sending domain"),
        help_text=gettext_lazy("Required for Mailgun (e.g. mg.example.gov.br)."),
    )
    api_auth_type = models.CharField(
        max_length=12,
        choices=EmailApiAuthType.choices,
        default=EmailApiAuthType.BEARER,
        blank=True,
        verbose_name=gettext_lazy("Authentication method"),
    )
    api_auth_header = models.CharField(
        max_length=80,
        blank=True,
        default="X-API-Key",
        verbose_name=gettext_lazy("API key header name"),
    )
    api_username = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=gettext_lazy("API username"),
    )
    api_secret = EncryptedTextField(
        blank=True,
        verbose_name=gettext_lazy("API key / secret"),
    )
    api_extra_headers = models.JSONField(
        default=dict,
        blank=True,
        verbose_name=gettext_lazy("Extra HTTP headers"),
        help_text=gettext_lazy(
            "Optional JSON object of additional non-secret HTTP headers for generic APIs."
        ),
    )
    # Last verification status
    last_tested_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Last tested at"))
    last_test_ok = models.BooleanField(
        null=True, blank=True, verbose_name=gettext_lazy("Last test succeeded")
    )
    last_test_error = models.TextField(blank=True, verbose_name=gettext_lazy("Last test error"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=gettext_lazy("Updated at"))
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=gettext_lazy("Updated by"),
    )

    class Meta:
        verbose_name = gettext_lazy("E-mail service configuration")
        verbose_name_plural = gettext_lazy("E-mail service configurations")
        constraints = [
            models.CheckConstraint(condition=Q(singleton=1), name="email_service_configuration_singleton")
        ]

    def __str__(self) -> str:
        if self.transport == EmailTransport.REST_API and self.api_provider:
            return f"{self.get_transport_display()} · {self.get_api_provider_display()}"
        return str(self.get_transport_display())

    @classmethod
    def load(cls, *, for_update=False) -> EmailServiceConfiguration:
        rows = cls.objects.all()
        if for_update:
            # Serialize first creation as well as edits, in audit-before-row lock order.
            AuditEvent.lock_trail()
            rows = rows.select_for_update()
        return rows.filter(singleton=1).first() or cls(singleton=1)

    @staticmethod
    def default_endpoint(provider, domain):
        if provider == EmailApiProvider.MAILGUN and not domain:
            return ""
        return EMAIL_API_DEFAULT_ENDPOINTS.get(provider, "").format(domain=domain)

    def prepare_update(self, values):
        """Resolve explicit inputs before ModelForm or DRF assigns them to this instance."""
        self._submitted_secrets = {
            field: values[field] for field in ("smtp_password", "api_secret") if values.get(field)
        }
        provider = values.get("api_provider", self.api_provider)
        domain = values.get("api_domain", self.api_domain)
        self._confirmed_endpoint = values.get("api_endpoint")
        if provider != self.api_provider and "api_endpoint" not in values and self.api_endpoint:
            if self.api_endpoint != self.default_endpoint(self.api_provider, self.api_domain):
                raise ValidationError(
                    {"api_endpoint": gettext("Confirm the endpoint when changing provider.")}
                )
            values["api_endpoint"] = ""
        if values.get("api_endpoint") == self.default_endpoint(provider, domain):
            values["api_endpoint"] = ""
        if values.pop("clear_smtp_password", False):
            values["smtp_password"] = ""
        elif not values.get("smtp_password"):
            values["smtp_password"] = self.smtp_password
        if (
            provider == EmailApiProvider.GENERIC
            and values.get("api_auth_type", self.api_auth_type) == EmailApiAuthType.NONE
        ):
            values["api_secret"] = ""
        elif not values.get("api_secret"):
            values["api_secret"] = self.api_secret
        self.validate_secret_changes(self, values)

    def validate_secret_changes(self, previous, values):
        policies = (
            (
                "smtp_password",
                ("smtp_host", "smtp_port", "smtp_security", "smtp_username"),
                gettext("Retype this secret when changing the SMTP server or security policy."),
            ),
            (
                "api_secret",
                (
                    "api_provider",
                    "api_endpoint",
                    "api_domain",
                    "api_auth_type",
                    "api_auth_header",
                    "api_username",
                ),
                gettext(
                    "Retype this secret when changing the API provider, endpoint or authentication policy."
                ),
            ),
        )
        for secret, destination, message in policies:
            retained = values.get(secret, getattr(self, secret))
            if (
                retained
                and retained == getattr(previous, secret)
                and retained != getattr(self, "_submitted_secrets", {}).get(secret)
            ):
                if any(
                    values.get(field, getattr(self, field)) != getattr(previous, field)
                    for field in destination
                ):
                    raise ValidationError({secret: message})

    @property
    def effective_from_email(self) -> str:
        return (self.from_email or "").strip() or settings.DEFAULT_FROM_EMAIL

    @property
    def effective_api_endpoint(self) -> str:
        endpoint = (self.api_endpoint or "").strip()
        if endpoint:
            return endpoint
        return self.default_endpoint(self.api_provider, self.api_domain)

    @property
    def summary_label(self) -> str:
        if self.transport == EmailTransport.REST_API and self.api_provider:
            return f"{self.get_transport_display()} · {self.get_api_provider_display()}"
        return str(self.get_transport_display())

    def smtp_policy_errors(self) -> dict[str, str]:
        errors = {}
        if not self.smtp_port or not 1 <= int(self.smtp_port) <= 65535:
            errors["smtp_port"] = gettext("SMTP port must be between 1 and 65535.")
        elif not settings.SMTP_ALLOW_ARBITRARY_PORTS and int(self.smtp_port) not in {25, 465, 587, 2525}:
            errors["smtp_port"] = gettext("SMTP port must be a standard mail port (25, 465, 587, or 2525).")
        if self.smtp_security not in EmailSmtpSecurity.values:
            errors["smtp_security"] = gettext("Select a valid SMTP security mode.")
        elif not settings.DEBUG and self.smtp_security == EmailSmtpSecurity.NONE:
            if not settings.EMAIL_ALLOW_INSECURE_SMTP:
                errors["smtp_security"] = gettext("Unencrypted SMTP cannot be used in production.")
        return errors

    def clean(self) -> None:
        from core.outbound import normalized_origin

        errors: dict[str, list[str] | str] = {}
        if self.singleton != 1:
            raise ValidationError(gettext("The e-mail service configuration must be global and unique."))

        for field_name in (
            "from_email",
            "from_name",
            "reply_to_email",
            "smtp_host",
            "smtp_username",
            "api_endpoint",
            "api_domain",
            "api_auth_header",
            "api_username",
        ):
            value = getattr(self, field_name, "") or ""
            if any(ch in value for ch in ("\r", "\n", "\x00")):
                errors[field_name] = gettext("Control characters and line breaks are not allowed.")

        if not self.timeout_seconds or not 1 <= int(self.timeout_seconds) <= 60:
            errors["timeout_seconds"] = gettext("Timeout must be between 1 and 60 seconds.")

        self.smtp_host = (self.smtp_host or "").strip()
        self.api_domain = (self.api_domain or "").strip()
        self.api_endpoint = (self.api_endpoint or "").strip()
        self.api_auth_header = (self.api_auth_header or "").strip()

        if self.transport == EmailTransport.SMTP:
            if not self.from_email:
                errors["from_email"] = gettext("Enter a sender e-mail address.")
            if not self.smtp_host:
                errors["smtp_host"] = gettext("Enter the SMTP host.")
            elif (
                any(ch.isspace() for ch in self.smtp_host) or "://" in self.smtp_host or "/" in self.smtp_host
            ):
                errors["smtp_host"] = gettext("Enter a hostname or IP address without scheme or path.")
            elif not settings.DEBUG and self.smtp_host.lower() in {"localhost", "127.0.0.1", "::1"}:
                errors["smtp_host"] = gettext(
                    "SMTP host must point to an external mail relay, not localhost, in production."
                )
            else:
                smtp_allowed_hosts = {
                    host.strip().lower()
                    for host in getattr(settings, "SMTP_ALLOWED_HOSTS", set())
                    if host and host.strip()
                }
                if smtp_allowed_hosts and self.smtp_host.lower() not in smtp_allowed_hosts:
                    errors["smtp_host"] = gettext("SMTP host is not approved for this deployment.")
            errors.update(self.smtp_policy_errors())

        elif self.transport == EmailTransport.REST_API:
            if not self.from_email:
                errors["from_email"] = gettext("Enter a sender e-mail address.")
            if self.api_provider not in EmailApiProvider.values:
                errors["api_provider"] = gettext("Select a valid REST API provider.")
            else:
                if self.api_provider == EmailApiProvider.MAILGUN and not self.api_endpoint:
                    if not self.api_domain:
                        errors["api_domain"] = gettext("Enter the Mailgun sending domain.")
                    elif not _DOMAIN_NAME_RE.fullmatch(self.api_domain) or ".." in self.api_domain:
                        errors["api_domain"] = gettext("Enter a valid domain name.")

                if self.api_domain and (
                    not _DOMAIN_NAME_RE.fullmatch(self.api_domain) or ".." in self.api_domain
                ):
                    errors["api_domain"] = gettext("Enter a valid domain name.")

                endpoint = self.effective_api_endpoint
                if not endpoint:
                    errors["api_endpoint"] = gettext("Enter the HTTPS API endpoint URL.")
                else:
                    try:
                        origin = normalized_origin(endpoint)
                    except ValidationError as exc:
                        errors["api_endpoint"] = "; ".join(exc.messages)
                    else:
                        allowed_cfg = getattr(settings, "EMAIL_API_ALLOWED_ORIGINS", set())
                        private_cfg = getattr(settings, "EMAIL_API_ALLOWED_PRIVATE_ORIGINS", set())
                        if self.api_provider == EmailApiProvider.GENERIC and not (allowed_cfg or private_cfg):
                            if not settings.DEBUG:
                                errors["api_endpoint"] = gettext(
                                    "Generic e-mail API endpoints require EMAIL_API_ALLOWED_ORIGINS "
                                    "or EMAIL_API_ALLOWED_PRIVATE_ORIGINS in production."
                                )
                        elif allowed_cfg or private_cfg:
                            approved = {normalized_origin(v) for v in allowed_cfg | private_cfg}
                            if origin not in approved:
                                errors["api_endpoint"] = gettext(
                                    "The HTTPS origin of this e-mail API is not in the approved list."
                                )

                if self.api_provider == EmailApiProvider.GENERIC:
                    if self.api_auth_type not in EmailApiAuthType.values:
                        errors["api_auth_type"] = gettext("Select a valid authentication method.")
                    elif self.api_auth_type == EmailApiAuthType.BEARER and not self.api_secret:
                        errors["api_secret"] = gettext("Enter the API bearer token.")
                    elif self.api_auth_type == EmailApiAuthType.HEADER:
                        if (
                            not self.api_auth_header
                            or not _HEADER_NAME_RE.fullmatch(self.api_auth_header)
                            or self.api_auth_header.lower() in _FORBIDDEN_AUTH_HEADERS
                        ):
                            errors["api_auth_header"] = gettext("Enter a valid HTTP header name.")
                        if not self.api_secret:
                            errors["api_secret"] = gettext("Enter the API key value.")
                    elif self.api_auth_type == EmailApiAuthType.BASIC:
                        if not self.api_username:
                            errors["api_username"] = gettext("Enter the API username.")
                        if not self.api_secret:
                            errors["api_secret"] = gettext("Enter the API password or secret.")
                else:
                    if not self.api_secret:
                        errors["api_secret"] = gettext("Enter the provider API key.")

                if self.api_extra_headers is None:
                    self.api_extra_headers = {}
                if not isinstance(self.api_extra_headers, dict):
                    errors["api_extra_headers"] = gettext("Extra headers must be a JSON object.")
                elif len(self.api_extra_headers) > 20:
                    errors["api_extra_headers"] = gettext("Specify at most 20 extra headers.")
                else:
                    for header_name, header_val in self.api_extra_headers.items():
                        if (
                            not isinstance(header_name, str)
                            or not _HEADER_NAME_RE.fullmatch(header_name)
                            or header_name.lower() in _FORBIDDEN_CUSTOM_HEADERS
                        ):
                            errors["api_extra_headers"] = gettext(
                                "Header “{name}” is invalid or reserved."
                            ).format(name=header_name)
                            break
                        if not isinstance(header_val, str) or any(
                            ch in header_val for ch in ("\r", "\n", "\x00")
                        ):
                            errors["api_extra_headers"] = gettext(
                                "Header values must be single-line strings."
                            )
                            break

        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        self.singleton = 1
        previous = self.load(for_update=True)
        if self.updated_at != previous.updated_at:
            raise ValidationError(gettext("The e-mail configuration changed. Reload the page and try again."))
        fields = kwargs.get("update_fields")
        if fields is not None:
            # Validate the configuration that will actually reach the database.
            for field in self._meta.concrete_fields:
                if field.name not in fields:
                    setattr(self, field.attname, getattr(previous, field.attname))
            self._submitted_secrets = {
                key: value for key, value in getattr(self, "_submitted_secrets", {}).items() if key in fields
            }
        if (
            self.api_provider != previous.api_provider
            and previous.api_endpoint
            and self.api_endpoint == previous.api_endpoint
        ):
            if previous.api_endpoint == self.default_endpoint(previous.api_provider, previous.api_domain):
                self.api_endpoint = ""
                if fields is not None:
                    fields = {*fields, "api_endpoint"}
            elif getattr(self, "_confirmed_endpoint", None) != self.api_endpoint:
                raise ValidationError(
                    {"api_endpoint": gettext("Confirm the endpoint when changing provider.")}
                )
        self._confirmed_endpoint = None
        self.full_clean()
        self.validate_secret_changes(previous, {})
        self._submitted_secrets = {}
        diagnostics = ("last_tested_at", "last_test_ok", "last_test_error")
        changed = any(
            getattr(self, field.attname) != getattr(previous, field.attname)
            for field in self._meta.concrete_fields
            if field.name not in (*diagnostics, "updated_at", "updated_by")
        )
        for field in diagnostics:
            value = self._meta.get_field(field).get_default() if changed else getattr(previous, field)
            setattr(self, field, value)
        if fields is not None:
            kwargs["update_fields"] = {*fields, *diagnostics, "updated_at"}
        super().save(*args, **kwargs)
