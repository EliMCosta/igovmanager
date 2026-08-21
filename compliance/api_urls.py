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
    FindingViewSet,
    ProgramControlViewSet,
    ProgramViewSet,
    ReferenceSourceViewSet,
    ReportViewSet,
    TestExecutionViewSet,
    TestViewSet,
)

router = DefaultRouter()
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
router.register("achados", FindingViewSet, basename="compliance-finding")
router.register("excecoes", ExceptionViewSet, basename="compliance-exception")
router.register("relatorios", ReportViewSet, basename="compliance-report")
router.register("importacoes", CatalogImportViewSet, basename="compliance-import")

urlpatterns = router.urls
