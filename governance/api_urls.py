from rest_framework.routers import DefaultRouter

from governance import architecture_api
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
for architecture_route, architecture_view in (
    ("architecture-elements", architecture_api.ArchitectureElementViewSet),
    ("architecture-relations", architecture_api.ArchitectureRelationViewSet),
    ("architecture-snapshots", architecture_api.ArchitectureSnapshotViewSet),
    ("architecture-scenarios", architecture_api.ArchitectureScenarioViewSet),
    ("architecture-transitions", architecture_api.ArchitectureTransitionViewSet),
    ("planning-solution-assessments", architecture_api.PlanningSolutionAssessmentViewSet),
    ("planning-procurement-allocations", architecture_api.PlanningProcurementAllocationViewSet),
    ("planning-operational-handovers", architecture_api.PlanningOperationalHandoverViewSet),
):
    router.register(architecture_route, architecture_view, basename=architecture_route)

for resource, viewset in VALUE_VIEWSETS.items():
    router.register(f"governance/planning/value/{resource}", viewset, basename=f"planning-value-{resource}")


for resource, viewset in VIEWSETS.items():
    router.register(f"service-management/{resource}", viewset, basename=f"service-management-{resource}")
router.register("governance/risk-programs", RiskProgramViewSet, basename="risk-program")
router.register("governance/risk-referrals", RiskReferralViewSet, basename="risk-referral")
router.register("governance/grc-reports", GRCReportViewSet, basename="grc-report")
router.register("governance/grc-report-profiles", GRCReportProfileViewSet, basename="grc-report-profile")
router.register("governance/planning/annexes", PlanningAnnexViewSet)
router.register("governance/planning/improvement-proposals", PlanningProposalViewSet)
router.register("governance/planning/management-commitments", PlanningCommitmentViewSet)
router.register("governance/planning/authorizations", PlanningAuthorizationViewSet)
router.register("governance/planning/pdca-reviews", PlanningReviewViewSet)
router.register("governance/planning/improvements", PlanningImprovementViewSet)
router.register("governance/planning/pdca", PlanningPDCAViewSet, basename="planning-pdca")
router.register("services", ServiceViewSet)
router.register("products", ProductViewSet)
router.register("applications", ApplicationViewSet)
router.register("configuration-items", ConfigurationItemViewSet)
router.register("processes", ITProcessViewSet)
router.register("suppliers", SupplierViewSet)
router.register("contracts", ContractViewSet)
router.register("instruments", InstrumentViewSet)
router.register("contract-assignments", AssignmentViewSet)
router.register("financial-entries", FinancialEntryViewSet)
router.register("contract-obligations", ContractObligationViewSet)
router.register("contract-performance-reviews", ContractPerformanceReviewViewSet)
router.register("governance/decisions", GovernanceDecisionViewSet)
router.register("governance/bodies", GovernanceBodyViewSet)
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
router.register("governance/risks", GovernanceRiskViewSet)
router.register("governance/risk-policies", RiskPolicyViewSet, basename="risk-policy")
router.register("governance/indicators", PerformanceIndicatorViewSet)
router.register("governance/measurements", IndicatorMeasurementViewSet)
router.register("governance/changes", ChangeAssessmentViewSet)
router.register("governance/continuity/plans", ContinuityPlanViewSet)
router.register("governance/continuity/exercises", ContinuityExerciseViewSet)
router.register("governance/supplier-evaluations", SupplierEvaluationViewSet)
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
router.register("governance/planning/ict-objectives", ICTStrategicObjectiveViewSet)
router.register("governance/planning/actions", PlanningActionViewSet)
router.register("governance/planning/themes", PlanningStrategicThemeViewSet)
router.register(
    "governance/planning/ict-objective-versions",
    ICTStrategicObjectiveVersionViewSet,
)
router.register(
    "governance/planning/objective-alignments",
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
router.register("topology/nodes", TopologyNodeViewSet)
router.register("topology/relationships", TopologyEdgeViewSet)
router.register("publications", PublicationViewSet)
router.register("imports", ImportBatchViewSet)


from . import release_api  # noqa: E402

router.register("versions", release_api.VersionViewSet, basename="versions")
router.register("version-dependencies", release_api.DependencyViewSet, basename="version-dependencies")
router.register("technical-documents", release_api.TechnicalDocumentViewSet, basename="technical-documents")
router.register("releases", release_api.ReleaseViewSet, basename="releases")
router.register("release-items", release_api.ReleaseItemViewSet, basename="release-items")
router.register("release-stages", release_api.ReleaseStageViewSet, basename="release-stages")
router.register("release-stage-items", release_api.StageItemViewSet, basename="release-stage-items")
router.register("deployment-targets", release_api.DeploymentTargetViewSet, basename="deployment-targets")
router.register("deployment-states", release_api.DeploymentStateViewSet, basename="deployment-states")
router.register("release-executions", release_api.ReleaseExecutionViewSet, basename="release-executions")
router.register("release-executors", release_api.ReleaseExecutorViewSet, basename="release-executors")
router.register("version-projects", release_api.VersionProjectViewSet, basename="version-projects")
router.register("release-deliveries", release_api.ReleaseDeliveryViewSet, basename="release-deliveries")

urlpatterns = router.urls
