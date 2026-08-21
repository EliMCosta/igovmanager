from rest_framework.routers import DefaultRouter

from governance.api import (
    AssignmentViewSet,
    ChangeAssessmentViewSet,
    ContinuityExerciseViewSet,
    ContinuityPlanViewSet,
    ContractObligationViewSet,
    ContractPerformanceReviewViewSet,
    ContractViewSet,
    FinancialEntryViewSet,
    GovernanceBodyViewSet,
    GovernanceDecisionViewSet,
    GovernanceObjectiveViewSet,
    GovernanceRiskViewSet,
    ImportBatchViewSet,
    IndicatorMeasurementViewSet,
    InstrumentViewSet,
    ITProcessViewSet,
    NormativeInstrumentViewSet,
    NormativeRevisionViewSet,
    OrganizationUnitViewSet,
    PerformanceIndicatorViewSet,
    PublicationViewSet,
    ReferenceValueViewSet,
    ResponsibleViewSet,
    RoleAssignmentViewSet,
    ServiceViewSet,
    SupplierEvaluationViewSet,
    SupplierViewSet,
    TopologyEdgeViewSet,
    TopologyNodeViewSet,
)

router = DefaultRouter()
router.register("servicos", ServiceViewSet)
router.register("processos", ITProcessViewSet)
router.register("fornecedores", SupplierViewSet)
router.register("contratos", ContractViewSet)
router.register("instrumentos", InstrumentViewSet)
router.register("responsaveis-contratuais", AssignmentViewSet)
router.register("financeiro", FinancialEntryViewSet)
router.register("obrigacoes-contratuais", ContractObligationViewSet)
router.register("fiscalizacoes-contratuais", ContractPerformanceReviewViewSet)
router.register("governanca/objetivos", GovernanceObjectiveViewSet)
router.register("governanca/decisoes", GovernanceDecisionViewSet)
router.register("governanca/instancias", GovernanceBodyViewSet)
router.register("governanca/normativos", NormativeInstrumentViewSet)
router.register("governanca/normativos-revisoes", NormativeRevisionViewSet)
router.register("governanca/riscos", GovernanceRiskViewSet)
router.register("governanca/indicadores", PerformanceIndicatorViewSet)
router.register("governanca/medicoes", IndicatorMeasurementViewSet)
router.register("governanca/mudancas", ChangeAssessmentViewSet)
router.register("governanca/continuidade/planos", ContinuityPlanViewSet)
router.register("governanca/continuidade/exercicios", ContinuityExerciseViewSet)
router.register("governanca/avaliacoes-fornecedores", SupplierEvaluationViewSet)
router.register("cadastros/unidades", OrganizationUnitViewSet)
router.register("cadastros/responsaveis", ResponsibleViewSet, basename="responsible")
router.register("cadastros/papeis", RoleAssignmentViewSet)
router.register("cadastros/valores", ReferenceValueViewSet)
router.register("topologia/nos", TopologyNodeViewSet)
router.register("topologia/relacoes", TopologyEdgeViewSet)
router.register("publicacoes", PublicationViewSet)
router.register("importacoes", ImportBatchViewSet)

urlpatterns = router.urls
