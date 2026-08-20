from rest_framework.routers import DefaultRouter

from compliance.api import (
    AssessmentViewSet,
    BaselineSourceViewSet,
    BaselineViewSet,
    CampaignViewSet,
    CatalogImportViewSet,
    CatalogReleaseViewSet,
    ControlViewSet,
    DirectControlViewSet,
    DomainViewSet,
    EvidenceViewSet,
    ExceptionViewSet,
    FindingViewSet,
    ObligationViewSet,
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
router.register("fontes-baseline", BaselineSourceViewSet, basename="compliance-baseline-source")
router.register("controles-diretos", DirectControlViewSet, basename="compliance-direct-control")
router.register("obrigacoes", ObligationViewSet, basename="compliance-obligation")
router.register("controles-programa", ProgramControlViewSet, basename="compliance-program-control")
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
