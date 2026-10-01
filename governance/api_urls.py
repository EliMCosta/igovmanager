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
from governance.finance_api import (
    BudgetAppropriationViewSet,
    BudgetMovementViewSet,
    DirectEntryViewSet,
    FinancialForecastViewSet,
)
from governance.grc_api import (
    GRCReportProfileViewSet,
    GRCReportViewSet,
    RiskProgramViewSet,
    RiskReferralViewSet,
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
from governance.service_management_api import VIEWSETS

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
router.register("management/risk-programs", RiskProgramViewSet, basename="risk-program")
router.register("management/risk-referrals", RiskReferralViewSet, basename="risk-referral")
router.register("management/grc-reports", GRCReportViewSet, basename="grc-report")
router.register("management/grc-report-profiles", GRCReportProfileViewSet, basename="grc-report-profile")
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
router.register("portfolio/processes", ITProcessViewSet)
router.register("portfolio/suppliers", SupplierViewSet)
router.register("portfolio/contracts", ContractViewSet)
router.register("portfolio/instruments", InstrumentViewSet)
router.register("portfolio/contract-assignments", AssignmentViewSet)
router.register("portfolio/financial-entries", FinancialEntryViewSet)
router.register("management/finance/appropriations", BudgetAppropriationViewSet)
router.register("management/finance/movements", BudgetMovementViewSet)
router.register("management/finance/forecasts", FinancialForecastViewSet)
router.register("management/finance/direct-entries", DirectEntryViewSet, basename="finance-direct-entry")
router.register("portfolio/contract-obligations", ContractObligationViewSet)
router.register("portfolio/contract-performance-reviews", ContractPerformanceReviewViewSet)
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
    "governance/guiding-documents/institutional-themes",
    InstitutionalThemeViewSet,
)
router.register(
    "governance/guiding-documents/institutional-targets",
    InstitutionalIndicatorTargetViewSet,
)
router.register("governance/guiding-documents", GuidingDocumentViewSet)
router.register("management/risks", GovernanceRiskViewSet)
router.register("management/risk-policies", RiskPolicyViewSet, basename="risk-policy")
router.register("management/indicators", PerformanceIndicatorViewSet)
router.register("management/measurements", IndicatorMeasurementViewSet)
router.register("management/changes", ChangeAssessmentViewSet)
router.register("management/continuity/plans", ContinuityPlanViewSet)
router.register("management/continuity/exercises", ContinuityExerciseViewSet)
router.register("management/supplier-evaluations", SupplierEvaluationViewSet)
router.register(
    "management/planning/foundation-revisions",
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
    "management/planning/plan-revisions",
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
    "management/planning/periods",
    PlanningMonitoringPeriodViewSet,
)
router.register("management/planning/dispositions", PlanningNeedDispositionViewSet)
router.register("management/planning", PlanningCycleViewSet)
router.register("settings/capabilities", CapabilityViewSet)
router.register("settings/roles", AccessRoleViewSet)
router.register("settings/assignments", RoleAssignmentViewSet)
router.register("settings/segregation", SegregationRuleViewSet, basename="segregation-rule")
router.register("settings/users", ResponsibleViewSet, basename="responsible")
router.register("settings/units", OrganizationUnitViewSet)
router.register("settings/job-positions", JobPositionViewSet)
router.register("settings/positions", PositionViewSet)
router.register("settings/lists", ReferenceValueViewSet)
router.register("management/topology/nodes", TopologyNodeViewSet)
router.register("management/topology/relationships", TopologyEdgeViewSet)
router.register("operation/publications", PublicationViewSet)
router.register("operation/imports", ImportBatchViewSet)


from . import release_api  # noqa: E402

router.register("management/versions", release_api.VersionViewSet, basename="versions")
router.register(
    "management/version-dependencies", release_api.DependencyViewSet, basename="version-dependencies"
)
router.register(
    "management/technical-documents", release_api.TechnicalDocumentViewSet, basename="technical-documents"
)
router.register("management/releases", release_api.ReleaseViewSet, basename="releases")
router.register("management/release-items", release_api.ReleaseItemViewSet, basename="release-items")
router.register("management/release-stages", release_api.ReleaseStageViewSet, basename="release-stages")
router.register(
    "management/release-stage-items", release_api.StageItemViewSet, basename="release-stage-items"
)
router.register(
    "management/deployment-targets", release_api.DeploymentTargetViewSet, basename="deployment-targets"
)
router.register(
    "management/deployment-states", release_api.DeploymentStateViewSet, basename="deployment-states"
)
router.register(
    "management/release-executions", release_api.ReleaseExecutionViewSet, basename="release-executions"
)
router.register(
    "management/release-executors", release_api.ReleaseExecutorViewSet, basename="release-executors"
)
router.register("management/version-projects", release_api.VersionProjectViewSet, basename="version-projects")
router.register(
    "management/release-deliveries", release_api.ReleaseDeliveryViewSet, basename="release-deliveries"
)

for resource, viewset, basename in (
    ("acquisition-catalogs", acquisition_api.CatalogViewSet, "acquisition-catalog"),
    ("acquisition-profiles", acquisition_api.ProfileViewSet, "acquisition-profile"),
    ("acquisition-versions", acquisition_api.VersionViewSet, "acquisition-version"),
    ("acquisition-classifications", acquisition_api.ClassificationViewSet, "acquisition-classification"),
    ("acquisition-catalog-items", acquisition_api.CatalogItemViewSet, "acquisition-catalog-item"),
    ("acquisition-items", acquisition_api.ItemViewSet, "acquisition-item"),
    ("acquisition-compatibilities", acquisition_api.CompatibilityViewSet, "acquisition-compatibility"),
):
    router.register(f"management/{resource}", viewset, basename=basename)

urlpatterns = router.urls
