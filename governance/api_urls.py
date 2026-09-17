from rest_framework.routers import DefaultRouter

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
    OrganizationUnitViewSet,
    PerformanceIndicatorViewSet,
    PlanningActionViewSet,
    PlanningBudgetItemViewSet,
    PlanningCriticalSuccessFactorViewSet,
    PlanningCycleViewSet,
    PlanningFoundationRevisionViewSet,
    PlanningFoundationSectionViewSet,
    PlanningGoalViewSet,
    PlanningGuidingDocumentViewSet,
    PlanningIndicatorCommitmentViewSet,
    PlanningMilestoneViewSet,
    PlanningMonitoringPeriodViewSet,
    PlanningNeedAlignmentViewSet,
    PlanningNeedCampaignViewSet,
    PlanningNeedDispositionViewSet,
    PlanningNeedViewSet,
    PlanningPersonnelActionViewSet,
    PlanningPlanSectionViewSet,
    PlanningPrincipleViewSet,
    PlanningPriorityCriterionViewSet,
    PlanningReferenceDocumentViewSet,
    PlanningRiskViewSet,
    PlanningStrategicThemeViewSet,
    PlanningSWOTItemViewSet,
    PlanningTeamMemberViewSet,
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

router = DefaultRouter()
router.include_root_view = False
for architecture_route, architecture_view, architecture_basename in (
    (
        "management/architecture/elements",
        architecture_api.ArchitectureElementViewSet,
        "architecture-elements",
    ),
    (
        "management/architecture/relations",
        architecture_api.ArchitectureRelationViewSet,
        "architecture-relations",
    ),
    (
        "management/architecture/snapshots",
        architecture_api.ArchitectureSnapshotViewSet,
        "architecture-snapshots",
    ),
    (
        "management/architecture/scenarios",
        architecture_api.ArchitectureScenarioViewSet,
        "architecture-scenarios",
    ),
    (
        "management/architecture/transitions",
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
router.register("governance/planning/annexes", PlanningAnnexViewSet)
router.register("governance/planning/improvement-proposals", PlanningProposalViewSet)
router.register("governance/planning/management-commitments", PlanningCommitmentViewSet)
router.register("governance/planning/authorizations", PlanningAuthorizationViewSet)
router.register("governance/planning/pdca-reviews", PlanningReviewViewSet)
router.register("governance/planning/improvements", PlanningImprovementViewSet)
router.register("governance/planning/pdca", PlanningPDCAViewSet, basename="planning-pdca")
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
    "governance/planning/foundation-revisions",
    PlanningFoundationRevisionViewSet,
)
router.register("governance/planning/campaigns", PlanningNeedCampaignViewSet)
router.register("governance/planning/team", PlanningTeamMemberViewSet)
router.register("governance/planning/references", PlanningReferenceDocumentViewSet)
router.register(
    "governance/planning/guiding-documents",
    PlanningGuidingDocumentViewSet,
)
router.register("governance/planning/principles", PlanningPrincipleViewSet)
router.register("governance/planning/swot", PlanningSWOTItemViewSet)
router.register("governance/planning/foundation-sections", PlanningFoundationSectionViewSet)
router.register("governance/planning/criteria", PlanningPriorityCriterionViewSet)
router.register("governance/planning/plans", ICTPlanViewSet)
router.register(
    "governance/planning/plan-revisions",
    ICTPlanRevisionViewSet,
)
router.register("governance/planning/needs", PlanningNeedViewSet)
router.register("governance/strategy/ict-objectives", ICTStrategicObjectiveViewSet)
router.register("governance/planning/actions", PlanningActionViewSet)
router.register("governance/strategy/themes", PlanningStrategicThemeViewSet)
router.register(
    "governance/strategy/ict-objective-versions",
    ICTStrategicObjectiveVersionViewSet,
)
router.register(
    "governance/strategy/objective-alignments",
    ICTObjectiveAlignmentViewSet,
)
router.register(
    "governance/planning/need-objective-alignments",
    PlanningNeedAlignmentViewSet,
)
router.register(
    "governance/planning/indicator-commitments",
    PlanningIndicatorCommitmentViewSet,
)
router.register("governance/planning/goals", PlanningGoalViewSet)
router.register("governance/planning/milestones", PlanningMilestoneViewSet)
router.register("governance/planning/personnel", PlanningPersonnelActionViewSet)
router.register("governance/planning/budget", PlanningBudgetItemViewSet)
router.register(
    "governance/planning/critical-factors",
    PlanningCriticalSuccessFactorViewSet,
)
router.register("governance/planning/risks", PlanningRiskViewSet)
router.register("governance/planning/plan-sections", PlanningPlanSectionViewSet)
router.register(
    "governance/planning/periods",
    PlanningMonitoringPeriodViewSet,
)
router.register("governance/planning/dispositions", PlanningNeedDispositionViewSet)
router.register("governance/planning", PlanningCycleViewSet)
router.register("settings/capabilities", CapabilityViewSet)
router.register("settings/roles", AccessRoleViewSet)
router.register("settings/assignments", RoleAssignmentViewSet)
router.register("settings/segregation", SegregationRuleViewSet, basename="segregation-rule")
router.register("settings/users", ResponsibleViewSet, basename="responsible")
router.register("settings/units", OrganizationUnitViewSet)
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
