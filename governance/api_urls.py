from compliance.worklist_api import ControlSearchViewSet
from core.api import Router
from governance import acquisition_api, architecture_api
from governance.api import (
    AccessRoleViewSet,
    ApplicationViewSet,
    AssignmentViewSet,
    CapabilityViewSet,
    ChangeAssessmentViewSet,
    ConfigurationItemViewSet,
    ContinuityExerciseViewSet,
    ContinuityPlanViewSet,
    ContractObligationViewSet,
    ContractPerformanceReviewViewSet,
    ContractViewSet,
    FinancialEntryViewSet,
    GovernanceBodyViewSet,
    GovernanceDecisionViewSet,
    GovernanceRiskViewSet,
    GuidingDocumentRevisionViewSet,
    GuidingDocumentViewSet,
    ICTObjectiveAlignmentViewSet,
    ICTPlanRevisionViewSet,
    ICTPlanViewSet,
    ICTStrategicObjectiveVersionViewSet,
    ICTStrategicObjectiveViewSet,
    ImportBatchViewSet,
    IndicatorMeasurementViewSet,
    InstitutionalIndicatorTargetViewSet,
    InstitutionalObjectiveVersionViewSet,
    InstitutionalObjectiveViewSet,
    InstitutionalThemeViewSet,
    InstrumentViewSet,
    ITProcessViewSet,
    JobPositionViewSet,
    OrganizationUnitViewSet,
    PerformanceIndicatorViewSet,
    PlanningActionViewSet,
    PlanningArtifactViewSet,
    PlanningBudgetItemViewSet,
    PlanningCapabilityAssessmentViewSet,
    PlanningCriticalSuccessFactorViewSet,
    PlanningCycleViewSet,
    PlanningFoundationRevisionViewSet,
    PlanningFoundationSectionViewSet,
    PlanningGoalViewSet,
    PlanningGuidingDocumentViewSet,
    PlanningIndicatorCommitmentViewSet,
    PlanningMaturityAssessmentViewSet,
    PlanningMilestoneViewSet,
    PlanningMonitoringPeriodViewSet,
    PlanningNeedAlignmentViewSet,
    PlanningNeedCampaignViewSet,
    PlanningNeedDispositionViewSet,
    PlanningNeedViewSet,
    PlanningOperationalObjectiveViewSet,
    PlanningPersonnelActionViewSet,
    PlanningPlanSectionViewSet,
    PlanningPrincipleViewSet,
    PlanningPriorityCriterionViewSet,
    PlanningReferenceDocumentViewSet,
    PlanningRiskViewSet,
    PlanningStakeholderViewSet,
    PlanningStrategicThemeViewSet,
    PlanningSWOTItemViewSet,
    PlanningTacticalObjectiveViewSet,
    PlanningTeamMemberViewSet,
    PositionViewSet,
    ProcessIncidentViewSet,
    ProcessInstanceViewSet,
    ProductViewSet,
    PublicationViewSet,
    ReferenceValueViewSet,
    ResponsibleViewSet,
    RiskPolicyViewSet,
    RoleAssignmentViewSet,
    SegregationRuleViewSet,
    ServiceViewSet,
    SupplierEvaluationViewSet,
    SupplierViewSet,
    TopologyEdgeViewSet,
    TopologyNodeViewSet,
)
from governance.bpm_api import (
    ProcessCycleViewSet,
    ProcessDeliveryViewSet,
    ProcessModelRevisionViewSet,
)
from governance.finance_api import (
    BudgetAppropriationViewSet,
    BudgetMovementViewSet,
    DirectEntryViewSet,
    FinanceAccrualViewSet,
    FinanceCarriedOverViewSet,
    FinanceCashViewSet,
    FinanceProjectionExportViewSet,
    FinancialForecastViewSet,
)
from governance.grc_api import (
    GRCReportProfileViewSet,
    GRCReportViewSet,
    RiskProgramViewSet,
    RiskReferralViewSet,
)
from governance.operations_api import (
    AuditEventViewSet,
    EmailServiceSettingsViewSet,
    ExportViewSet,
    GlobalSearchViewSet,
    InstitutionalPageViewSet,
    JobViewSet,
    NotificationViewSet,
)
from governance.pdca_api import (
    PlanningAnnexViewSet,
    PlanningAuthorizationViewSet,
    PlanningCommitmentViewSet,
    PlanningImprovementViewSet,
    PlanningPDCAViewSet,
    PlanningProposalViewSet,
    PlanningReviewViewSet,
)
from governance.planning_value_api import VIEWSETS as VALUE_VIEWSETS
from governance.process_read_api import (
    ProcessConnectorViewSet,
    ProcessExecutionViewSet,
    ProcessMonitoringViewSet,
    ProcessReferenceViewSet,
)
from governance.scf_catalog_api import SCFRiskCatalogViewSet, SCFThreatCatalogViewSet
from governance.service_management_api import VIEWSETS
from governance.topology_api import TopologyMatrixViewSet

router = Router()
router.include_root_view = False
for architecture_route, architecture_view, architecture_basename in (
    (
        "governance/architecture/elements",
        architecture_api.ArchitectureElementViewSet,
        "architecture-elements",
    ),
    (
        "governance/architecture/relations",
        architecture_api.ArchitectureRelationViewSet,
        "architecture-relations",
    ),
    (
        "governance/architecture/snapshots",
        architecture_api.ArchitectureSnapshotViewSet,
        "architecture-snapshots",
    ),
    (
        "governance/architecture/scenarios",
        architecture_api.ArchitectureScenarioViewSet,
        "architecture-scenarios",
    ),
    (
        "governance/architecture/transitions",
        architecture_api.ArchitectureTransitionViewSet,
        "architecture-transitions",
    ),
    ("governance/architecture/graph", architecture_api.ArchitectureGraphViewSet, "architecture-graph"),
    (
        "governance/architecture/matrices",
        architecture_api.ArchitectureMatricesViewSet,
        "architecture-matrices",
    ),
    (
        "management/planning/solution-assessments",
        architecture_api.PlanningSolutionAssessmentViewSet,
        "planning-solution-assessments",
    ),
    (
        "management/planning/procurement-allocations",
        architecture_api.PlanningProcurementAllocationViewSet,
        "planning-procurement-allocations",
    ),
    (
        "management/planning/operational-handovers",
        architecture_api.PlanningOperationalHandoverViewSet,
        "planning-operational-handovers",
    ),
):
    router.register(architecture_route, architecture_view, basename=architecture_basename)

for resource, viewset in VALUE_VIEWSETS.items():
    router.register(f"management/planning/value/{resource}", viewset, basename=f"planning-value-{resource}")


for resource, viewset in VIEWSETS.items():
    router.register(
        f"management/service-management/{resource}", viewset, basename=f"service-management-{resource}"
    )
router.register("operation/audit", AuditEventViewSet, basename="audit-event")
router.register("management/planning/artifacts", PlanningArtifactViewSet, basename="planning-artifact")
router.register(
    "management/finance/projection.xlsx", FinanceProjectionExportViewSet, basename="finance-projection-export"
)
router.register("operation/queue", JobViewSet, basename="job")
router.register("operation/exports", ExportViewSet, basename="export")
router.register("operation/pages", InstitutionalPageViewSet, basename="institutional-page")
router.register("notifications", NotificationViewSet, basename="notification")
router.register("search", GlobalSearchViewSet, basename="global-search")
router.register("management/risks/program", RiskProgramViewSet, basename="risk-program")
router.register("management/risks/catalog/risks", SCFRiskCatalogViewSet, basename="scf-risk-catalog")
router.register("management/risks/catalog/threats", SCFThreatCatalogViewSet, basename="scf-threat-catalog")
router.register("management/risks/policies", RiskPolicyViewSet, basename="risk-policy")
router.register("management/referrals", RiskReferralViewSet, basename="risk-referral")
router.register("management/grc-reports", GRCReportViewSet, basename="grc-report")
router.register("management/report-profiles", GRCReportProfileViewSet, basename="grc-report-profile")
router.register("management/planning/annexes", PlanningAnnexViewSet)
router.register("management/planning/improvement-proposals", PlanningProposalViewSet)
router.register("management/planning/management-commitments", PlanningCommitmentViewSet)
router.register("management/planning/authorizations", PlanningAuthorizationViewSet)
router.register("management/planning/pdca-reviews", PlanningReviewViewSet)
router.register("management/planning/improvements", PlanningImprovementViewSet)
router.register("management/planning/pdca", PlanningPDCAViewSet, basename="planning-pdca")
router.register("portfolio/services", ServiceViewSet)
router.register("portfolio/products", ProductViewSet)
router.register("portfolio/applications", ApplicationViewSet)
router.register("portfolio/configuration-items", ConfigurationItemViewSet)
# Before portfolio/processes, whose detail route would take "monitoring" or "reference" for an id.
router.register("portfolio/processes/monitoring", ProcessMonitoringViewSet, basename="process-monitoring")
router.register("portfolio/processes/connectors", ProcessConnectorViewSet, basename="process-connector")
router.register("portfolio/processes/reference", ProcessReferenceViewSet, basename="process-reference")
router.register("portfolio/processes/executions", ProcessExecutionViewSet, basename="process-execution")
router.register("portfolio/processes/instances", ProcessInstanceViewSet, basename="process-instance")
router.register("portfolio/processes/incidents", ProcessIncidentViewSet, basename="process-incident")
router.register("portfolio/process-cycles", ProcessCycleViewSet, basename="process-cycle")
router.register("portfolio/process-models", ProcessModelRevisionViewSet, basename="process-model")
router.register("portfolio/process-referrals", ProcessDeliveryViewSet, basename="process-referral")
router.register("portfolio/processes", ITProcessViewSet)
router.register("portfolio/suppliers", SupplierViewSet)
router.register("portfolio/contracts/instruments", InstrumentViewSet)
router.register("portfolio/contracts/responsible-people", AssignmentViewSet)
router.register("portfolio/contracts/financial-entries", FinancialEntryViewSet)
router.register("management/finance/appropriations", BudgetAppropriationViewSet)
router.register("management/finance/movements", BudgetMovementViewSet)
router.register("management/finance/forecasts", FinancialForecastViewSet)
router.register("management/finance/entries", DirectEntryViewSet, basename="finance-direct-entry")
router.register("management/finance/accrual", FinanceAccrualViewSet, basename="finance-accrual")
router.register("management/finance/cash", FinanceCashViewSet, basename="finance-cash")
router.register("management/finance/carried-over", FinanceCarriedOverViewSet, basename="finance-carryover")
router.register("governance/controls/search", ControlSearchViewSet, basename="control-search")
router.register("portfolio/contracts/obligations", ContractObligationViewSet)
router.register("portfolio/contracts/performance-reviews", ContractPerformanceReviewViewSet)
router.register("portfolio/contracts", ContractViewSet)
router.register("governance/decisions", GovernanceDecisionViewSet)
router.register("governance/organization/bodies", GovernanceBodyViewSet)
router.register(
    "governance/guiding-documents/revisions",
    GuidingDocumentRevisionViewSet,
)
router.register(
    "governance/guiding-documents/institutional-objectives",
    InstitutionalObjectiveViewSet,
)
router.register(
    "governance/guiding-documents/institutional-objective-versions",
    InstitutionalObjectiveVersionViewSet,
)
router.register(
    "governance/guiding-documents/themes",
    InstitutionalThemeViewSet,
)
router.register(
    "governance/guiding-documents/goals",
    InstitutionalIndicatorTargetViewSet,
)
router.register("governance/guiding-documents", GuidingDocumentViewSet)
router.register("management/risks", GovernanceRiskViewSet)
router.register("management/indicators", PerformanceIndicatorViewSet)
router.register("management/measurements", IndicatorMeasurementViewSet)
router.register("management/changes", ChangeAssessmentViewSet)
router.register("management/continuity/exercises", ContinuityExerciseViewSet)
router.register("management/continuity", ContinuityPlanViewSet)
router.register("management/suppliers/assessments", SupplierEvaluationViewSet)
router.register(
    "management/planning/base",
    PlanningFoundationRevisionViewSet,
)
router.register("management/planning/campaigns", PlanningNeedCampaignViewSet)
router.register("management/planning/team", PlanningTeamMemberViewSet)
router.register("management/planning/references", PlanningReferenceDocumentViewSet)
router.register(
    "management/planning/guiding-documents",
    PlanningGuidingDocumentViewSet,
)
router.register("management/planning/principles", PlanningPrincipleViewSet)
router.register("management/planning/swot", PlanningSWOTItemViewSet)
router.register("management/planning/stakeholders", PlanningStakeholderViewSet)
router.register("management/planning/maturity-assessments", PlanningMaturityAssessmentViewSet)
router.register("management/planning/capability-assessments", PlanningCapabilityAssessmentViewSet)
router.register("management/planning/foundation-sections", PlanningFoundationSectionViewSet)
router.register("management/planning/criteria", PlanningPriorityCriterionViewSet)
router.register("management/planning/plans", ICTPlanViewSet)
router.register(
    "management/planning/revisions",
    ICTPlanRevisionViewSet,
)
router.register("management/planning/needs", PlanningNeedViewSet)
router.register("management/strategy/ict-objectives", ICTStrategicObjectiveViewSet)
router.register("management/planning/actions", PlanningActionViewSet)
router.register("management/strategy/themes", PlanningStrategicThemeViewSet)
router.register(
    "management/strategy/ict-objective-versions",
    ICTStrategicObjectiveVersionViewSet,
)
router.register(
    "management/strategy/objective-alignments",
    ICTObjectiveAlignmentViewSet,
)
router.register(
    "management/planning/need-objective-alignments",
    PlanningNeedAlignmentViewSet,
)
router.register(
    "management/planning/indicator-commitments",
    PlanningIndicatorCommitmentViewSet,
)
router.register("management/planning/tactical-objectives", PlanningTacticalObjectiveViewSet)
router.register("management/planning/operational-objectives", PlanningOperationalObjectiveViewSet)
router.register("management/planning/goals", PlanningGoalViewSet)
router.register("management/planning/milestones", PlanningMilestoneViewSet)
router.register("management/planning/personnel", PlanningPersonnelActionViewSet)
router.register("management/planning/budget", PlanningBudgetItemViewSet)
router.register(
    "management/planning/critical-factors",
    PlanningCriticalSuccessFactorViewSet,
)
router.register("management/planning/risks", PlanningRiskViewSet)
router.register("management/planning/plan-sections", PlanningPlanSectionViewSet)
router.register(
    "management/planning/monitoring",
    PlanningMonitoringPeriodViewSet,
)
router.register("management/planning/dispositions", PlanningNeedDispositionViewSet)
router.register("management/planning/cycles", PlanningCycleViewSet)
router.register("settings/roles/capabilities", CapabilityViewSet)
router.register("settings/roles", AccessRoleViewSet)
router.register("settings/assignments", RoleAssignmentViewSet)
router.register("settings/segregation", SegregationRuleViewSet, basename="segregation-rule")
router.register("settings/users", ResponsibleViewSet, basename="responsible")
router.register("settings/units/positions", PositionViewSet)
router.register("settings/units", OrganizationUnitViewSet)
router.register("settings/job-positions", JobPositionViewSet)
router.register("settings/lists", ReferenceValueViewSet)
router.register("settings/email", EmailServiceSettingsViewSet, basename="email-settings")
router.register("management/topology/inventory", TopologyNodeViewSet)
router.register("management/topology/matrix", TopologyMatrixViewSet, basename="topology-matrix")
router.register("management/topology/relationships", TopologyEdgeViewSet)
router.register("operation/publications", PublicationViewSet)
router.register("operation/imports", ImportBatchViewSet)


from . import release_api  # noqa: E402

for resource, viewset, basename in (
    ("versions", release_api.VersionViewSet, "versions"),
    ("dependencies", release_api.DependencyViewSet, "version-dependencies"),
    ("documents", release_api.TechnicalDocumentViewSet, "technical-documents"),
    ("items", release_api.ReleaseItemViewSet, "release-items"),
    ("stages", release_api.ReleaseStageViewSet, "release-stages"),
    ("stage-items", release_api.StageItemViewSet, "release-stage-items"),
    ("targets", release_api.DeploymentTargetViewSet, "deployment-targets"),
    ("deployment-states", release_api.DeploymentStateViewSet, "deployment-states"),
    ("executions", release_api.ReleaseExecutionViewSet, "release-executions"),
    ("executors", release_api.ReleaseExecutorViewSet, "release-executors"),
    ("projects", release_api.VersionProjectViewSet, "version-projects"),
    ("deliveries", release_api.ReleaseDeliveryViewSet, "release-deliveries"),
):
    router.register(f"management/releases/{resource}", viewset, basename=basename)
router.register("management/releases", release_api.ReleaseViewSet, basename="releases")

for resource, viewset, basename in (
    ("acquisition-catalogs/profiles", acquisition_api.ProfileViewSet, "acquisition-profile"),
    ("acquisition-catalogs/versions", acquisition_api.VersionViewSet, "acquisition-version"),
    (
        "acquisition-catalogs/classifications",
        acquisition_api.ClassificationViewSet,
        "acquisition-classification",
    ),
    ("acquisition-catalogs/items", acquisition_api.CatalogItemViewSet, "acquisition-catalog-item"),
    ("acquisition-catalogs", acquisition_api.CatalogViewSet, "acquisition-catalog"),
    ("acquisition-items/compatibilities", acquisition_api.CompatibilityViewSet, "acquisition-compatibility"),
    ("acquisition-items", acquisition_api.ItemViewSet, "acquisition-item"),
):
    router.register(f"portfolio/{resource}", viewset, basename=basename)

urlpatterns = router.urls
