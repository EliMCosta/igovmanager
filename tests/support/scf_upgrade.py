"""Create a historical pre-builtin state in a disposable migration test database."""

from django.apps import apps

from compliance.models import (
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceSource,
    SCFRiskReference,
    SCFThreatReference,
)


def discard_unreferenced_builtin_test_fixture():
    # This disposable test needs the pre-upgrade state. Production reverse migrations
    # never delete the builtin release. No institutional record exists at this point.
    assert not apps.get_model("compliance", "BaselineRevision").objects.exists()
    release = SCFCatalogRelease.objects.get(is_builtin=True)
    SCFAssessmentObjective.objects.filter(control__release=release).delete()
    SCFControlReferenceMapping.objects.filter(control__release=release).delete()
    SCFReference.objects.filter(source__release=release).delete()
    SCFReferenceSource.objects.filter(release=release).delete()
    for model in (SCFEvidenceRequest, SCFRiskReference, SCFThreatReference):
        model.objects.filter(release=release).delete()
    SCFControl.objects.filter(release=release).update(parent=None)
    SCFControl.objects.filter(release=release).delete()
    SCFDomain.objects.filter(release=release).delete()
    SCFCatalogRelease.objects.filter(pk=release.pk).delete()
