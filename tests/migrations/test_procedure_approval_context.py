from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from compliance.models import ControlTest
from compliance.services.procedures import approved_procedure
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
PREVIOUS = [("compliance", "0003_english_assessment_codes")]
CURRENT = [("compliance", "0004_controltestrevision_approval_context_procedurereuse")]


@pytest.mark.django_db(transaction=True)
def test_upgrade_reconciles_failed_copies_across_baselines(catalog_factory, user_factory, unit):
    from compliance.models import ComplianceProgram
    from compliance.services.programs import activate_baseline, create_next_baseline
    from compliance.services.workflow import start_campaign
    from core.models import Role
    from governance.models import PlanningManagementCommitment
    from tests.support.planning_helpers import plan_execution
    from tests.support.procedure_helpers import approve_test

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="UPGRADE", name="Legacy copies")
    baseline, item = compliance_cases.configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    content = {"objective": "Verify evidence", "procedure": "Inspect", "expected_result": "Complete"}
    approved = approve_test(ControlTest.objects.create(program_control=item, name="Review me", **content))
    later_approval = ControlTest.objects.create(program_control=item, name="Approved later", **content)
    next_release, _, _ = catalog_factory("updated", control_code=control.code)
    copied, _ = create_next_baseline(program, next_release, manager)
    # An approval granted after this copy did not exist when the copier considered reuse.
    approve_test(later_approval)
    first_copy = copied.controls.get().tests.get(name=approved.name)
    PlanningManagementCommitment.objects.filter(baseline=copied).delete()
    plan_execution(baseline=copied)
    activate_baseline(copied, manager)
    # One of two identical source tests has an approval. A successful reuse identifies it.
    approved_twin = approve_test(first_copy.program_control.tests.create(name="Identical", **content))
    first_copy.program_control.tests.create(name="Identical", **content)
    third, _ = create_next_baseline(program, next_release, manager)
    third_item = third.controls.get()
    chained = third_item.tests.get(name=approved.name)
    independent = ControlTest.objects.create(program_control=third_item, name=approved.name, **content)
    independently_reviewed = approve_test(
        ControlTest.objects.create(program_control=third_item, name="Local test", **content)
    )
    child = ComplianceProgram.objects.create(code="CHILD", name="Adopted program", parent=program, unit=unit)
    adoption, _ = create_next_baseline(child, next_release, manager, parent_revision=copied)
    adopted = adoption.controls.get().tests.get(name=approved.name)
    adopted_twins = set(adoption.controls.get().tests.filter(name="Identical").values_list("pk", flat=True))
    assert len(adopted_twins) == 2
    assert third_item.tests.filter(approved_revision_id=approved_twin.approved_revision_id).count() == 1

    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    before_flag = [("compliance", "0016_correction_proposal_and_severity_label")]
    try:
        executor = MigrationExecutor(connection)
        executor.migrate(before_flag)
        old_test = executor.loader.project_state(before_flag).apps.get_model("compliance", "ControlTest")
        assert old_test.objects.get(pk=first_copy.pk).approved_revision_id is None
        assert "copy_requires_review" not in {field.name for field in old_test._meta.fields}
    finally:
        MigrationExecutor(connection).migrate(latest)

    assert set(ControlTest.objects.filter(copy_requires_review=True).values_list("pk", flat=True)) == {
        first_copy.pk,
        chained.pk,
        adopted.pk,
        *adopted_twins,
    }
    assert not ControlTest.objects.get(pk=independent.pk).copy_requires_review
    independently_reviewed.refresh_from_db()
    assert approved_procedure(independently_reviewed)
    today = timezone.localdate()
    with pytest.raises(ValidationError, match="Re-review affected test procedures"):
        start_campaign(
            program=program,
            name="Upgrade",
            actor=manager,
            reviewer=reviewer,
            starts_on=today,
            due_date=today + timedelta(days=5),
        )
    approve_test(first_copy)
    campaign = start_campaign(
        program=program,
        name="Reviewed",
        actor=manager,
        reviewer=reviewer,
        starts_on=today,
        due_date=today + timedelta(days=5),
    )
    assert campaign.assessments.get().test_runs.filter(test=first_copy).exists()


@pytest.mark.django_db
def test_copy_backfill_counts_drafts_using_their_text_at_copy_time(catalog_factory, user_factory):
    from compliance.models import ComplianceProgram
    from compliance.services.procedures import draft_revision, review_revision, submit_revision
    from compliance.services.programs import activate_baseline, create_next_baseline
    from core.models import Role
    from tests.support.planning_helpers import plan_execution
    from tests.support.procedure_helpers import approve_test

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="UPGRADE-TWINS", name="Identical source procedures")
    baseline, item = compliance_cases.configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    content = dict(
        name="Verify evidence", objective="Verify", procedure="Inspect", expected_result="Complete"
    )
    draft = ControlTest.objects.create(program_control=item, sort_order=1, **content)
    approve_test(ControlTest.objects.create(program_control=item, sort_order=2, **content))
    new_release, _, _ = catalog_factory("updated", control_code=control.code)
    copied, _ = create_next_baseline(program, new_release, manager)
    copies = copied.controls.get().tests
    assert all(row.approved_revision_id is None for row in copies.all())

    revision = draft_revision(draft, manager, procedure="Inspect the revised instructions")
    submit_revision(revision, manager, reviewer)
    review_revision(revision, reviewer, approve=True)

    # Recreate the pre-backfill rows and run the data migration against its historical models.
    copies.update(copy_requires_review=False)
    target = [("compliance", "0017_controltest_copy_requires_review")]
    historical_apps = MigrationExecutor(connection).loader.project_state(target).apps
    migration = import_module("compliance.migrations.0018_reconcile_copied_procedures")
    migration.reconcile_copies(historical_apps, SimpleNamespace(connection=connection))

    assert list(copies.order_by("sort_order").values_list("sort_order", "copy_requires_review")) == [
        (1, True),
        (2, True),
    ]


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
