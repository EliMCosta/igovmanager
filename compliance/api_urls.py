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
from compliance.translation_api import CatalogTranslationViewSet
from compliance.worklist_api import AwaitingDecisionViewSet, EffectiveControlViewSet, TrackingViewSet
from core.api import Router

router = Router()
router.include_root_view = False
router.register("procedure-revisions", ProcedureRevisionViewSet, basename="procedure-revision")
router.register("finding-dispositions", FindingDispositionViewSet, basename="finding-disposition")
router.register("catalog", CatalogReleaseViewSet)
router.register("domains", DomainViewSet)
router.register("controls", ControlViewSet, basename="compliance-control")
router.register("sources", ReferenceSourceViewSet, basename="compliance-source")
router.register("programs", ProgramViewSet, basename="compliance-program")
router.register("baselines", BaselineViewSet, basename="compliance-baseline")
router.register("baseline-requirements", BaselineRequirementViewSet, basename="compliance-requirement")
router.register("direct-controls", DirectControlViewSet, basename="compliance-direct-control")
router.register("program-controls", ProgramControlViewSet, basename="compliance-program-control")
router.register("responsibilities", ControlResponsibilityViewSet, basename="compliance-responsibility")
router.register("tests", TestViewSet, basename="compliance-test")
router.register("campaigns", CampaignViewSet, basename="compliance-campaign")
router.register("assessments", AssessmentViewSet, basename="compliance-assessment")
router.register("test-executions", TestExecutionViewSet, basename="compliance-test-execution")
router.register("evidence", EvidenceViewSet, basename="compliance-evidence")
router.register(
    "external-audits",
    ExternalAuditEngagementViewSet,
    basename="compliance-external-audit-engagement",
)
router.register(
    "diligences",
    ExternalAuditDiligenceViewSet,
    basename="compliance-external-audit-diligence",
)
router.register(
    "diligence-documents",
    ExternalAuditDiligenceArtifactViewSet,
    basename="compliance-external-audit-diligence-artifact",
)
router.register(
    "diligence-responses",
    ExternalAuditDiligenceResponseViewSet,
    basename="compliance-external-audit-diligence-response",
)
router.register(
    "diligence-extensions",
    ExternalAuditDiligenceExtensionViewSet,
    basename="compliance-external-audit-diligence-extension",
)
router.register("audit-reports", ExternalAuditReportViewSet, basename="compliance-external-report")
router.register("findings", FindingViewSet, basename="compliance-finding")
router.register("actions", FindingActionViewSet, basename="compliance-finding-action")
router.register("finding-responses", FindingResponseViewSet, basename="compliance-finding-response")
router.register(
    "finding-extensions",
    FindingDeadlineExtensionViewSet,
    basename="compliance-finding-deadline-extension",
)
router.register("exceptions", ExceptionViewSet, basename="compliance-exception")
router.register("reports", ReportViewSet, basename="compliance-report")
router.register("imports", CatalogImportViewSet, basename="compliance-import")
router.register(
    "catalog-translations",
    CatalogTranslationViewSet,
    basename="compliance-catalog-translation",
)
# Basenames name the routes as the pages are named, so an explicit scope defaults to the page's coverage.
router.register("tracking", TrackingViewSet, basename="tracking")
router.register("decisions", AwaitingDecisionViewSet, basename="awaiting-decision")
router.register("effective-controls", EffectiveControlViewSet, basename="effective-control")

urlpatterns = router.urls
