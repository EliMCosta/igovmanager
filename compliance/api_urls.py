from rest_framework.routers import DefaultRouter

from compliance.api import (
    AssessmentViewSet,
    BaselineRequirementViewSet,
    BaselineViewSet,
    CampaignViewSet,
    CatalogImportViewSet,
    CatalogReleaseViewSet,
    ControlResponsibilityViewSet,
    ControlViewSet,
    DirectControlViewSet,
    DomainViewSet,
    EvidenceViewSet,
    ExceptionViewSet,
    ExternalAuditDiligenceArtifactViewSet,
    ExternalAuditDiligenceExtensionViewSet,
    ExternalAuditDiligenceResponseViewSet,
    ExternalAuditDiligenceViewSet,
    ExternalAuditEngagementViewSet,
    ExternalAuditReportViewSet,
    FindingActionViewSet,
    FindingDeadlineExtensionViewSet,
    FindingResponseViewSet,
    FindingViewSet,
    ProgramControlViewSet,
    ProgramViewSet,
    ReferenceSourceViewSet,
    ReportViewSet,
    TestExecutionViewSet,
    TestViewSet,
)
from compliance.review_api import FindingDispositionViewSet, ProcedureRevisionViewSet

router = DefaultRouter()
router.register("revisoes-procedimentos", ProcedureRevisionViewSet, basename="procedure-revision")
router.register("destinacoes-achados", FindingDispositionViewSet, basename="finding-disposition")
router.register("catalogos", CatalogReleaseViewSet)
router.register("dominios", DomainViewSet)
router.register("controles", ControlViewSet, basename="compliance-control")
router.register("fontes", ReferenceSourceViewSet, basename="compliance-source")
router.register("programas", ProgramViewSet, basename="compliance-program")
router.register("baselines", BaselineViewSet, basename="compliance-baseline")
router.register("requisitos-baseline", BaselineRequirementViewSet, basename="compliance-requirement")
router.register("controles-diretos", DirectControlViewSet, basename="compliance-direct-control")
router.register("controles-programa", ProgramControlViewSet, basename="compliance-program-control")
router.register("responsabilidades", ControlResponsibilityViewSet, basename="compliance-responsibility")
router.register("testes", TestViewSet, basename="compliance-test")
router.register("campanhas", CampaignViewSet, basename="compliance-campaign")
router.register("avaliacoes", AssessmentViewSet, basename="compliance-assessment")
router.register("execucoes-testes", TestExecutionViewSet, basename="compliance-test-execution")
router.register("evidencias", EvidenceViewSet, basename="compliance-evidence")
router.register(
    "auditorias-externas",
    ExternalAuditEngagementViewSet,
    basename="compliance-external-audit-engagement",
)
router.register(
    "diligencias-auditoria",
    ExternalAuditDiligenceViewSet,
    basename="compliance-external-audit-diligence",
)
router.register(
    "documentos-diligencias-auditoria",
    ExternalAuditDiligenceArtifactViewSet,
    basename="compliance-external-audit-diligence-artifact",
)
router.register(
    "respostas-diligencias-auditoria",
    ExternalAuditDiligenceResponseViewSet,
    basename="compliance-external-audit-diligence-response",
)
router.register(
    "prorrogacoes-diligencias-auditoria",
    ExternalAuditDiligenceExtensionViewSet,
    basename="compliance-external-audit-diligence-extension",
)
router.register(
    "relatorios-auditoria", ExternalAuditReportViewSet, basename="compliance-external-report"
)
router.register("achados", FindingViewSet, basename="compliance-finding")
router.register("providencias-achados", FindingActionViewSet, basename="compliance-finding-action")
router.register("respostas-achados", FindingResponseViewSet, basename="compliance-finding-response")
router.register(
    "prorrogacoes-achados",
    FindingDeadlineExtensionViewSet,
    basename="compliance-finding-deadline-extension",
)
router.register("excecoes", ExceptionViewSet, basename="compliance-exception")
router.register("relatorios", ReportViewSet, basename="compliance-report")
router.register("importacoes", CatalogImportViewSet, basename="compliance-import")

urlpatterns = router.urls
