from rest_framework.routers import DefaultRouter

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

router = DefaultRouter()
router.register("governanca/programas-riscos", RiskProgramViewSet, basename="risk-program")
router.register("governanca/encaminhamentos-riscos", RiskReferralViewSet, basename="risk-referral")
router.register("governanca/relatorios-grc", GRCReportViewSet, basename="grc-report")
router.register("governanca/modelos-relatorios-grc", GRCReportProfileViewSet, basename="grc-report-profile")
router.register("governanca/planejamento/anexos", PlanningAnnexViewSet)
router.register("governanca/planejamento/propostas-melhoria", PlanningProposalViewSet)
router.register("governanca/planejamento/compromissos-gestao", PlanningCommitmentViewSet)
router.register("governanca/planejamento/autorizacoes", PlanningAuthorizationViewSet)
router.register("governanca/planejamento/analises-pdca", PlanningReviewViewSet)
router.register("governanca/planejamento/melhorias", PlanningImprovementViewSet)
router.register("governanca/planejamento/pdca", PlanningPDCAViewSet, basename="planning-pdca")
router.register("servicos", ServiceViewSet)
router.register("produtos", ProductViewSet)
router.register("aplicacoes", ApplicationViewSet)
router.register("itens-configuracao", ConfigurationItemViewSet)
router.register("processos", ITProcessViewSet)
router.register("fornecedores", SupplierViewSet)
router.register("contratos", ContractViewSet)
router.register("instrumentos", InstrumentViewSet)
router.register("responsaveis-contratuais", AssignmentViewSet)
router.register("financeiro", FinancialEntryViewSet)
router.register("obrigacoes-contratuais", ContractObligationViewSet)
router.register("fiscalizacoes-contratuais", ContractPerformanceReviewViewSet)
router.register("governanca/decisoes", GovernanceDecisionViewSet)
router.register("governanca/instancias", GovernanceBodyViewSet)
router.register(
    "governanca/documentos-direcionadores/revisoes",
    GuidingDocumentRevisionViewSet,
)
router.register(
    "governanca/documentos-direcionadores/objetivos-institucionais",
    InstitutionalObjectiveViewSet,
)
router.register(
    "governanca/documentos-direcionadores/objetivos-institucionais-versoes",
    InstitutionalObjectiveVersionViewSet,
)
router.register(
    "governanca/documentos-direcionadores/temas-institucionais",
    InstitutionalThemeViewSet,
)
router.register(
    "governanca/documentos-direcionadores/metas-institucionais",
    InstitutionalIndicatorTargetViewSet,
)
router.register("governanca/documentos-direcionadores", GuidingDocumentViewSet)
router.register("governanca/riscos", GovernanceRiskViewSet)
router.register("governanca/politicas-risco", RiskPolicyViewSet, basename="risk-policy")
router.register("governanca/indicadores", PerformanceIndicatorViewSet)
router.register("governanca/medicoes", IndicatorMeasurementViewSet)
router.register("governanca/mudancas", ChangeAssessmentViewSet)
router.register("governanca/continuidade/planos", ContinuityPlanViewSet)
router.register("governanca/continuidade/exercicios", ContinuityExerciseViewSet)
router.register("governanca/avaliacoes-fornecedores", SupplierEvaluationViewSet)
router.register(
    "governanca/planejamento/revisoes-base",
    PlanningFoundationRevisionViewSet,
)
router.register("governanca/planejamento/campanhas", PlanningNeedCampaignViewSet)
router.register("governanca/planejamento/equipe", PlanningTeamMemberViewSet)
router.register("governanca/planejamento/referencias", PlanningReferenceDocumentViewSet)
router.register(
    "governanca/planejamento/documentos-direcionadores",
    PlanningGuidingDocumentViewSet,
)
router.register("governanca/planejamento/principios", PlanningPrincipleViewSet)
router.register("governanca/planejamento/swot", PlanningSWOTItemViewSet)
router.register("governanca/planejamento/secoes-base", PlanningFoundationSectionViewSet)
router.register("governanca/planejamento/criterios", PlanningPriorityCriterionViewSet)
router.register("governanca/planejamento/planos", ICTPlanViewSet)
router.register(
    "governanca/planejamento/revisoes-planos",
    ICTPlanRevisionViewSet,
)
router.register("governanca/planejamento/necessidades", PlanningNeedViewSet)
router.register("governanca/planejamento/objetivos-tic", ICTStrategicObjectiveViewSet)
router.register("governanca/planejamento/acoes", PlanningActionViewSet)
router.register("governanca/planejamento/temas", PlanningStrategicThemeViewSet)
router.register(
    "governanca/planejamento/objetivos-tic-versoes",
    ICTStrategicObjectiveVersionViewSet,
)
router.register(
    "governanca/planejamento/alinhamentos-oei-oetic",
    ICTObjectiveAlignmentViewSet,
)
router.register(
    "governanca/planejamento/alinhamentos-necessidades-oei",
    PlanningNeedAlignmentViewSet,
)
router.register(
    "governanca/planejamento/compromissos-indicadores",
    PlanningIndicatorCommitmentViewSet,
)
router.register("governanca/planejamento/metas", PlanningGoalViewSet)
router.register("governanca/planejamento/marcos", PlanningMilestoneViewSet)
router.register("governanca/planejamento/pessoal", PlanningPersonnelActionViewSet)
router.register("governanca/planejamento/orcamento", PlanningBudgetItemViewSet)
router.register(
    "governanca/planejamento/fatores-criticos",
    PlanningCriticalSuccessFactorViewSet,
)
router.register("governanca/planejamento/riscos", PlanningRiskViewSet)
router.register("governanca/planejamento/secoes-plano", PlanningPlanSectionViewSet)
router.register(
    "governanca/planejamento/periodos",
    PlanningMonitoringPeriodViewSet,
)
router.register("governanca/planejamento", PlanningCycleViewSet)
router.register("configuracoes/capacidades", CapabilityViewSet)
router.register("configuracoes/papeis", AccessRoleViewSet)
router.register("configuracoes/atribuicoes", RoleAssignmentViewSet)
router.register("configuracoes/segregacao", SegregationRuleViewSet, basename="segregation-rule")
router.register("configuracoes/usuarios", ResponsibleViewSet, basename="responsible")
router.register("configuracoes/unidades", OrganizationUnitViewSet)
router.register("configuracoes/listas", ReferenceValueViewSet)
router.register("topologia/nos", TopologyNodeViewSet)
router.register("topologia/relacoes", TopologyEdgeViewSet)
router.register("publicacoes", PublicationViewSet)
router.register("importacoes", ImportBatchViewSet)

router.register("governanca/planejamento/destinacoes", PlanningNeedDispositionViewSet)

from . import release_api  # noqa: E402

router.register("versoes", release_api.VersionViewSet, basename="versoes")
router.register("dependencias-versoes", release_api.DependencyViewSet, basename="dependencias-versoes")
router.register("documentos-tecnicos", release_api.TechnicalDocumentViewSet, basename="documentos-tecnicos")
router.register("releases", release_api.ReleaseViewSet, basename="releases")
router.register("itens-release", release_api.ReleaseItemViewSet, basename="itens-release")
router.register("etapas-release", release_api.ReleaseStageViewSet, basename="etapas-release")
router.register("itens-etapa-release", release_api.StageItemViewSet, basename="itens-etapa-release")
router.register("destinos-release", release_api.DeploymentTargetViewSet, basename="destinos-release")
router.register("situacao-versoes", release_api.DeploymentStateViewSet, basename="situacao-versoes")
router.register("execucoes-release", release_api.ReleaseExecutionViewSet, basename="execucoes-release")
router.register("executores-release", release_api.ReleaseExecutorViewSet, basename="executores-release")
router.register("projetos-versoes", release_api.VersionProjectViewSet, basename="projetos-versoes")
router.register("entregas-release", release_api.ReleaseDeliveryViewSet, basename="entregas-release")

urlpatterns = router.urls
