from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from compliance.models import ControlTest
from compliance.services.procedures import approved_procedure
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
PREVIOUS = [("compliance", "0003_english_assessment_codes")]
CURRENT = [("compliance", "0004_controltestrevision_approval_context_procedurereuse")]


def assert_revision_guards(model, revision, other_test):
    for changes, message in (
        ({"id": uuid4()}, "Record identifier is immutable"),
        ({"semver": "99.0.0"}, "Version identity is immutable"),
        ({"test_id": other_test.pk}, "Version identity is immutable"),
    ):
        with pytest.raises(DatabaseError, match=message), transaction.atomic():
            model.objects.filter(pk=revision.pk).update(**changes)


@pytest.mark.django_db(transaction=True)
def test_upgrade_and_reverse_preserve_procedure_guards(
    catalog_factory, user_factory, unit, legacy_catalog_database
):
    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    test = campaign.baseline.controls.get().tests.get()
    revision = test.approved_revision
    other_test = ControlTest.objects.create(program_control=test.program_control, name="Another test")
    original = type(revision).objects.filter(pk=revision.pk).values().get()
    original.pop("approval_context")
    current_apps = MigrationExecutor(connection).loader.project_state(CURRENT).apps
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    assert_revision_guards(current_apps.get_model("compliance", "ControlTestRevision"), revision, other_test)
    try:
        for targets in (PREVIOUS, CURRENT, PREVIOUS, CURRENT):
            executor = MigrationExecutor(connection)
            executor.migrate(targets)
            apps = executor.loader.project_state(targets).apps
            historical_revision = apps.get_model("compliance", "ControlTestRevision")
            stored = historical_revision.objects.filter(pk=revision.pk).values().get()
            if targets == CURRENT:
                assert stored.pop("approval_context") == {}
                # New tables need the same database identifier protection as existing ones.
                reuse_model = apps.get_model("compliance", "ProcedureReuse")
                reuse = reuse_model.objects.create(
                    test_id=test.pk,
                    source_revision_id=revision.pk,
                    context={},
                    adopted_by_id=manager.pk,
                )
                with (
                    pytest.raises(DatabaseError, match="Record identifier is immutable"),
                    transaction.atomic(),
                ):
                    reuse_model.objects.filter(pk=reuse.pk).update(id=uuid4())
            assert stored == original
            assert_revision_guards(historical_revision, revision, other_test)
    finally:
        MigrationExecutor(connection).migrate(latest)
    test.refresh_from_db()
    assert approved_procedure(test).pk == revision.pk
