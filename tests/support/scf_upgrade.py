"""Create a historical pre-builtin state in a disposable migration test database."""

from uuid import uuid4

import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction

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


def assert_identity_guard(record, operation):
    model = type(record)
    field = model._meta.pk
    replacement = uuid4() if field.get_internal_type() == "UUIDField" else record.pk + 1_000_000
    with pytest.raises(DatabaseError, match="Record identifier is immutable"), transaction.atomic():
        if operation == "queryset":
            model.objects.filter(pk=record.pk).update(id=replacement)
        else:
            quote = connection.ops.quote_name
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {quote(model._meta.db_table)} SET {quote(field.column)} = %s "
                    f"WHERE {quote(field.column)} = %s",
                    [
                        field.get_db_prep_value(replacement, connection),
                        field.get_db_prep_value(record.pk, connection),
                    ],
                )
        transaction.set_rollback(True)
