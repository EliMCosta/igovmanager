from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from weasyprint import HTML

from compliance.models import (
    AssessmentState,
    BaselineDirectControl,
    BaselineRevision,
    CatalogImportStatus,
    ComplianceFinding,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceArtifactDirection,
    EvidenceArtifact,
    ExecutionMode,
    FindingActionStatus,
    FindingDeadlineKind,
    FindingSeverity,
    ProgramControl,
    ReportFormat,
    ResponsibilityKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    TestResult,
)
from compliance.services.catalog import (
    confirm_catalog_import,
    create_catalog_import,
    parse_scf_csv,
    stage_catalog_import,
)
from compliance.services.diligences import (
    close_diligence,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.evidence import create_action_evidence, create_evidence
from compliance.services.findings import (
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.programs import activate_baseline, rebuild_baseline_controls
from compliance.services.reports import generate_report
from compliance.services.workflow import (
    approve_assessment,
    decide_exception,
    return_assessment,
    start_campaign,
    submit_assessment,
)
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    Capability,
    CapabilityCode,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from core.permissions import action_capability_candidates
from governance.models import (
    AcceptanceRecommendation,
    Application,
    ChangeAssessment,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    ContractPhase,
    ContractRenewalDecision,
    ContractStatus,
    Criticality,
    DecisionStatus,
    ExerciseOutcome,
    ExportFormat,
    ExportRequest,
    FinancialEntry,
    FinancialEntryType,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceRiskControl,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalPage,
    InstitutionalTheme,
    InstrumentType,
    ITProcess,
    Lifecycle,
    MeasurementState,
    ObjectiveStatus,
    ObligationStatus,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionUpdate,
    PlanningBudgetExecution,
    PlanningBudgetItem,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecisionOutcome,
    PlanningFoundationRevision,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningImprovement,
    PlanningIndicatorCommitment,
    PlanningManagementReview,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskResponse,
    PlanningRiskUpdate,
    PlanningScope,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningTeamRole,
    PlanningTemplate,
    PlanningVisibility,
    Product,
    Publication,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
    TopologyEdge,
)
from governance.services.exports import generate_export
from governance.services.guiding_documents import (
    approve_revision,
    return_revision,
    save_revision_source,
    submit_revision,
)
from governance.services.imports import confirm_import, stage_csv
from governance.services.oversight import (
    approve_continuity_plan,
    approve_contract_review,
    approve_measurement,
    approve_supplier_evaluation,
    assess_change,
    complete_continuity_exercise,
    decide_change,
    return_change,
    return_continuity_plan,
    return_contract_review,
    return_measurement,
    return_supplier_evaluation,
    submit_continuity_plan,
    submit_contract_review,
    submit_measurement,
    submit_supplier_evaluation,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    open_need_campaign,
    score_need,
    set_planning_indicator_measurement,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    triage_need,
)
from governance.services.planning_solutions import execution_scope_snapshot
from governance.services.publication import (
    approve,
    prepare_draft,
    submit_for_review,
)
from governance.services.publication import (
    return_for_revision as return_publication,
)
from integrations.glpi import client_for, close_client
from integrations.jobs import process_webhook, sync_connection
from integrations.models import (
    ExternalEntityType,
    ExternalMapping,
    GLPIConnection,
    SyncState,
    WebhookEvent,
    WebhookState,
)
from tests.support.acceptance import GLPI_CONNECTION_NAME as GLPI_CONNECTION_NAME
from tests.support.acceptance import require_acceptance_mode as require_acceptance_mode
from tests.support.contract_integrity import month_period
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.flows import save_template
from work.models import (
    BacklogItem,
    PlanningActionProjectLink,
    Project,
    Sprint,
    Task,
    TaskOrigin,
    TaskPoolPolicy,
)
from work.project_models import TaskDependency
from work.project_services import create_baseline, save_dependency, save_resource
from work.scheduling import SchedulePreviewRequired
from work.scrum_services import save_scrum, scrum_action
from work.services import (
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    configure_pool_policy,
    create_project,
    create_task,
    follow_task,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_task,
)

DATASET_VERSION = "2026.2-realistic-v13"
DATASET_ACTION = "ACCEPTANCE_SYNTHETIC_DATA_LOADED"
DATASET_OBJECT_ID = "local-realistic"
SEED_OPERATOR_USERNAME = "acceptance.seed"
SEED_OPERATOR_ROLE = "ACCEPTANCE_SEED_OPERATOR"
CURRENT_PLANNING_CODE = "ACE-PLAN-2026"
EXPECTED_SCF_SHA256 = "66516e01145554bbb1a6cf598a6bdd5ca428c6b20516515fcf253fdf239c5ef1"
EXPECTED_SCF_VERSION = "2026.2"
EXPECTED_SCF_SUMMARY = {
    "controls": 1534,
    "domains": 34,
    "external_sources": 252,
    "external_mappings": 69791,
    "profile_mappings": 2828,
    "risk_mappings": 44354,
    "threat_mappings": 33922,
    "erl_mappings": 796,
}


# Smoke scenarios defined from the backlog; the reference is not read or imported.
# Local cadence represents operational monitoring, not SCF catalog review.
SMOKE_CONTROLS = {
    "TPM-08": (
        "Third-party service review",
        ControlCadence.QUARTERLY,
        "Cloud Service Control SOP: monitor supplier SLA, service reports, and outstanding issues.",
        "Supplier report, SLA, service report, and colocation checklist; KRI: SLA breaches.",
    ),
    "TPM-05": (
        "Third-party contractual requirements",
        ControlCadence.ANNUAL,
        "Business Contract Alignment SOP: review the contract, SLA, and responsibility matrix at procurement and change.",
        "Approved contract, SLA, and RACI; KRI: outstanding supplier contractual issues.",
    ),
    "PES-07.3": (
        "Emergency power",
        ControlCadence.MONTHLY,
        "Periodic Datacenter Monitoring and Power Supply Incident SOPs: monitor alarms daily and test UPS/generator.",
        "Datacenter checklist, UPS/generator tests, and maintenance calendar; KRI: overdue maintenance.",
    ),
    "IAC-19": (
        "Credential sharing",
        ControlCadence.QUARTERLY,
        "IT Asset Key and Password Management SOP: review custody in Passbolt and rotate compromised credentials.",
        "Key/certificate inventory and Passbolt permissions; KRI: secrets without owners or reviews.",
    ),
    "IAC-16": (
        "Privileged account management",
        ControlCadence.QUARTERLY,
        "Privileged Access Management SOP: review accounts, MFA, and PAM/SIEM logs; revoke unauthorized access.",
        "Account inventory with MFA and quarterly PAM report; KRI: percentage of privileged accounts reviewed.",
    ),
    "IAC-21": (
        "Least privilege",
        ControlCadence.QUARTERLY,
        "Asset Access Management and Audit SOP: review least privilege and justify GIA/AD permissions.",
        "GIA/AD export with users, profiles, status, and approvals; KRI: percentage of access reviewed.",
    ),
    "IAC-20": (
        "Access control enforcement",
        ControlCadence.QUARTERLY,
        "Asset Access Management and Audit SOP: test file and NFS permissions and remove unauthorized access.",
        "Permission matrix, access tests, and SIEM logs; KRI: overdue revocations.",
    ),
    "VPM-01": (
        "Vulnerability and patch program",
        ControlCadence.MONTHLY,
        "Vulnerability Management and System Update Plan SOPs: prioritize critical findings and apply patches with backups and tests.",
        "OpenVAS/QRadar summary and tested GLPI remediation tickets; KRIs: critical findings past SLA and MTTR.",
    ),
    "VPM-06": (
        "Vulnerability scanning",
        ControlCadence.MONTHLY,
        "Vulnerability Management SOP: scan systems, hardware, and firmware and track remediation.",
        "OpenVAS report and Zabbix/firewall dashboard; KRIs: critical findings past SLA and availability.",
    ),
    "TDA-06": (
        "Secure software development",
        ControlCadence.ON_DEMAND,
        "Software Project Cybersecurity Review SOP: review requirements and architecture and validate SAST/DAST/pentests before release.",
        "Security assessment, SAST/DAST/pentest, and acceptance sign-off; KRI: approved releases and critical production findings.",
    ),
}
INSTITUTIONAL_CONTROL_CODES = ("TPM-08", "TPM-05", "PES-07.3", "IAC-19")


def _save_reviewed_dependency(**kwargs):
    try:
        return save_dependency(**kwargs)
    except SchedulePreviewRequired as exc:
        return save_dependency(**kwargs, preview_token=exc.preview["token"])


def _smoke_controls(release):
    controls = {control.code: control for control in release.controls.filter(code__in=SMOKE_CONTROLS)}
    missing = SMOKE_CONTROLS.keys() - controls.keys()
    if missing:
        raise CommandError(f"Smoke-test controls missing from the SCF catalog: {', '.join(sorted(missing))}.")
    return controls


@dataclass(slots=True)
class SyntheticContext:
    today: date
    now: object
    units: dict[str, OrganizationUnit]
    users: dict[str, object]
    release: SCFCatalogRelease
    references: dict[tuple[str, str], ReferenceValue]
    services: dict[str, Service | Application | ConfigurationItem]
    processes: dict[str, ITProcess]
    suppliers: dict[str, Supplier]
    contracts: dict[str, Contract]
    product: Product | None = None
    risk: GovernanceRisk | None = None
    guiding_document: GuidingDocument | None = None
    institutional_plan_revision: GuidingDocumentRevision | None = None
    institutional_objective_version: InstitutionalObjectiveVersion | None = None
    indicator: PerformanceIndicator | None = None
    campaign: object | None = None
    planning_cycle: PlanningCycle | None = None
    planning_plan: ICTPlan | None = None

    @property
    def planning_start(self) -> date:
        return (self.today - timedelta(days=180)).replace(day=1)


def _checked(model, **values):
    item = model(**values)
    item.save()
    item.full_clean()
    return item


def _cnpj(root: str) -> str:
    digits = [int(value) for value in root]
    if len(digits) != 12:
        raise ValueError("The CNPJ base must contain 12 digits.")
    for weights in (
        (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
        (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
    ):
        remainder = sum(value * weight for value, weight in zip(digits, weights, strict=True)) % 11
        digits.append(0 if remainder < 2 else 11 - remainder)
    return "".join(str(value) for value in digits)


def _pdf_upload(name: str, *, title: str, content: str) -> SimpleUploadedFile:
    document = HTML(
        string=(
            '<html lang="en"><meta charset="utf-8">'
            "<style>@page { size: A4; margin: 25mm; } "
            "body { font-family: sans-serif; line-height: 1.5; }</style>"
            f"<h1>{escape(title)}</h1><p>Demonstration Public Organization</p>"
            f"<p>{escape(content)}</p>"
            "<footer>Acceptance demonstration document — no official validity.</footer></html>"
        )
    ).write_pdf()
    return SimpleUploadedFile(name, document, content_type="application/pdf")


def _text_upload(name: str, content: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/plain")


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


def _seed_references() -> dict[tuple[str, str], ReferenceValue]:
    definitions = {
        (ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL"): "Digital services",
        (ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO"): "Operations and support",
        (ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO"): "Citizen services",
        (ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM"): "Cloud computing",
        (ReferenceValueKind.RISK_CATEGORY, "CIBER"): "Cybersecurity",
        (ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE"): "ICT service continuity",
        (ReferenceValueKind.CHANGE_TYPE, "NORMAL"): "Normal change",
        (ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL"): "Percentage",
        (ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP"): "High availability",
        (ReferenceValueKind.EXERCISE_TYPE, "MESA"): "Tabletop exercise",
    }
    result = {}
    for (kind, code), label in definitions.items():
        value, _ = ReferenceValue.objects.update_or_create(
            kind=kind,
            code=code,
            defaults={
                "label": label,
                "description": "Synthetic acceptance environment value.",
                "sort_order": 10,
                "active": True,
            },
        )
        result[(kind, code)] = value
    return result


def _seed_portfolio(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    diego = context.users["diego.arquiteto"]
    category = context.references[(ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL")]
    capability = context.references[(ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO")]
    process_category = context.references[(ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO")]
    # Stable seed keys form stored slugs; retain their historical spellings.
    service_definitions = (
        (
            "cidadao",
            "Citizen Service Portal",
            ServiceType.BUSINESS,
            Criticality.CRITICAL,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "integracao",
            "Integration Bus",
            ServiceType.TECHNICAL,
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            8,
            2,
        ),
        (
            "protocolo",
            "Digital Protocol Application",
            "APPLICATION",
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "cluster",
            "Application Cluster",
            "COMPONENT",
            Criticality.HIGH,
            Lifecycle.RETIRING,
            4,
            1,
        ),
    )
    for key, name, service_type, criticality, lifecycle, rto, rpo in service_definitions:
        model = {"APPLICATION": Application, "COMPONENT": ConfigurationItem}.get(service_type, Service)
        context.services[key] = _checked(
            model,
            name=name,
            slug=f"ace-{key}",
            **({"service_type": service_type} if model is Service else {}),
            description=f"Realistic synthetic scenario for {name.lower()}.",
            unit=tic,
            owner=diego,
            category=category,
            business_capability=capability,
            criticality=criticality,
            lifecycle=lifecycle,
            audience="Citizens, staff, and administrative units",
            request_instructions="Request through the institutional catalog and track the protocol.",
            request_url="https://servicos.example.invalid/solicitar",
            service_hours="24x7, with assisted support during business hours",
            availability_target=Decimal("99.90"),
            rto_hours=rto,
            rpo_hours=rpo,
            support_contact="central.tic@govtic.local",
        )
    context.product = _checked(
        Product,
        name="Digital Services Portal",
        description="Institutional product for digital services.",
        purpose="Simplify citizen requests and tracking.",
        expected_results="Reduce response time and increase digital service adoption.",
        audience="Citizens and staff",
        unit=tic,
        owner=context.users["katia.tic"],
        lifecycle=Lifecycle.ACTIVE,
    )
    product_role, _ = AccessRole.objects.get_or_create(
        code="ACE-PROD", defaults={"name": "Demonstration product management"}
    )
    product_role.capabilities.set(Capability.objects.filter(code__startswith="portfolio.products."))
    for user in (diego, context.users["katia.tic"], context.users[SEED_OPERATOR_USERNAME]):
        RoleAssignment.objects.get_or_create(user=user, role=product_role, unit=tic)
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.product.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.product.topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    parent = _checked(
        ITProcess,
        code="ACE-OPS",
        name="Manage ICT Operations",
        slug="ace-gerenciar-operacoes-tic",
        description="End-to-end digital service operations process.",
        purpose="Ensure availability, capacity, and event handling.",
        category=process_category,
        unit=tic,
        owner=diego,
        criticality=Criticality.CRITICAL,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Events, incidents, requests, and approved changes",
        outputs="Restored services, auditable records, and improvements",
        document_url="https://processos.example.invalid/ace-ops",
        last_review=context.today - timedelta(days=400),
        next_review=context.today - timedelta(days=35),
        rto_hours=4,
        rpo_hours=1,
    )
    child = _checked(
        ITProcess,
        code="ACE-OPS-MON",
        name="Monitor Services and Components",
        slug="ace-monitorar-servicos-componentes",
        description="Availability and performance monitoring.",
        purpose="Detect degradation before it affects users.",
        category=process_category,
        unit=tic,
        owner=diego,
        parent=parent,
        criticality=Criticality.HIGH,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Telemetry and alerts",
        outputs="Qualified events and escalations",
        next_review=context.today + timedelta(days=90),
        rto_hours=2,
        rpo_hours=1,
    )
    context.processes.update(parent=parent, monitoring=child)
    TopologyEdge.objects.create(
        source=parent.topology_node,
        target=context.services["cidadao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="The process governs business service operations.",
    )
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    TopologyEdge.objects.create(
        source=context.services["protocolo"].topology_node,
        target=context.services["integracao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.services["integracao"].topology_node,
        target=context.services["cluster"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )


def _seed_contracts(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    supplier_category = context.references[(ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM")]
    supplier_definitions = (
        ("cloud", "[ACE] Public Cloud S.A.", "Public Cloud", "123456780001", SupplierStatus.ACTIVE),
        (
            "support",
            "[ACE] Digital Support Ltd.",
            "Digital Support",
            "223456780001",
            SupplierStatus.ACTIVE,
        ),
        (
            "conflict",
            "[ACE] Supplier pending reconciliation",
            "External Reconciliation",
            "323456780001",
            SupplierStatus.BLOCKED,
        ),
    )
    for key, legal_name, trade_name, root, status in supplier_definitions:
        context.suppliers[key] = _checked(
            Supplier,
            legal_name=legal_name,
            trade_name=trade_name,
            tax_id=_cnpj(root),
            tax_country="BR",
            status=status,
            category=supplier_category,
            service_contact=f"atendimento.{key}@example.invalid",
            escalation_contact=f"gestao.{key}@example.invalid",
            notes="Synthetic record for navigation and integration reconciliation.",
        )
    start = date(context.today.year - 1, 1, 1)
    end = date(context.today.year + 1, 1, 1)
    definitions = (
        (
            "normal",
            "ACE-001",
            context.suppliers["cloud"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("2400000.00"),
            start,
            end,
        ),
        (
            "renewing",
            "ACE-002",
            context.suppliers["support"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("780000.00"),
            start,
            context.today + timedelta(days=75),
        ),
        (
            "conflict",
            "ACE-003",
            context.suppliers["conflict"],
            ContractStatus.NORMAL,
            ContractPhase.EXECUTION,
            Decimal("350000.00"),
            start,
            context.today + timedelta(days=40),
        ),
        (
            "closed",
            "ACE-004",
            context.suppliers["cloud"],
            ContractStatus.CLOSED,
            ContractPhase.CLOSED,
            Decimal("180000.00"),
            date(context.today.year - 2, 1, 1),
            date(context.today.year - 1, 1, 1),
        ),
    )
    for key, number, supplier, status, phase, value, begins, finishes in definitions:
        renewing = key in {"renewing", "conflict"}
        contract = _checked(
            Contract,
            number=number,
            year=(begins - timedelta(days=15)).year,
            object=f"{number}: continuous ICT service provision for the acceptance scenario.",
            supplier=supplier,
            unit=tic,
            status=status,
            phase=phase,
            procurement_process=f"SEI-ACE-CONTRATACAO-{number}",
            payment_process=f"SEI-ACE-PAGAMENTO-{number}",
            document_url=f"https://sei.example.invalid/{number.lower()}",
            renewal_decision=ContractRenewalDecision.RENEW if renewing else ContractRenewalDecision.UNDECIDED,
            renewal_started_at=context.today - timedelta(days=20) if renewing else None,
            active=status != ContractStatus.CLOSED,
            notes="Entirely synthetic contract intended only for testing.",
        )
        _checked(
            ContractInstrument,
            contract=contract,
            instrument_type=InstrumentType.ORIGINAL,
            sequence=0,
            identifier=f"ORIGINAL-{number}",
            start_date=begins,
            end_date=finishes,
            value=value,
            signed_at=begins - timedelta(days=15),
            document_url=f"https://sei.example.invalid/{number.lower()}/instrumento",
        )
        context.contracts[key] = Contract.objects.get(pk=contract.pk)
    for contract in context.contracts.values():
        ContractAssignment.objects.create(
            contract=contract,
            role=ContractAssignmentRole.MANAGER,
            name="Elena Contratos",
            registration="ACE-1005",
            user=elena,
        )
        ContractAssignment.objects.create(
            contract=contract,
            role=ContractAssignmentRole.INSPECTOR,
            name="João Multifuncão",
            registration="ACE-1010",
            user=joao,
        )
    normal = context.contracts["normal"]
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.COMMITMENT,
        reference="ACE-NE-001",
        occurred_on=context.today - timedelta(days=120),
        amount=Decimal("1200000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        notes="Initial synthetic financial commitment.",
    )
    FinancialEntry.objects.create(
        contract=normal,
        entry_type=FinancialEntryType.PAYMENT,
        reference="ACE-OB-001",
        occurred_on=context.today - timedelta(days=30),
        amount=Decimal("100000.00"),
        fiscal_year=context.today.year,
        process_reference="SEI-ACE-FIN-001",
        notes="Synthetic monthly payment.",
    )
    # Recurrence is keyed by the built-in codes (ContractObligation.RECURRENCE_MONTHS).
    frequency = ReferenceValue.objects.get(kind=ReferenceValueKind.OBLIGATION_FREQUENCY, code="MONTHLY")
    # Earlier loads created a duplicate "Monthly" under a local code that never recurred.
    legacy = ReferenceValue.objects.filter(kind=ReferenceValueKind.OBLIGATION_FREQUENCY, code="MENSAL")
    ContractObligation.objects.filter(frequency__in=legacy).update(frequency=frequency)
    legacy.update(active=False)
    ContractObligation.objects.create(
        contract=normal,
        title="Monthly availability report",
        description="Provide calculations and outages for the period.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=12),
        status=ObligationStatus.PENDING,
        penalty_terms="Progressive deduction based on unavailability.",
    )
    ContractObligation.objects.create(
        contract=normal,
        title="Vulnerability remediation plan",
        description="Address critical findings within the contractual deadline.",
        owner=elena,
        frequency=frequency,
        due_date=context.today - timedelta(days=5),
        status=ObligationStatus.NONCOMPLIANT,
        notes="Missed deadline to demonstrate the tracking workflow.",
    )
    TopologyEdge.objects.create(
        source=context.services["cluster"].topology_node,
        target=normal.topology_node,
        relation=RelationKind.SUPPORTED_BY,
    )
    TopologyEdge.objects.create(
        source=normal.topology_node,
        target=context.suppliers["cloud"].topology_node,
        relation=RelationKind.PROVIDED_BY,
    )


def _seed_governance(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    GovernanceSettings.objects.update_or_create(
        singleton=1,
        defaults={
            "organization_name": "Demonstration Public Organization",
            "institutional_description": "Complete synthetic environment for GovTIC acceptance tests.",
            "start_renewal_days": 180,
            "urgent_renewal_days": 120,
            "alert_days": [180, 120, 90, 60, 30],
        },
    )
    body = _checked(
        GovernanceBody,
        code="CGTIC-ACE",
        name="ICT Governance Committee — Acceptance",
        unit=None,
        mandate="Prioritize investments, oversee risks, and approve ICT guidelines.",
        chair=bruno,
        active=True,
    )
    body.members.add(bruno, diego, admin, elena)
    GovernanceDecision.objects.create(
        reference="CGTIC-ACE-2026-01",
        title="Prioritize service portal recovery",
        unit=tic,
        decision_body=body,
        decided_on=context.today - timedelta(days=60),
        decision="Execute the resilience plan and monitor deliveries monthly.",
        rationale="The service supports critical citizen journeys.",
        owner=bruno,
        due_date=context.today - timedelta(days=10),
        status=DecisionStatus.IN_PROGRESS,
        evidence_url="https://sei.example.invalid/decisoes/ace-01",
    )
    risk_category = context.references[(ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE")]
    context.risk = _checked(
        GovernanceRisk,
        code="ACE-RISK-01",
        title="Prolonged digital portal outage",
        description="Datacenter power failures or third-party service failures may interrupt the digital portal.",
        category=risk_category,
        unit=tic,
        owner=bruno,
        probability=4,
        impact=5,
        residual_probability=3,
        residual_impact=4,
        response=RiskResponse.MITIGATE,
        treatment_plan="Review third-party SLAs and responsibilities (TPM-08/TPM-05), test UPS/generator, and maintain datacenter inspections (PES-07.3).",
        due_date=context.today - timedelta(days=15),
        next_review=context.today + timedelta(days=30),
        status=RiskStatus.OPEN,
    )
    context.risk.services.add(context.services["cidadao"])
    context.risk.processes.add(context.processes["parent"])
    context.risk.contracts.add(context.contracts["normal"])

    controls = _smoke_controls(context.release)
    instrument = _checked(
        GuidingDocument,
        code="POL-SEG-ACE-01",
        kind=GuidingDocumentKind.POLICY,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = _checked(
        GuidingDocumentRevision,
        document=instrument,
        revision=1,
        title="Digital Security and Resilience Policy",
        summary="Define responsibilities and minimum protection and continuity requirements.",
        issuer="ICT Governance Committee",
        reference="RES-CGTIC-ACE-01",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=context.today - timedelta(days=45),
        effective_from=context.today - timedelta(days=30),
        next_review=context.today + timedelta(days=335),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pol-seg-ace-01",
        created_by=bruno,
    )
    save_revision_source(revision, url=revision.url)
    revision.controls.set(controls.values())
    submit_revision(revision, bruno, admin)
    approve_revision(revision, admin)
    context.guiding_document = instrument

    institutional_plan = _checked(
        GuidingDocument,
        code="PEI-ACE-2026-2029",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        unit=None,
        owner=bruno,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    institutional_revision = _checked(
        GuidingDocumentRevision,
        document=institutional_plan,
        revision=1,
        title="Institutional Strategic Plan 2026–2029",
        summary="Guide institutional outcomes supported by ICT.",
        mission="Provide solutions that develop the organization efficiently and transparently.",
        vision="Lead results-oriented digital public management.",
        values="Integrity\nInnovation\nTransparency\nEfficiency\n",
        issuer="Senior management",
        reference="PEI-ACE-2026-2029",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=context.planning_start - timedelta(days=100),
        effective_from=context.planning_start - timedelta(days=90),
        effective_to=context.today + timedelta(days=4 * 365),
        next_review=context.today + timedelta(days=335),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pei-ace-2026-2029",
        created_by=bruno,
    )
    save_revision_source(institutional_revision, url=institutional_revision.url)
    society_theme = _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="SOCIEDADE",
        title="Society and institutional outcomes",
        description="Outcomes for the society served.",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        InstitutionalTheme,
        document_revision=institutional_revision,
        code="PESSOAS-TI",
        title="People, innovation, and technology",
        description="Capabilities and technology supporting the strategy.",
        sort_order=20,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_objective = _checked(
        InstitutionalObjective,
        document=institutional_plan,
        code="OEI-01",
    )
    institutional_objective_version = _checked(
        InstitutionalObjectiveVersion,
        objective=institutional_objective,
        document_revision=institutional_revision,
        title="Improve continuity and trust in institutional services",
        description="Ensure resilient, secure, value-oriented priority services.",
        expected_outcome="Priority services with demonstrated availability and recovery.",
        theme=society_theme,
        visibility=PlanningVisibility.PUBLIC,
    )
    institutional_indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-ENTREGAS",
        name="Percentage of agreed strategic deliveries completed",
        description="Strategic deliveries completed against those agreed for the year.",
        owner=bruno,
        institutional_objective=institutional_objective,
        unit_of_measure=context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL")],
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85.0000"),
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Completed deliveries divided by agreed deliveries, as a percentage.",
    )
    for offset, target in ((0, "85.0000"), (1, "90.0000"), (2, "95.0000")):
        _checked(
            InstitutionalIndicatorTarget,
            institutional_objective_version=institutional_objective_version,
            indicator=institutional_indicator,
            fiscal_year=context.today.year + offset,
            target_value=Decimal(target),
        )
    institutional_revision = submit_revision(institutional_revision, bruno, admin)
    institutional_revision = approve_revision(institutional_revision, admin)
    context.institutional_plan_revision = institutional_revision
    context.institutional_objective_version = institutional_objective_version

    returned_instrument = _checked(
        GuidingDocument,
        code="PAD-ARQ-ACE-02",
        kind=GuidingDocumentKind.STANDARD,
        unit=tic,
        owner=bruno,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    returned_revision = _checked(
        GuidingDocumentRevision,
        document=returned_instrument,
        revision=1,
        title="Integration Architecture Standard",
        summary="Standardize APIs and events used by digital services.",
        issuer="ICT Unit",
        reference="PAD-ARQ-ACE-02",
        jurisdiction="TIC",
        approval_body=body,
        effective_from=context.today + timedelta(days=30),
        next_review=context.today + timedelta(days=365),
        catalog_release=context.release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://documentos.example.invalid/pad-arq-ace-02",
        created_by=bruno,
    )
    save_revision_source(returned_revision, url=returned_revision.url)
    returned_revision.controls.set([controls[code] for code in ("TDA-06", "IAC-20", "VPM-01")])
    submit_revision(returned_revision, bruno, admin)
    return_revision(returned_revision, admin, reason="Detail versioning and rollback criteria.")

    indicator_unit = context.references[(ReferenceValueKind.INDICATOR_UNIT, "PERCENTUAL")]
    indicator = _checked(
        PerformanceIndicator,
        code="ACE-IND-DISP",
        name="Monthly cloud contract availability",
        description="Availability percentage measured during the reporting period.",
        unit=tic,
        owner=diego,
        contract=context.contracts["normal"],
        unit_of_measure=indicator_unit,
        # Key result of the seeded IT strategic objective (ACE-OBJ-01).
        management_level="STRATEGIC",
        nature="INPUT",
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.9000"),
        warning_value=Decimal("99.5000"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Available minutes divided by planned minutes in the month.",
        deduction_rule="BRL 500.00 deduction for a result in the warning range.",
        weight=Decimal("100.00"),
    )
    context.indicator = indicator
    month_start = context.today.replace(day=1) - timedelta(days=1)
    month_start = month_start.replace(day=1)
    month_end = context.today.replace(day=1) - timedelta(days=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=month_start,
        period_end=month_end,
        actual_value=Decimal("99.7000"),
        deduction_amount=Decimal("500.00"),
        source_reference="MON-ACE-001",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-001",
        notes="Warning range caused by two brief outages.",
        measured_by=diego,
    )
    older_start = (month_start - timedelta(days=1)).replace(day=1)
    _checked(
        IndicatorMeasurement,
        indicator=indicator,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        actual_value=Decimal("99.1000"),
        source_reference="MON-ACE-000",
        evidence_url="https://monitoramento.example.invalid/relatorios/ace-000",
        notes="Measurement awaiting calculation review.",
        measured_by=diego,
    )
    change_type = context.references[(ReferenceValueKind.CHANGE_TYPE, "NORMAL")]
    target = context.services["cluster"].topology_node
    approved_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-001",
        glpi_url="https://glpi.example.invalid/front/change.form.php?id=ace-001",
        title="Update application cluster",
        description="Apply a security update using a rolling update.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7),
        planned_end=context.now + timedelta(days=7, hours=3),
        likelihood=2,
    )
    approved_change.target_nodes.add(target)
    assess_change(approved_change, diego, bruno)
    decide_change(approved_change, bruno, approve=True, notes="Window and rollback validated.")
    returned_change = _checked(
        ChangeAssessment,
        external_reference="CHG-ACE-002",
        title="Change the bus route",
        description="Redirect traffic during provider maintenance.",
        unit=tic,
        change_type=change_type,
        owner=diego,
        requester=context.users["katia.tic"],
        planned_start=context.now + timedelta(days=7, hours=1),
        planned_end=context.now + timedelta(days=7, hours=4),
        likelihood=3,
    )
    returned_change.target_nodes.add(target)
    assess_change(returned_change, diego, bruno)
    return_change(returned_change, bruno, reason="Detail user communications and post-change testing.")

    strategy = context.references[(ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP")]
    approved_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-01",
        title="Service Portal Recovery",
        service=context.services["cidadao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Outage exceeding fifteen minutes or loss of the primary region.",
        recovery_procedure="Activate the secondary region, validate integrations, and notify users.",
        dependencies="DNS, identity, integration bus, and database.",
        communication_plan="Notify the ICT committee, service desk, and institutional communications.",
        document_url="https://continuidade.example.invalid/ace-pcn-01",
        next_review=context.today + timedelta(days=180),
    )
    submit_continuity_plan(approved_plan, diego, bruno)
    approve_continuity_plan(approved_plan, bruno)
    _checked(
        ContinuityExercise,
        plan=approved_plan,
        exercise_type=context.references[(ReferenceValueKind.EXERCISE_TYPE, "MESA")],
        scheduled_for=context.today.replace(day=1) - timedelta(days=8),
        led_by=diego,
    )
    returned_plan = _checked(
        ContinuityPlan,
        code="ACE-PCN-02",
        title="Integration Bus Recovery",
        service=context.services["integracao"],
        unit=tic,
        owner=diego,
        strategy=strategy,
        activation_criteria="Simultaneous integration node failure.",
        recovery_procedure="Restore signed configuration and reprocess queues.",
        communication_plan="Notify integrated service owners.",
        next_review=context.today + timedelta(days=120),
    )
    submit_continuity_plan(returned_plan, diego, bruno)
    return_continuity_plan(returned_plan, bruno, reason="Include external dependencies and recovery order.")

    evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["cloud"],
        unit=tic,
        period_start=month_start,
        period_end=month_end,
        evaluator=elena,
        quality_score=4,
        timeliness_score=3,
        support_score=4,
        compliance_score=3,
        findings="Occasional delay in the capacity report.",
        action_plan="Automate delivery and review ownership.",
        action_due=context.today + timedelta(days=45),
    )
    submit_supplier_evaluation(evaluation, elena, joao)
    approve_supplier_evaluation(evaluation, joao)
    returned_evaluation = _checked(
        SupplierEvaluation,
        supplier=context.suppliers["support"],
        unit=tic,
        period_start=older_start,
        period_end=month_start - timedelta(days=1),
        evaluator=elena,
        quality_score=3,
        timeliness_score=2,
        support_score=3,
        compliance_score=3,
        findings="Inconsistent response times.",
        action_plan="Review support staffing.",
        action_due=context.today + timedelta(days=20),
    )
    submit_supplier_evaluation(returned_evaluation, elena, joao)
    return_supplier_evaluation(returned_evaluation, joao, reason="Quantify recurrence by priority.")


def _seed_planning(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    katia = context.users["katia.tic"]
    approver = context.users[SEED_OPERATOR_USERNAME]
    decision_values = {
        "outcome": PlanningDecisionOutcome.APPROVED,
        "decided_on": context.planning_start - timedelta(days=1),
        "opinion": "Approved by the governing body.",
        "evidence_url": "https://sei.example.invalid/decisoes/planejamento-ace",
    }
    body = GovernanceBody.objects.get(code="CGTIC-ACE")
    template = PlanningTemplate.objects.get(code="STANDARD")
    contributor_role, _ = AccessRole.objects.update_or_create(
        code="PLANNING_CONTRIBUTOR",
        defaults={
            "name": "Planning contributor",
            "description": "Submit needs within the formal scope of a cycle.",
            "active": True,
        },
    )
    contributor_role.capabilities.set(
        [
            Capability.objects.get(pk="governance.planning.read"),
            Capability.objects.get(pk="governance.planning.create"),
        ]
    )
    RoleAssignment.objects.update_or_create(
        user=katia,
        role=contributor_role,
        unit=context.units["TIC"],
        defaults={"source": AssignmentSource.LOCAL},
    )
    cycle = _checked(
        PlanningCycle,
        code=CURRENT_PLANNING_CODE,
        title="ICT Planning 2026–2027",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.INSTITUTIONAL,
        template=template,
        owner=bruno,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        appraisal_body=body,
        external_decisions=False,
        created_by=bruno,
        monitoring_cadence=IndicatorPeriodicity.MONTHLY,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=bruno,
        role=PlanningTeamRole.COORDINATOR,
    )
    PlanningTeamMember.objects.create(
        cycle=cycle,
        user=katia,
        role=PlanningTeamRole.COLLABORATOR,
        unit=context.units["TIC"],
    )
    plan = _checked(
        ICTPlan,
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=CURRENT_PLANNING_CODE,
        title="IT Plans 2026–2027",
        approval_body=body,
    )
    foundation = _checked(
        PlanningFoundationRevision,
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional goals through IT.",
        ict_vision="Be a reference in digital government.",
        methodology=(
            "Participatory process based on the IT planning guide, with workshops, a needs "
            "inventory, and collective prioritization."
        ),
        organizational_strategies=("Institutional plan, digital government strategy, and security policy."),
        work_plan="Prepare, diagnose, plan, deliberate, and publish the consolidated plan.",
        work_start=context.planning_start - timedelta(days=60),
        work_end=context.planning_start - timedelta(days=1),
        previous_plan_results="The previous plan improved priority service availability.",
        ict_organization="Central ICT unit with architecture and contract owners.",
        execution_capacity="Infrastructure team available to implement prioritized redundancy.",
        created_by=bruno,
    )
    PlanningReferenceDocument.objects.create(
        foundation=foundation,
        code="PLANNING-GUIDE",
        title="IT planning guide",
        description="Methodological reference for the planning process.",
        url="https://example.org/it-planning-guide",
    )
    PlanningPrinciple.objects.create(
        foundation=foundation,
        code="FOCO-VALOR",
        title="Public value delivery",
        description="Prioritize measurable outcomes for citizens and user departments.",
        source="Institutional strategy",
    )
    PlanningGuidingDocument.objects.create(
        foundation=foundation,
        document_revision=context.institutional_plan_revision,
        visibility=PlanningVisibility.PUBLIC,
    )
    submit_work_plan(foundation, bruno, approver)
    foundation = decide_work_plan(
        foundation,
        approver,
        reference="CGTIC-ACE-TRABALHO",
        **{**decision_values, "decided_on": foundation.work_start + timedelta(days=5)},
    )
    criterion = _checked(
        PlanningPriorityCriterion,
        foundation=foundation,
        code="CONTINUIDADE",
        name="Service continuity",
        description="Contribution to priority service availability.",
        weight=Decimal("100.00"),
    )
    campaign = PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Needs collection for 2026–2027",
        instructions="Describe the problem, expected outcome, and strategic alignment.",
        starts_on=context.planning_start - timedelta(days=45),
        ends_on=context.planning_start - timedelta(days=15),
        created_by=bruno,
    )
    # Replay the historical collection window without bypassing workflow validation.
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        open_need_campaign(campaign, bruno)
    need = PlanningNeed.objects.create(
        campaign=campaign,
        code="NEC-TIC-001",
        unit=context.units["TIC"],
        requester=katia,
        category=PlanningNeedCategory.INFRASTRUCTURE,
        title="Improve service platform resilience",
        description="Reduce single points of failure in critical components.",
        justification="Continuity exercises identified fragile dependencies.",
        expected_outcome="Critical services with tested and measured recovery.",
        alignment_rationale="Digital service reliability.",
    )
    PlanningNeedAlignment.objects.create(
        need=need,
        institutional_objective_version=context.institutional_objective_version,
        rationale="The need implements the continuity defined by OEI-01.",
        visibility=PlanningVisibility.PUBLIC,
    )
    with patch(
        "django.utils.timezone.now",
        return_value=context.now - timedelta(days=(context.today - context.planning_start).days + 30),
    ):
        submit_need(need, katia)
    need = triage_need(need, bruno, outcome=PlanningNeedState.ACCEPTED)
    close_need_campaign(campaign, bruno)
    score_need(need, bruno, {criterion.code: (5, "Critical citizen service.")})
    campaign = consolidate_need_campaign(campaign, bruno)
    submit_inventory(foundation, bruno, approver)
    foundation = decide_inventory(foundation, approver, reference="CGTIC-ACE-INVENTARIO", **decision_values)

    plan_revision = _checked(
        ICTPlanRevision,
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=context.planning_start,
        end_date=context.today + timedelta(days=185),
        next_review=context.today + timedelta(days=30),
        presentation="Consolidated planning focused on service reliability.",
        introduction="Revision approved to retain the current ICT objective in the acceptance catalog.",
        terms_and_abbreviations="ICT — Information and Communication Technology.",
        narrative_visibility=PlanningVisibility.PUBLIC,
        created_by=bruno,
    )
    objective = _checked(
        ICTStrategicObjective,
        code="ACE-OBJ-01",
        unit=context.units["TIC"],
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
    )
    GovernanceDecision.objects.filter(reference="CGTIC-ACE-2026-01").update(
        objective=objective,
    )
    objective_version = _checked(
        ICTStrategicObjectiveVersion,
        objective=objective,
        plan_revision=plan_revision,
        title="Improve digital service reliability",
        description="Reduce interruptions and improve user experience.",
        target_description="Achieve consolidated availability of 99.9%.",
        start_date=plan_revision.start_date,
        target_date=plan_revision.end_date,
        owner=bruno,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    objective_version.services.add(context.services["cidadao"])
    objective_version.processes.add(context.processes["parent"])
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective_version,
        institutional_objective_version=context.institutional_objective_version,
        contribution="Increase availability of priority citizen services.",
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    commitment = _checked(
        PlanningIndicatorCommitment,
        plan_revision=plan_revision,
        objective=objective_version,
        indicator=context.indicator,
        baseline_value=Decimal("99.7000"),
        target_value=Decimal("99.9000"),
        target_date=plan_revision.end_date,
        visibility=PlanningVisibility.PUBLIC,
        sort_order=10,
    )
    goal = _checked(
        PlanningGoal,
        plan_revision=plan_revision,
        code="ACE-META-01",
        title="Ensure priority service availability",
        description="Eliminate single points of failure in the service platform.",
        target_description="Achieve 99.9% availability.",
        target_date=plan_revision.end_date,
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    goal.indicator_commitments.add(commitment)
    tactical_objective = _checked(
        PlanningTacticalObjective,
        plan_revision=plan_revision,
        code="ACE-OT-01",
        title="Resilient service platform",
        description="Remove structural causes of service interruptions.",
        owner=bruno,
        strategic_objective=objective_version,
        visibility=PlanningVisibility.PUBLIC,
    )
    operational_objective = _checked(
        PlanningOperationalObjective,
        plan_revision=plan_revision,
        code="ACE-OO-01",
        title="Redundant critical components",
        description="Eliminate single points of failure in the service platform.",
        owner=bruno,
        tactical_objective=tactical_objective,
        visibility=PlanningVisibility.PUBLIC,
    )
    action = _checked(
        PlanningAction,
        plan_revision=plan_revision,
        operational_objective=operational_objective,
        code="ACE-ACAO-01",
        estimated_person_days=20,
        execution_unit=context.units["TIC"],
        monitoring_method="Monthly approved availability measurement, evaluated by the service owner.",
        handover_requirements="Service owner accepts support, knowledge, service levels and recovery exercise.",
        title="Deploy service platform redundancy",
        description="Distribute critical components and test portal recovery.",
        owner=bruno,
        planned_start=plan_revision.start_date,
        planned_end=plan_revision.end_date,
        estimated_cost=Decimal("100000.00"),
        visibility=PlanningVisibility.PUBLIC,
    )
    action.needs.add(need)
    action.services.add(context.services["cidadao"])
    action.processes.add(context.processes["parent"])
    _checked(
        PlanningPersonnelAction,
        plan_revision=plan_revision,
        code="ACE-PESSOAL-01",
        title="Train the team in service recovery",
        competency_gap="Redundant environment operations.",
        planned_response="Platform recovery training and exercise.",
        owner=bruno,
        due_date=context.today + timedelta(days=60),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningBudgetItem,
        plan_revision=plan_revision,
        action=action,
        fiscal_year=(context.today.replace(day=1) - timedelta(days=1)).year,
        category="Infrastructure",
        funding_source="Institutional budget",
        expense_nature="3.3.90.40",
        planned_amount=action.estimated_cost,
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningCriticalSuccessFactor,
        plan_revision=plan_revision,
        title="Team and resource availability",
        description="Reserve technical capacity and budget for redundancy deployment.",
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningRisk,
        plan_revision=plan_revision,
        action=action,
        code="ACE-RISCO-01",
        linked_risk=context.risk,
        title="Redundancy deployment delay",
        description="Component unavailability may compromise the schedule.",
        probability=3,
        impact=4,
        response=PlanningRiskResponse.MITIGATE,
        treatment="Advance procurement and test components before deployment.",
        owner=bruno,
        due_date=context.today + timedelta(days=90),
        visibility=PlanningVisibility.PUBLIC,
    )
    _checked(
        PlanningNeedDisposition,
        plan_revision=plan_revision,
        need=need,
        state="INCLUDED",
        visibility=need.visibility,
    )
    from governance.models import PlanningAnnex, PlanningManagementCommitment

    annex = PlanningAnnex.objects.create(
        plan_revision=plan_revision,
        title="Control and continuity plan",
        purpose="Assess internal controls and service recovery.",
    )
    action.annex = annex
    action.visibility = "INTERNAL"
    action.save()
    action.governance_risks.add(context.risk)
    PlanningManagementCommitment.objects.create(
        plan_revision=plan_revision,
        action=action,
        continuity_plan=ContinuityPlan.objects.get(code="ACE-PCN-01"),
        scope="Service Portal",
        expected_result="Recovery within RTO/RPO",
        verification_method="Tabletop exercise and remediation verification",
        resources="Team and budget allocated in the action",
    )
    cycle.refresh_from_db()
    plan.refresh_from_db()
    context.campaign = campaign
    context.planning_cycle = cycle
    context.planning_plan = plan


def _finish_governance_execution(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    elena = context.users["elena.contratos"]
    joao = context.users["joao.multifuncao"]
    approved_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    returned_measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-000")
    month_start = approved_measurement.period_start
    older_start = returned_measurement.period_start
    submit_measurement(approved_measurement, diego, bruno)
    approve_measurement(approved_measurement, bruno)
    submit_measurement(returned_measurement, diego, bruno)
    return_measurement(returned_measurement, bruno, reason="Attach authorized maintenance intervals.")
    review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period(month_start),
        prepared_by=elena,
        summary="Monthly performance review with availability in the warning range.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT_WITH_DEDUCTION,
        evidence_url="https://sei.example.invalid/fiscalizacao/ace-001",
    )
    review.measurements.add(approved_measurement)
    submit_contract_review(review, elena, joao)
    approve_contract_review(review, joao)
    returned_review = _checked(
        ContractPerformanceReview,
        contract=context.contracts["normal"],
        **month_period((older_start - timedelta(days=1)).replace(day=1)),
        prepared_by=elena,
        summary="Performance review returned for additional documentation.",
        gross_amount=Decimal("100000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    submit_contract_review(returned_review, elena, joao)
    return_contract_review(returned_review, joao, reason="Include formal user department acceptance.")

    exercise = ContinuityExercise.objects.get(plan__code="ACE-PCN-01")
    complete_continuity_exercise(
        exercise,
        diego,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=context.today.replace(day=1) - timedelta(days=8),
        achieved_rto_hours=Decimal("5.50"),
        achieved_rpo_hours=Decimal("1.00"),
        findings="Supplier response exceeded the expected time.",
        corrective_actions="Update the contact tree and repeat the test.",
        action_due=context.today + timedelta(days=30),
    )
    context.risk.status = RiskStatus.TREATING
    context.risk.save()


def _seed_publications(context: SyntheticContext) -> None:
    editor = context.users["gina.editorial"]
    publisher = context.users["joao.multifuncao"]
    page = InstitutionalPage.objects.create(
        title="How ICT governance works",
        slug="ace-como-funciona",
        summary="Practical overview of roles, decisions, and monitoring cycles.",
        body="This synthetic content presents the complete governance, compliance, and publication journey.",
        navigation_order=10,
        active=True,
    )
    resources = (
        context.services["cidadao"],
        context.processes["parent"],
        context.suppliers["cloud"],
        context.contracts["normal"],
        page,
        context.guiding_document,
        context.institutional_plan_revision.document,
    )
    for resource in resources:
        publication = prepare_draft(resource, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)

    draft_page = InstitutionalPage.objects.create(
        title="Open data policy draft",
        slug="ace-rascunho-dados-abertos",
        summary="Content under preparation to demonstrate the draft state.",
        body="This synthetic content is still being prepared by the editorial team.",
        navigation_order=20,
        active=True,
    )
    prepare_draft(draft_page, editor)

    review_page = InstitutionalPage.objects.create(
        title="Governance agenda for the next quarter",
        slug="ace-agenda-em-revisao",
        summary="Content awaiting review by an independent publisher.",
        body="Synthetic agenda submitted for review and not yet published.",
        navigation_order=21,
        active=True,
    )
    review_publication = prepare_draft(review_page, editor)
    submit_for_review(review_publication, editor, publisher)

    returned_page = InstitutionalPage.objects.create(
        title="Guidance for strategic suppliers",
        slug="ace-orientacoes-devolvidas",
        summary="Content returned for changes before publication.",
        body="Synthetic guidance requiring explicit owners and deadlines.",
        navigation_order=22,
        active=True,
    )
    returned_publication = prepare_draft(returned_page, editor)
    submit_for_review(returned_publication, editor, publisher)
    return_publication(
        returned_publication,
        publisher,
        reason="Specify owners, response deadlines, and the escalation channel.",
    )


def _configure_program_controls(
    baseline: BaselineRevision,
    *,
    owner,
    service: Service,
    process: ITProcess,
    contract: Contract,
    central_first: bool,
) -> list[ProgramControl]:
    items = rebuild_baseline_controls(baseline)
    for index, item in enumerate(items):
        item.owner = owner
        item.target_maturity = 3 if index else 4
        title, cadence, procedure, evidence = SMOKE_CONTROLS[item.control.code]
        item.cadence = cadence
        if item.inherited:
            item.execution_mode = ExecutionMode.CENTRAL
        elif central_first and index == 0:
            item.execution_mode = ExecutionMode.CENTRAL
        else:
            item.execution_mode = ExecutionMode.LOCAL
        item.local_title = title
        item.implementation_guidance = procedure
        item.save()
        item.services.add(service)
        item.processes.add(process)
        item.contracts.add(contract)
        test = ControlTest.objects.create(
            program_control=item,
            name="Verify control design and operation",
            objective="Confirm the control is defined and operates during the period.",
            procedure=procedure,
            expected_result=evidence,
            default_executor=owner,
            sort_order=index,
        )
        from compliance.services.procedures import draft_revision, review_revision, submit_revision

        author = get_user_model().objects.get(username="bruno.governanca")
        reviewer = get_user_model().objects.get(username="carla.conformidade")
        revision = draft_revision(test, author)
        submit_revision(revision, author, reviewer)
        review_revision(revision, reviewer, approve=True)
    return items


def _seed_compliance(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    carla = context.users["carla.conformidade"]
    diego = context.users["diego.arquiteto"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    controls = _smoke_controls(context.release)
    institutional = _checked(
        ComplianceProgram,
        code="ACE-INSTITUCIONAL",
        name="Institutional Security and Compliance Program",
        description="Minimum corporate baseline adopted by units.",
        unit=None,
    )
    institutional_baseline = _checked(
        BaselineRevision,
        program=institutional,
        release=context.release,
        revision=1,
        notes="Synthetic institutional revision based on SCF 2026.2.",
        created_by=bruno,
    )
    for code in INSTITUTIONAL_CONTROL_CODES:
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=institutional_baseline,
            control=control,
            rationale="Minimum institutional requirement for critical services.",
        )
    _configure_program_controls(
        institutional_baseline,
        owner=bruno,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=True,
    )

    unit_program = _checked(
        ComplianceProgram,
        code="ACE-TIC",
        name="ICT Unit Compliance Program",
        description="Local adoption of the institutional baseline with additional requirements.",
        unit=context.units["TIC"],
        parent=institutional,
    )
    unit_baseline = _checked(
        BaselineRevision,
        program=unit_program,
        release=context.release,
        parent_revision=institutional_baseline,
        revision=1,
        notes="ICT adoption with local execution and an approved compensating control.",
        created_by=bruno,
    )
    for code in SMOKE_CONTROLS:
        if code in INSTITUTIONAL_CONTROL_CODES:
            continue
        control = controls[code]
        _checked(
            BaselineDirectControl,
            baseline=unit_baseline,
            control=control,
            rationale="Additional requirement for the critical digital service.",
        )
    unit_items = _configure_program_controls(
        unit_baseline,
        owner=diego,
        service=context.services["cidadao"],
        process=context.processes["parent"],
        contract=context.contracts["normal"],
        central_first=False,
    )
    rasci_control = next(item for item in unit_items if not item.inherited)
    for user, responsibility in (
        (context.users["katia.tic"], ResponsibilityKind.SUPPORTIVE),
        (bruno, ResponsibilityKind.CONSULTED),
        (carla, ResponsibilityKind.INFORMED),
    ):
        _checked(
            ControlResponsibility,
            program_control=rasci_control,
            user=user,
            responsibility=responsibility,
        )
    inherited = next(item for item in unit_items if item.control.code == "IAC-19")
    exception = _checked(
        ControlException,
        program_control=inherited,
        justification="A legacy technical account still shares a credential held in Passbolt.",
        compensating_controls="Restricted Passbolt custody, usage logs, and weekly rotation until the account is individualized.",
        valid_until=context.today + timedelta(days=90),
        requested_by=bruno,
    )
    decide_exception(exception, admin, approve=True, notes="Approved for a limited period with monitoring.")
    from governance.models import PlanningManagementCommitment

    revision = context.planning_plan.revisions.get(state="DRAFT")
    planned_action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    for planned_baseline in (institutional_baseline, unit_baseline):
        PlanningManagementCommitment.objects.create(
            plan_revision=revision,
            action=planned_action,
            baseline=planned_baseline,
            scope="Critical institutional and ICT unit services",
            expected_result="Effective internal controls",
            verification_method="Internal campaigns and verified evidence",
            resources="Team and budget of the planned action",
        )
    from governance import models as planning_models
    from governance.services import architecture, planning_assurance, planning_value

    architecture_role, _ = AccessRole.objects.get_or_create(
        code="ACE-PLANNING-ARCHITECTURE", defaults={"name": "Synthetic planning architecture team"}
    )
    architecture_role.capabilities.set(
        Capability.objects.filter(code__startswith="governance.architecture.")
        | Capability.objects.filter(code="governance.topology.read")
    )
    RoleAssignment.objects.get_or_create(user=bruno, role=architecture_role, unit=context.units["TIC"])
    element = architecture.save_record(
        bruno,
        planning_models.ArchitectureElement(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "kind": "RESOURCE",
            "code": "ACE-ARCH-CLUSTER",
            "title": "Current service platform",
            "resource": context.services["cluster"].topology_node,
            "description": "Synthetic current cluster capacity",
            "source_evidence": "Synthetic acceptance catalog",
            "next_review": context.today + timedelta(days=90),
        },
    )
    architecture.verify(bruno, element, "Synthetic TI capacity validation")
    baseline = architecture.capture(bruno, context.units["TIC"], "Synthetic current architecture")
    scenario = architecture.save_record(
        bruno,
        planning_models.ArchitectureScenario(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Redundant service platform",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Redundant cluster supporting the availability commitment",
            "gaps": "Single point of failure",
            "transition_strategy": "Deploy, exercise recovery, accept and operate",
        },
    )
    architecture.save_record(
        bruno,
        planning_models.ArchitectureTransition(),
        {
            "unit": context.units["TIC"],
            "owner": bruno,
            "title": "Cluster redundancy",
            "scenario": scenario,
            "element": element,
            "action": planned_action,
            "kind": "CHANGE",
            "target_definition": "Validated redundancy and recovery exercise before operational acceptance",
        },
    )
    for budget_year in planned_action.budget_items.values_list("fiscal_year", flat=True).distinct():
        planning_models.PlanningResourceEnvelope.objects.get_or_create(
            plan_revision=revision,
            unit=context.units["TIC"],
            fiscal_year=budget_year,
            defaults={
                "available_budget": 100000,
                "available_person_days": 100,
                "operating_person_days": 60,
                "assumptions": "Synthetic team reserves operational capacity before transformation",
            },
        )
    need = planned_action.needs.get()
    from governance.services import planning_solutions

    solution = planning_solutions.save_solution(
        bruno,
        planning_models.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "ACE-SOLUTION-01",
            "title": "Resilient service platform",
            "description": "Redundancy and operational recovery for the institutional platform",
            "owner": bruno,
            "unit": need.unit,
            "needs": [need],
            "goals": list(revision.planninggoals.all()),
            "visibility": need.visibility,
            "analysis_level": "COMPLETE",
            "analysis_reason": "Material resilience investment with transition and recovery risk",
            "single_option_reason": "Synthetic comparison excludes replacement because the catalog capacity remains adequate",
            "reconciliation": "Annual action budgets include the transition and recurring operation",
        },
    )
    planned_action.solution, planned_action.execution_scope = solution, planned_action.description
    planned_action.save()
    planned_action.contributing_goals.set(solution.goals.all())
    planning_models.PlanningPersonnelAction.objects.filter(plan_revision=revision).update(
        action=planned_action
    )
    option = planning_value.save_record(
        bruno,
        planning_models.PlanningSolutionOption(),
        {
            "solution": solution,
            "title": "Adapt the existing service platform",
            "approach": "IMPROVE",
            "description": "Add redundancy to the existing cluster",
            "expected_benefit": "Availability target met",
            "risks": "Migration and recovery risk",
            "initial_cost": 100000,
            "annual_running_cost": 0,
            "person_days": 20,
            "assumptions": "Synthetic capacity and cost estimate; existing support contract",
        },
    )
    assessment = planning_assurance.save_assessment(
        bruno,
        planning_models.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "solution": solution,
            "option": option,
            "scenario": scenario,
            "requirements": "99.9% availability and verified recovery",
            "catalog_analysis": "Existing cluster can be adapted; no replacement service required",
            "conclusion": "ADAPT",
            "complementary_scope": "Redundancy components for the existing cluster",
            "elements": [element],
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": str(label),
                    "evidence": "Synthetic acceptance evidence: existing capacity, approved target and planned recovery exercise",
                }
                for key, label in planning_assurance.DIMENSIONS.items()
            },
        },
    )
    planning_assurance.complete_assessment(bruno, assessment)
    planning_solutions.select_option(
        bruno, solution, option, "Synthetic comparison favors improving the existing catalog solution"
    )
    submit_plan_revision(revision, bruno, admin)
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Committee appraised the synthetic integrated assessment",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace-comite",
        reference="CGTIC-ACE-APRECIACAO",
        expected_state="APPRAISAL",
    )
    decide_plan_revision(
        revision,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        decided_on=context.planning_start - timedelta(days=1),
        opinion="Approved commitments, annexes, and internal assessments.",
        evidence_url="https://sei.example.invalid/decisoes/planejamento-ace",
        reference="CGTIC-ACE-PLANO",
    )
    context.planning_plan.refresh_from_db()
    context.planning_cycle.refresh_from_db()
    activate_baseline(institutional_baseline, bruno)
    activate_baseline(unit_baseline, bruno)
    risk_scenarios = ((context.risk, ("TPM-08", "TPM-05", "PES-07.3")),)
    access_risk = None
    for code, title, description, control_codes in (
        (
            "ACE-RISK-02",
            "Unauthorized access to systems and data",
            "Excessive privileges and shared credentials allow administrative access without accountability.",
            ("IAC-16", "IAC-19", "IAC-20", "IAC-21"),
        ),
        (
            "ACE-RISK-03",
            "Exploitation of ICT asset vulnerabilities",
            "Overdue patches and undetected hardware/firmware flaws allow digital service compromise.",
            ("VPM-01", "VPM-06"),
        ),
        (
            "ACE-RISK-04",
            "Release of insecure software",
            "Releases without security review and automated tests expose systems and data to attack.",
            ("TDA-06",),
        ),
    ):
        risk = _checked(
            GovernanceRisk,
            code=code,
            title=title,
            description=description,
            category=context.references[(ReferenceValueKind.RISK_CATEGORY, "CIBER")],
            unit=context.units["TIC"],
            owner=bruno,
            probability=4,
            impact=5,
            residual_probability=3,
            residual_impact=4,
            response=RiskResponse.MITIGATE,
            treatment_plan="\n".join(SMOKE_CONTROLS[code][2] for code in control_codes),
            due_date=context.today + timedelta(days=60),
            next_review=context.today + timedelta(days=30),
            status=RiskStatus.OPEN,
        )
        risk.services.add(context.services["cidadao"])
        risk.processes.add(context.processes["parent"])
        risk.contracts.add(context.contracts["normal"])
        risk_scenarios += ((risk, control_codes),)
        if code == "ACE-RISK-02":
            access_risk = risk
    active_items = list(unit_baseline.controls.select_related("baseline__program", "control"))
    for risk, codes in risk_scenarios:
        for item in active_items:
            if item.control.code in codes:
                _checked(GovernanceRiskControl, risk=risk, program_control=item, linked_by=bruno)
    selected = list(
        unit_baseline.controls.filter(control__code__in=("IAC-16", "IAC-21", "VPM-06")).select_related(
            "control", "owner"
        )
    )
    campaign = start_campaign(
        program=unit_program,
        name="Quarterly critical control campaign",
        starts_on=context.today - timedelta(days=40),
        due_date=context.today - timedelta(days=7),
        actor=bruno,
        controls=selected,
        reviewer=carla,
    )
    context.campaign = campaign
    assessments = list(
        campaign.assessments.select_related("program_control__control").order_by(
            "program_control__control__code",
        )
    )
    approved_assessment = assessments[0]
    approved_assessment.result = ConformityResult.NONCONFORMING
    approved_assessment.actual_maturity = 1
    approved_assessment.justification = "The sample showed inconsistent execution and no formal review."
    approved_assessment.save()
    for run in approved_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Failure observed in one selected sample."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=approved_assessment,
        title="Control sample record",
        description="Synthetic quarterly privileged account review sample (IAC-16).",
        upload=_text_upload(
            "acceptance-control-evidence.txt",
            "IAC-16 — synthetic PAM inventory: 8 of 10 accounts reviewed; 2 without formal approval. MFA active on 10 accounts. KRI: 80% reviewed.\n",
        ),
        erl_code=(
            approved_assessment.program_control.control.evidence_requests.values_list(
                "code", flat=True
            ).first()
            or ""
        ),
    )
    approved_assessment.risks.add(access_risk)
    submit_assessment(approved_assessment, diego)
    approve_assessment(approved_assessment, carla, notes="Result confirmed by the second line.")

    returned_assessment = assessments[1]
    returned_assessment.result = ConformityResult.PARTIAL
    returned_assessment.actual_maturity = 2
    returned_assessment.justification = "Control defined, but the sample was not fully covered."
    returned_assessment.save()
    for run in returned_assessment.test_runs.all():
        run.result = TestResult.FAIL
        run.notes = "Additional evidence required."
        run.save()
    create_evidence(
        actor=diego,
        program=unit_program,
        assessment=returned_assessment,
        title="Partial control checklist",
        upload=_text_upload(
            "acceptance-partial-checklist.txt",
            "IAC-21 — synthetic GIA/AD export: profiles recorded, but least-privilege justifications pending for 2 accounts.\n",
        ),
    )
    returned_assessment.risks.add(access_risk)
    submit_assessment(returned_assessment, diego)
    return_assessment(returned_assessment, carla, "Expand the sample and justify the exceptions found.")

    engagement = create_external_audit_engagement(
        program=unit_program,
        actor=carla,
        reference="AUD-EXT-ACE-01",
        title="Independent digital services audit",
        audit_firm="Demonstration External Audit",
        scope="Governance, security, continuity, and supplier management.",
        starts_on=context.today - timedelta(days=90),
        expected_report_on=context.today - timedelta(days=20),
        notes="Synthetic record exercising the external audit lifecycle.",
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-001",
        title="Continuity test confirmation",
        request_text="Submit evidence and results of completed exercises.",
        received_on=context.today - timedelta(days=30),
        response_due_date=context.today - timedelta(days=10),
        owner=bruno,
    )
    create_diligence_artifact(
        diligence=diligence,
        actor=carla,
        direction=DiligenceArtifactDirection.RECEIVED,
        title="Audit diligence letter",
        upload=_pdf_upload(
            "oficio-diligencia-ace.pdf",
            title="DIL-ACE-001 — Continuity tests",
            content=diligence.request_text,
        ),
    )
    extension = request_diligence_extension(
        diligence,
        bruno,
        requested_due_date=context.today + timedelta(days=10),
        justification="Consolidate evidence from multiple suppliers.",
    )
    decide_diligence_extension(extension, carla, approve=True, notes="Exceptional deadline approved.")
    response = submit_diligence_response(
        diligence,
        bruno,
        response_text="Exercises completed and corrective actions under monitoring.",
    )
    review_diligence_response(response, carla, approve=True, notes="Response consistent with the evidence.")
    send_diligence_response(response, carla, delivery_reference="PROTOCOLO-ACE-DIL-001")
    close_diligence(diligence, carla, notes="Diligence answered and accepted by the auditor.")
    create_external_audit_diligence(
        engagement=engagement,
        actor=carla,
        reference="DIL-ACE-002",
        title="Access management documentation",
        request_text="Present the periodic privileged access review.",
        received_on=context.today - timedelta(days=20),
        response_due_date=context.today - timedelta(days=3),
        owner=bruno,
    )
    report = create_external_audit_report(
        engagement=engagement,
        actor=carla,
        reference="REL-EXT-ACE-01",
        title="Independent ICT control report",
        issued_on=context.today - timedelta(days=25),
        received_on=context.today - timedelta(days=22),
        response_due_date=context.today + timedelta(days=15),
        upload=_pdf_upload(
            "acceptance-audit-report.pdf",
            title="REL-EXT-ACE-01 — ICT audit",
            content="The sample identified incomplete privileged access reviews and vulnerability scans. Quarterly privilege reviews and monthly scans with patch tracking are recommended. Findings ACH-ACE-001 and ACH-ACE-002.",
        ),
        notes="Synthetic PDF report stored in private media.",
    )
    finding = create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-001",
        title="Incomplete privileged access review",
        description="The sample did not demonstrate timely review of all administrative accounts.",
        recommendation="Formalize quarterly reviews and document approvals.",
        severity=FindingSeverity.HIGH,
        owner=bruno,
        response_due_date=context.today + timedelta(days=15),
        remediation_due_date=context.today + timedelta(days=60),
    )
    finding.risk_disposition = "LINKED"
    finding.save(update_fields=["risk_disposition", "updated_at"])
    finding.risks.add(access_risk)
    action = create_finding_action(
        finding=finding,
        actor=bruno,
        title="Perform an extraordinary access review",
        description="Review accounts, owners, and privilege justifications.",
        owner=diego,
        due_date=context.today + timedelta(days=35),
    )
    deadline = request_deadline_extension(
        finding,
        bruno,
        kind=FindingDeadlineKind.RESPONSE,
        requested_due_date=context.today + timedelta(days=25),
        justification="Await legal validation of the formal response.",
    )
    decide_deadline_extension(deadline, carla, approve=True, notes="One-time extension approved.")
    transition_finding_action(action, diego, FindingActionStatus.IN_PROGRESS)
    create_action_evidence(
        actor=diego,
        action=action,
        title="Extraordinary access review minutes",
        upload=_pdf_upload(
            "acceptance-access-review-minutes.pdf",
            title="ACH-ACE-001 — Extraordinary access review",
            content="Diego Arquiteto reviewed administrative accounts and their justifications with the owners. Unjustified access was removed. Bruno Governança consolidated the response and Carla Conformidade validated the sample. Quarterly review becomes part of routine control.",
        ),
    )
    transition_finding_action(
        action,
        diego,
        FindingActionStatus.COMPLETED,
        completion_notes="All accounts reviewed and unjustified access removed.",
    )
    formal_response = submit_finding_response(
        finding,
        bruno,
        response_text="The organization completed the extraordinary review and established quarterly control.",
    )
    review_finding_response(formal_response, carla, approve=True, notes="Formal response approved.")
    send_finding_response(formal_response, carla, delivery_reference="PROTOCOLO-ACE-ACH-001")
    create_external_finding(
        report=report,
        actor=carla,
        reference="ACH-ACE-002",
        title="Incomplete vulnerability scanning",
        description="VPM-06 scanning does not cover firmware on all critical assets.",
        recommendation="Complete the scanning inventory and monitor remediation monthly through VPM-01.",
        severity=FindingSeverity.MEDIUM,
        owner=bruno,
        response_due_date=context.today - timedelta(days=4),
        remediation_due_date=context.today + timedelta(days=45),
    )
    report_request = ComplianceReport.objects.create(
        program=unit_program,
        campaign=campaign,
        format=ReportFormat.CSV,
        requested_by=carla,
    )
    generate_report(report_request)


def _seed_work(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    work_role, _ = AccessRole.objects.update_or_create(
        code="ACCEPTANCE_WORK_MANAGER",
        defaults={
            "name": "Acceptance environment execution manager",
            "description": "Allow operation of assigned synthetic projects and tasks.",
            "active": True,
            "protected": False,
        },
    )
    work_role.capabilities.set(
        Capability.objects.filter(code__startswith="portfolio.projects.")
        | Capability.objects.filter(code__startswith="management.tasks.")
    )
    for user in (bruno, diego, katia):
        RoleAssignment.objects.update_or_create(
            user=user,
            role=work_role,
            unit=None,
            defaults={"source": AssignmentSource.LOCAL},
        )
    action = PlanningAction.objects.get(code="ACE-ACAO-01")
    project = create_project(
        actor=admin,
        code="ACE-PRJ-01",
        products=[context.product],
        title="Service Portal Redundancy",
        description="Execute action ACE-ACAO-01: portal redundancy, recovery, and validation.",
        manager=bruno,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=action,
        project=project,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, project),
    )
    for user in (diego, katia):
        add_project_member(actor=admin, project=project, user=user, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    project_delivery = update_task(
        actor=admin,
        task=project.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Redundant portal environment",
        acceptance_criteria="Infrastructure accepted, recovery validated, and transition completed.",
    )
    infrastructure = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Redundant infrastructure deployment",
        position=1,
        description="Portal environment inventory, connectivity, and replication.",
        acceptance_criteria="Second node available, replication validated, and inventory updated.",
    )
    validation = create_task(
        actor=admin,
        project=project,
        assignee=katia,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Acceptance testing and operational transition",
        position=2,
        description="Recovery exercise, user department acceptance, and handover to support.",
        acceptance_criteria="ACE-PCN-01 RTO/RPO demonstrated and operations briefed on rollback.",
    )
    recovery = create_task(
        actor=admin,
        project=project,
        assignee=diego,
        parent=project_delivery,
        structure_type="PACKAGE",
        title="Recovery validation",
        position=1,
        description="Prepare the window and demonstrate service recovery.",
        acceptance_criteria="Exercise minutes with measured times and user department validation.",
    )
    tasks = []
    scenarios = (
        (
            "Validate the portal dependency inventory",
            diego,
            0,
            "done",
            "Inventory checked against catalog topology.",
        ),
        (
            "Configure cluster replication",
            diego,
            14,
            "start",
            "Configuration under acceptance testing; failover validation pending.",
        ),
        (
            "Enable second-node connectivity",
            katia,
            -3,
            "block",
            "Awaiting firewall authorization from the cloud supplier.",
        ),
        (
            "Validate the recovery window with user departments",
            katia,
            7,
            "wait",
            "Awaiting window confirmation from user departments.",
        ),
        (
            "Repeat the portal recovery exercise",
            diego,
            30,
            "",
            "Repeat the exercise after correcting supplier escalation; target ACE-PCN-01 RTO/RPO.",
        ),
        (
            "Purchase dedicated portal equipment",
            bruno,
            20,
            "cancel",
            "Procurement replaced by existing contracted cloud infrastructure.",
        ),
    )
    for position, (title, assignee, offset, transition, note) in enumerate(scenarios, start=1):
        task = create_task(
            actor=admin,
            project=project,
            title=title,
            description=note,
            parent=recovery if position in {4, 5} else infrastructure,
            position=position,
            acceptance_criteria="Technical validation recorded in the checklist and evidence attached to the task.",
            assignee=assignee,
            start_date=context.today - timedelta(days=14),
            due_date=context.today + timedelta(days=offset),
            priority="HIGH" if offset < 0 else "NORMAL",
        )
        tasks.append(task)
        follow_task(actor=bruno, task=task)
        item = add_checklist_item(actor=assignee, task=task, title="Record technical validation")
        if transition == "done":
            toggle_checklist_item(actor=assignee, item=item)
            comment = add_comment(actor=assignee, task=task, body=note)
            add_attachment(
                actor=assignee,
                task=task,
                comment=comment,
                upload=_text_upload(
                    "inventario-dependencias.txt",
                    "Service Portal → Protocol → Integration Bus → Application Cluster.\nAlso validate the relationships recorded in the catalog topology.\n",
                ),
            )
        if transition in {"done", "wait", "block"}:
            task = transition_task(actor=assignee, task=task, action="start")
        if transition:
            task = transition_task(actor=assignee, task=task, action=transition, justification=note)
        if transition != "done":
            add_comment(actor=assignee, task=task, body=note)
    create_task(
        actor=admin,
        project=project,
        parent=validation,
        position=2,
        acceptance_criteria="Procedure reviewed by an architect and linked to change CHG-ACE-001.",
        title="Review the cluster rollback procedure",
        description="Architect review before the CHG-ACE-001 change window.",
        required_role=AccessRole.objects.get(pk="SERVICE_ARCHITECT"),
        start_date=context.today,
        due_date=context.today + timedelta(days=5),
    )
    handover = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=project_delivery,
        title="Prepare assisted transition",
        position=4,
        acceptance_criteria="Support team ready to receive the environment.",
    )
    handover_task = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=handover,
        title="Review guidance with support",
        position=1,
        start_date=context.today,
        due_date=context.today + timedelta(days=10),
        acceptance_criteria="Guidance reviewed and questions recorded.",
    )
    add_checklist_item(actor=bruno, task=handover_task, title="Confirm access to the operational procedure")
    portal_acceptance = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=validation,
        title="Portal redundancy acceptance",
        structure_type="MILESTONE",
        position=3,
        start_date=context.today + timedelta(days=35),
        due_date=context.today + timedelta(days=35),
        description="Operational go-live decision after the recovery exercise.",
        acceptance_criteria="User departments and ICT approve minutes containing RTO/RPO results.",
    )
    _save_reviewed_dependency(actor=admin, predecessor=tasks[1], successor=tasks[4], lag=1)
    _save_reviewed_dependency(actor=admin, predecessor=tasks[2], successor=tasks[4])
    _save_reviewed_dependency(actor=admin, predecessor=tasks[4], successor=portal_acceptance)
    _seed_project_records(
        context,
        project,
        delivery=infrastructure,
        estimated="80000.00",
        actual="32000.00",
        scope="Deploy a second node, replication, and connectivity, and validate portal recovery.",
        risk_title="Supplier connectivity authorization delay",
        risk_response="Escalate authorization through the contract inspector and test the route before acceptance.",
    )
    training = create_project(
        actor=admin,
        code="ACE-PRJ-02",
        products=[context.product],
        title="Service recovery training",
        description="Prepare training under ACE-PESSOAL-01 for redundant environment operations.",
        manager=bruno,
        unit=context.units["TIC"],
        planned_start=context.today + timedelta(days=15),
        planned_end=context.today + timedelta(days=60),
        institutional_objective=context.institutional_objective_version.objective,
    )

    PlanningActionProjectLink.objects.create(
        action=action,
        project=training,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, training),
    )
    training_delivery = update_task(
        actor=admin,
        task=training.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Team trained in service recovery",
        acceptance_criteria="Workshop completed and operator independence assessed.",
    )
    preparation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=1,
        parent=training_delivery,
        title="Training preparation",
        description="Organize the instructor, lab, materials, and participants.",
        acceptance_criteria="Lab tested and materials approved by operations.",
    )
    execution = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=2,
        parent=training_delivery,
        title="Training execution and assessment",
        description="Run a practical workshop and assess operator independence.",
        acceptance_criteria="Participants execute the recovery procedure and record the assessment.",
    )
    organization = create_task(
        actor=admin,
        project=training,
        parent=preparation,
        position=1,
        acceptance_criteria="Instructor confirmed, participants invited, and lab reserved.",
        assignee=bruno,
        title="Organize service recovery training",
        description="Define the instructor, participants, and lab for action ACE-PESSOAL-01.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=7),
    )

    material = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=2,
        title="Prepare the lab and recovery procedure",
        description="Reproduce the redundant environment in the lab and review exercise procedures.",
        acceptance_criteria="Procedure executed fully in the lab without production access.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=12),
    )
    ready = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=3,
        title="Training readiness approved",
        structure_type="MILESTONE",
        start_date=training.planned_start + timedelta(days=15),
        due_date=training.planned_start + timedelta(days=15),
        description="Verify infrastructure, content, and participant availability.",
        acceptance_criteria="Manager approves materials, lab, and participant list.",
    )
    workshop = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=1,
        title="Run the service recovery workshop",
        description="Simulate primary node failure, failover, and restoration in the lab.",
        acceptance_criteria="Attendance recorded and each participant completes the practical exercise.",
        start_date=training.planned_start + timedelta(days=18),
        due_date=training.planned_start + timedelta(days=22),
    )
    evaluation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=2,
        title="Consolidate operator assessments",
        description="Consolidate exercise results and identify further training needs.",
        acceptance_criteria="At least 80% of participants recover the service without assistance.",
        start_date=training.planned_start + timedelta(days=25),
        due_date=training.planned_start + timedelta(days=30),
    )
    finished = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=3,
        title="Team qualified for recovery",
        structure_type="MILESTONE",
        description="Training accepted by the manager and operations team.",
        acceptance_criteria="Assessment report approved and materials provided to support.",
        start_date=training.planned_end,
        due_date=training.planned_end,
    )
    _save_reviewed_dependency(actor=admin, predecessor=organization, successor=material, dependency_type="SS")
    for predecessor, successor in (
        (organization, ready),
        (material, ready),
        (ready, workshop),
        (workshop, evaluation),
        (evaluation, finished),
    ):
        _save_reviewed_dependency(actor=admin, predecessor=predecessor, successor=successor)
    _seed_project_records(
        context,
        training,
        delivery=preparation,
        estimated="12000.00",
        actual="0.00",
        scope="Prepare the lab, train operators, and assess service recovery in a practical workshop.",
        risk_title="Operator unavailability during the workshop",
        risk_response="Reserve schedules early and split participants into groups with operational coverage.",
    )

    _seed_scrum_software(context)


def _seed_scrum_software(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    project = create_project(
        actor=admin,
        code="ACE-PRJ-03",
        title="Service Portal Development",
        description="Develop portal software incrementally: authentication, requests, notifications, and digital service tracking.",
        manager=bruno,
        manager_role="SCRUM_MASTER",
        products=[context.product],
        approach="SCRUM",
        scrum_enabled=True,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=context.today - timedelta(days=28),
        planned_end=context.today + timedelta(days=90),
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=PlanningAction.objects.get(code="ACE-ACAO-01"),
        scope_snapshot=execution_scope_snapshot(PlanningAction.objects.get(code="ACE-ACAO-01"), project),
        project=project,
        created_by=admin,
    )
    add_project_member(actor=admin, project=project, user=diego, unit=context.units["TIC"])
    add_project_member(actor=admin, project=project, user=katia, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    sprints = []
    for title, goal, start, end in (
        (
            "Sprint 1 — Portal foundation",
            "Deliver authentication and a tested software foundation.",
            -28,
            -15,
        ),
        (
            "Sprint 2 — Digital requests",
            "Allow request submission and service tracking.",
            -7,
            6,
        ),
        ("Sprint 3 — Service management", "Provide indicators for the management team.", 7, 20),
        ("Sprint 4 — Protocol integration", "Integrate requests with the institutional protocol.", 21, 34),
    ):
        sprints.append(
            save_scrum(
                actor=admin,
                project=project,
                kind="sprints",
                values={
                    "title": title,
                    "goal": goal,
                    "start_date": context.today + timedelta(days=start),
                    "end_date": context.today + timedelta(days=end),
                },
            )
        )
    story_points = {
        "Citizen authentication": 5,
        "Digital service requests": 8,
        "Progress notifications": 5,
        "Team access control": 3,
        "Service dashboard": 8,
        "Protocol integration": 13,
        "Mobile-accessible portal": 5,
        "Service catalog search": 3,
    }
    # Each delivery has implementation and validation work, using the same lifecycle as the UI.
    stories = (
        (
            "Citizen authentication",
            "Citizens log in and out securely; expired sessions require reauthentication.",
            "Implement authentication and sessions",
            "Test login, logout, and expiration",
            0,
            ("done", "done"),
        ),
        (
            "Digital service requests",
            "Citizens submit valid requests and receive tracking numbers.",
            "Implement the request form and API",
            "Validate the request workflow",
            1,
            ("start", "wait"),
        ),
        (
            "Progress notifications",
            "Status changes notify citizens without duplicate messages.",
            "Integrate notification delivery",
            "Test retries and deduplication",
            1,
            ("block", ""),
        ),
        (
            "Team access control",
            "Agents access only requests authorized by their profiles.",
            "Implement profile-based permissions",
            "Validate isolation between profiles",
            1,
            ("done", "done"),
        ),
        (
            "Service dashboard",
            "Managers view request volume and response time by service.",
            "Implement service indicators",
            "Validate dashboard filters and totals",
            2,
            ("", ""),
        ),
        (
            "Protocol integration",
            "Requests generate institutional protocol numbers and support status queries.",
            "Implement the protocol API client",
            "Test the integration contract",
            3,
            ("", ""),
        ),
        (
            "Mobile-accessible portal",
            "Main workflows support keyboards and 390-pixel screens.",
            "Adapt forms for mobile devices",
            "Create a separate native application",
            None,
            ("", "cancel"),
        ),
        (
            "Service catalog search",
            "Citizens find services by name and category, with guidance when no results exist.",
            "Implement service search and filters",
            "Validate relevance and the empty-results state",
            None,
            ("", ""),
        ),
    )
    deliveries = []
    future_tasks = []
    for title, criteria, implementation, validation, sprint_index, actions in stories:
        item = save_scrum(
            actor=admin,
            project=project,
            kind="backlog",
            values={
                "title": title,
                "description": f"Service Portal software increment: {title.lower()}.",
                "acceptance_criteria": criteria,
                # Estimates feed Sprint commitment, burndown and velocity.
                "story_points": story_points[title],
            },
        )
        deliveries.append(item)
        start = (
            sprints[sprint_index].start_date
            if sprint_index is not None
            else context.today + timedelta(days=35)
        )
        end = (
            sprints[sprint_index].end_date if sprint_index is not None else context.today + timedelta(days=48)
        )
        for index, (task_title, action) in enumerate(zip((implementation, validation), actions, strict=True)):
            assignee = diego if index == 0 else katia
            task = create_task(
                actor=admin,
                project=project,
                parent=item.delivery,
                position=index,
                title=task_title,
                description=criteria,
                acceptance_criteria=criteria,
                assignee=assignee,
                start_date=start,
                due_date=end,
                priority="HIGH" if sprint_index == 1 else "NORMAL",
            )
            checklist = add_checklist_item(
                actor=assignee, task=task, title="Record acceptance criteria validation"
            )
            if action == "done":
                toggle_checklist_item(actor=assignee, item=checklist)
            if action in {"done", "wait"}:
                task = transition_task(actor=assignee, task=task, action="start")
            if action:
                note = {
                    "done": "Implementation reviewed and acceptance criteria validated in testing.",
                    "start": "Development in progress with team code review.",
                    "wait": "Awaiting form validation by the service department.",
                    "block": "Awaiting messaging service credentials in acceptance testing.",
                    "cancel": "Native application replaced by the responsive portal without additional installation.",
                }[action]
                task = transition_task(actor=assignee, task=task, action=action, justification=note)
                add_comment(actor=assignee, task=task, body=note)
            if sprint_index in {2, 3}:
                future_tasks.append(task)
        if sprint_index is not None:
            scrum_action(
                actor=admin,
                project=project,
                operation="allocate",
                item=item.pk,
                sprint=sprints[sprint_index].pk,
            )
        if actions == ("done", "done"):
            scrum_action(actor=admin, project=project, operation="complete", item=item.pk)
    # Sprint 1 is history: run it as of its last day.
    with patch("work.scrum_services.timezone.localdate", return_value=sprints[0].end_date):
        scrum_action(actor=admin, project=project, operation="start", sprint=sprints[0].pk)
        scrum_action(actor=admin, project=project, operation="close", sprint=sprints[0].pk)
    scrum_action(actor=admin, project=project, operation="start", sprint=sprints[1].pk)
    milestone = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="MILESTONE",
        parent=deliveries[-1].delivery,
        title="Integrated portal version acceptance",
        start_date=context.today + timedelta(days=40),
        due_date=context.today + timedelta(days=40),
        description="Increment review with the product owner.",
        acceptance_criteria="Requests, permissions, dashboard, and protocol demonstrated and accepted in testing.",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[0],
        successor=future_tasks[1],
        dependency_type="SS",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[2],
        successor=future_tasks[3],
        dependency_type="SS",
    )
    _save_reviewed_dependency(actor=admin, predecessor=future_tasks[3], successor=milestone)
    _seed_project_records(
        context,
        project,
        delivery=deliveries[1].delivery,
        estimated="60000.00",
        actual="18000.00",
        scope="Develop and validate portal increments, prioritized in the backlog and delivered in two-week sprints.",
        risk_title="Protocol API unavailable in acceptance testing",
        risk_response="Validate the API contract in Sprint 3 and reserve integration team support before Sprint 4.",
    )


def _seed_project_records(context, project, *, delivery, estimated, actual, scope, risk_title, risk_response):
    admin = context.users[SEED_OPERATOR_USERNAME]
    save_resource(
        actor=admin,
        project=project,
        kind="charter",
        values={
            "justification": project.description,
            "scope": scope,
            "sponsor": "Information and Communication Technology Directorate",
            "success_criteria": delivery.acceptance_criteria,
        },
    )
    for name, role, expectations in (
        ("ICT coordination", "Sponsor", "Deliveries accepted within the approved deadline and budget."),
        (
            "Operations team",
            "Support owner",
            "Procedures tested and knowledge transferred.",
        ),
        (
            "Portal user departments",
            "Service validator",
            "Service continuity during transition.",
        ),
    ):
        save_resource(
            actor=admin,
            project=project,
            kind="stakeholders",
            values={
                "name": name,
                "role": role,
                "expectations": expectations,
            },
        )
    cost = save_resource(
        actor=admin,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": delivery.title,
            "estimated": Decimal(estimated),
            "actual": Decimal(actual),
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="risks",
        values={
            "title": risk_title,
            "assessment": "Medium probability and high impact: may delay delivery acceptance.",
            "response": risk_response,
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="changes",
        values={
            "title": "Additional specialist support reserve",
            "justification": "Request technical support for delivery validation.",
            "scope_impact": "Specialist support during validation while preserving planned deliveries.",
            "schedule_impact": "No date changes; decision required before exercise execution.",
            "cost_impact": "Proposed increase of BRL 2,000.00, subject to manager approval.",
            "cost": cost,
            "proposed_estimated": Decimal(estimated) + Decimal("2000.00"),
        },
    )
    create_baseline(
        actor=admin,
        project=project,
        title="Reference acceptance schedule",
        justification="Record the WBS, milestones, and dependencies to compare project execution.",
    )


# Default templates let contract managers start renewal and procurement flows from the record.
FLOW_TEMPLATES = {
    "contract-renewal": (
        "Standard contract renewal",
        (
            ("ASSESS", "Assess the renewal need and supplier performance", 5),
            ("PRICES", "Collect price research", 10),
            ("LEGAL", "Obtain the legal opinion", 5),
            ("SIGN", "Sign the addendum", 3),
        ),
    ),
    "procurement": (
        "Standard procurement",
        (
            ("STUDY", "Prepare the preliminary technical study", 10),
            ("TERMS", "Approve the terms of reference", 5),
            ("NOTICE", "Publish the notice and receive bids", 15),
            ("AWARD", "Award and sign the contract", 10),
        ),
    ),
}


def _seed_flows_and_pools(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    contract_manager = AccessRole.objects.get(code=Role.CONTRACT_MANAGER)
    for flow_type, (name, steps) in FLOW_TEMPLATES.items():
        template = FlowTemplate(
            flow_type=flow_type,
            name=name,
            description="Synthetic acceptance template; each step is claimed by a contract manager.",
            safety_margin_days=5,
            is_default=True,
            active=True,
        )
        rows = [
            {
                "instance": FlowTemplateStep(
                    position=position,
                    code=code,
                    title=title,
                    required_role=contract_manager,
                    duration_days=days,
                ),
                "predecessors": "",
            }
            for position, (code, title, days) in enumerate(steps, start=1)
        ]
        save_template(template, rows)
    # Unassigned work with a functional requirement can be claimed from the task pools.
    # Policies match the task unit exactly (work.permissions.task_pool_policy).
    for unit_code in ("TIC", "ADM"):
        for role in (Role.SERVICE_ARCHITECT, Role.CONTRACT_MANAGER):
            configure_pool_policy(
                actor=admin,
                unit=context.units[unit_code],
                required_role=AccessRole.objects.get(code=role),
                self_claim_enabled=True,
            )


def _seed_monitoring(context: SyntheticContext) -> None:
    bruno = context.users["bruno.governanca"]
    admin = context.users[SEED_OPERATOR_USERNAME]
    revision = context.planning_plan.current_revision
    action = PlanningAction.objects.get(plan_revision=revision, code="ACE-ACAO-01")
    objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=revision)
    commitment = PlanningIndicatorCommitment.objects.get(plan_revision=revision)
    budget = PlanningBudgetItem.objects.get(plan_revision=revision)
    risk = PlanningRisk.objects.get(plan_revision=revision)
    # Use the last closed month and reuse the contractual measurement: one source of truth.
    measurement = IndicatorMeasurement.objects.get(source_reference="MON-ACE-001")
    period = revision.monitoring_periods.get(
        period_start=measurement.period_start,
        period_end=measurement.period_end,
    )
    _checked(
        PlanningObjectiveUpdate,
        period=period,
        objective_version=objective,
        status=ObjectiveStatus.AT_RISK,
        progress_percent=62,
        narrative="Availability of 99.7%, below the 99.9% target; redundancy still being deployed.",
        deviation_reason="Redundancy work delivered but not yet reflected in the approved measurement.",
        updated_by=bruno,
    )
    _checked(
        PlanningActionUpdate,
        period=period,
        action=action,
        status="AT_RISK",
        progress_percent=62,
        narrative="Partial deployment; second-node connectivity pending and recovery above RTO.",
        updated_by=bruno,
    )
    set_planning_indicator_measurement(
        period,
        bruno,
        commitment=commitment,
        existing_measurement=measurement,
        narrative="Approved cloud contract performance measurement, including a BRL 500.00 deduction.",
    )
    _checked(
        PlanningBudgetExecution,
        period=period,
        budget_item=budget,
        committed_amount=Decimal("70000.00"),
        executed_amount=Decimal("40000.00"),
        narrative="Financial commitment and execution for redundancy deployment in this period.",
        updated_by=bruno,
    )
    _checked(
        PlanningRiskUpdate,
        period=period,
        risk=risk,
        status="TREATING",
        probability=3,
        impact=4,
        narrative="Connectivity authorization pending; supplier contacted to protect the schedule.",
        updated_by=bruno,
    )
    review = _checked(
        PlanningManagementReview,
        period=period,
        action=action,
        has_deviation=True,
        analysis="Availability below target and partial recovery in the continuity exercise.",
        disposition="CORRECT",
        rationale="Correct supplier escalation and repeat the exercise.",
        updated_by=bruno,
    )
    task = Task.objects.get(project__code="ACE-PRJ-01", title="Repeat the portal recovery exercise")
    _checked(
        PlanningImprovement,
        review=review,
        task=task,
        owner=task.assignee,
        due_date=task.due_date,
        description=task.description,
    )
    period = submit_monitoring_period(period, bruno, admin)
    decide_monitoring_period(
        period,
        admin,
        outcome=PlanningDecisionOutcome.APPROVED,
        reference="CGTIC-ACE-MON-01",
        decided_on=context.today,
        opinion="Results acknowledged; implement the correction and verify RTO/RPO.",
        evidence_url="https://sei.example.invalid/decisoes/ace-monitoramento-01",
    )


def _seed_operations(context: SyntheticContext) -> None:
    elena = context.users["elena.contratos"]
    content = (
        "number;year;supplier_name;tax_id;tax_country;object;unit;status;phase;"
        "manager;manager_registration;technical_reviewer;technical_reviewer_registration;start_date;end_date;value\n"
        f"ACE-IMP-001;{context.today.year};[ACE] Imported supplier;{_cnpj('423456780001')};BR;"
        "Service imported through the acceptance spreadsheet;TIC;NORMAL;EXECUTION;"
        f"Elena Contratos;ACE-1005;João Multifuncão;ACE-1010;"
        f"{date(context.today.year, 1, 1).isoformat()};"
        f"{date(context.today.year + 1, 1, 1).isoformat()};125000.00\n"
    ).encode()
    batch = stage_csv(content, "acceptance-contracts.csv", elena)
    confirm_import(batch)
    export = ExportRequest.objects.create(
        requested_by=elena,
        format=ExportFormat.CSV,
        resource="CONTRACTS",
        parameters={"scenario": "acceptance"},
    )
    generate_export(export)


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


def _created_id(result, item_type: str) -> str:
    if isinstance(result, dict):
        value = result.get("id")
    elif isinstance(result, list) and result and isinstance(result[0], dict):
        value = result[0].get("id")
    else:
        value = None
    if not value:
        raise CommandError(f"GLPI did not return the ID of record {item_type} created: {result!r}")
    return str(value)


def _glpi_named(client, item_type: str, name: str, payload: dict) -> str:
    for item in client.list(item_type, start=0, limit=500):
        if str(item.get("name") or "") == name:
            return str(item["id"])
    return _created_id(client.create(item_type, {"name": name, **payload}), item_type)


def _bind_acceptance_mapping(
    connection: GLPIConnection,
    entity_type: str,
    external_type: str,
    external_id: str,
    local_id,
) -> ExternalMapping:
    owned_elsewhere = (
        ExternalMapping.objects.filter(entity_type=entity_type, local_id=local_id)
        .exclude(
            connection=connection,
            external_type=external_type,
            external_id=external_id,
        )
        .exists()
    )
    if owned_elsewhere:
        raise CommandError(f"Local record {entity_type}:{local_id} already belongs to another GLPI mapping.")
    mapping, _created = ExternalMapping.objects.get_or_create(
        connection=connection,
        external_type=external_type,
        external_id=external_id,
        defaults={"entity_type": entity_type, "local_id": local_id},
    )
    if mapping.entity_type != entity_type or (mapping.local_id is not None and mapping.local_id != local_id):
        raise CommandError(f"GLPI identifier {external_type}:{external_id} already has another local link.")
    if mapping.local_id is None:
        mapping.local_id = local_id
        mapping.save(update_fields=["local_id", "updated_at"])
    return mapping


def _seed_glpi(context: SyntheticContext) -> None:
    connection = GLPIConnection.objects.get(name=GLPI_CONNECTION_NAME, enabled=True)
    client = client_for(connection)
    ids: dict[str, str] = {}
    try:
        for key, supplier in context.suppliers.items():
            external_id = _glpi_named(
                client,
                "Supplier",
                supplier.legal_name,
                {
                    "comment": supplier.trade_name,
                    "registration_number": supplier.tax_id,
                    "is_deleted": False,
                },
            )
            ids[f"supplier:{key}"] = external_id
            _bind_acceptance_mapping(
                connection,
                ExternalEntityType.SUPPLIER,
                "Supplier",
                external_id,
                supplier.pk,
            )
        for key, label, item_type in (
            ("computer", "[ACE] Application server 01", "Computer"),
            ("network", "[ACE] Network load balancer", "NetworkEquipment"),
            ("appliance", "[ACE] Credential vault", "Appliance"),
            ("software", "[ACE] Protocol Platform", "Software"),
        ):
            ids[f"ci:{key}"] = _glpi_named(client, item_type, label, {})
        for key, contract in context.contracts.items():
            instrument = contract.instruments.filter(instrument_type=InstrumentType.ORIGINAL).first()
            external_name = f"[ACE] {contract.display_number} — {contract.object}"[:255]
            existing = next(
                (
                    item
                    for item in client.list("Contract", start=0, limit=500)
                    if str(item.get("num") or "") == contract.display_number
                ),
                None,
            )
            if existing:
                external_id = str(existing["id"])
            else:
                external_id = _created_id(
                    client.create(
                        "Contract",
                        {
                            "name": external_name,
                            "num": contract.display_number,
                            "begin_date": instrument.start_date.isoformat()
                            if instrument and instrument.start_date
                            else None,
                            "duration": (
                                (instrument.end_date.year - instrument.start_date.year) * 12
                                + instrument.end_date.month
                                - instrument.start_date.month
                                if instrument and instrument.start_date and instrument.end_date
                                else None
                            ),
                            "cost": str(contract.current_value or "0"),
                            "suppliers_id": ids[
                                "supplier:conflict"
                                if key == "conflict"
                                else ("supplier:support" if key == "renewing" else "supplier:cloud")
                            ],
                            "is_deleted": contract.status == ContractStatus.CLOSED,
                        },
                    ),
                    "Contract",
                )
            ids[f"contract:{key}"] = external_id
            _bind_acceptance_mapping(
                connection,
                ExternalEntityType.CONTRACT,
                "Contract",
                external_id,
                contract.pk,
            )
        links = client.list("Contract_Item", start=0, limit=500)
        if not any(
            str(item.get("contracts_id")) == ids["contract:normal"]
            and str(item.get("items_id")) == ids["ci:computer"]
            and str(item.get("itemtype")) == "Computer"
            for item in links
        ):
            client.create(
                "Contract_Item",
                {
                    "contracts_id": ids["contract:normal"],
                    "items_id": ids["ci:computer"],
                    "itemtype": "Computer",
                },
            )
        ids["ticket"] = _glpi_named(
            client,
            "Ticket",
            "[ACE] Intermittent portal slowness",
            {"content": "Synthetic ticket related to the demonstration public service.", "status": 2},
        )
        ids["change"] = _glpi_named(
            client,
            "Change",
            "[ACE] Application cluster update",
            {"content": "Synthetic change with documented window and rollback.", "status": 2},
        )
    finally:
        close_client(client)
    sync_connection({"connection_id": str(connection.pk)})
    for item_type, external_id in (("Ticket", ids["ticket"]), ("Change", ids["change"])):
        event = WebhookEvent.objects.create(
            connection=connection,
            delivery_id=f"acceptance-{item_type.lower()}-{external_id}",
            payload={"itemtype": item_type, "id": external_id},
        )
        process_webhook({"event_id": event.pk})
    failed = WebhookEvent.objects.create(
        connection=connection,
        delivery_id="acceptance-intentional-invalid-payload",
        payload={"scenario": "diagnostic-state"},
    )
    try:
        process_webhook({"event_id": failed.pk})
    except ValueError:
        pass
    failed.refresh_from_db()
    if failed.state != WebhookState.FAILED:
        raise CommandError("The diagnostic webhook was not recorded as failed.")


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
    failures = {key: (minimum, counts[key]) for key, minimum in minimums.items() if counts[key] < minimum}
    if counts["planning_cycles"] != 1:
        failures["planning_cycles"] = (1, counts["planning_cycles"])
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
