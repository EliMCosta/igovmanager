from importlib import import_module

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


@pytest.mark.django_db(transaction=True)
def test_existing_catalog_and_submissions_migrate_without_fabricating_evidence(planning_case):
    from governance import models as m

    actor, _, cycle, _, need, revision, _ = planning_case
    service = m.Service.objects.create(
        name="Existing service",
        service_type="BUSINESS",
        unit=need.unit,
        owner=actor,
        description="Preserved operational identity",
    )
    node = m.TopologyNode.objects.get(service=service)
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    previous = ("governance", "0026_existing_needs_inventory")
    try:
        executor.migrate([previous])
        old = executor.loader.project_state([previous]).apps
        old.get_model("governance", "ICTPlanRevision").objects.filter(pk=revision.pk).update(
            state="REVIEW",
            snapshot={"restricted": {"evidence": "Preserved old submission"}},
            content_hash="a" * 64,
        )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        current = executor.loader.project_state(leaves).apps
        element = current.get_model("governance", "ArchitectureElement").objects.get(resource_id=node.pk)
        assert element.state == "DRAFT" and element.current_snapshot == {}
        assert not current.get_model("governance", "ArchitectureRelation").objects.exists()
        migrated = current.get_model("governance", "ICTPlanRevision").objects.get(pk=revision.pk)
        assert migrated.state == "RETURNED"
        assert migrated.snapshot["restricted"]["evidence"] == "Preserved old submission"
        assert (
            current.get_model("core", "AuditEvent")
            .objects.filter(action="PLANNING_LEGACY_SUBMISSION_RETURNED", object_id=str(revision.pk))
            .exists()
        )
        assert (
            current.get_model("governance", "PlanningCycle").objects.get(pk=cycle.pk).external_decisions
            is False
        )
        assert not current.get_model("governance", "PlanningSolutionAssessment").objects.exists()
        # Re-running the additive seed preserves canonical identities.
        seed = import_module("governance.migrations.0028_architecture_existing_records")
        with connection.schema_editor() as editor:
            seed.migrate_records(current, editor)
        assert (
            current.get_model("governance", "ArchitectureElement").objects.filter(resource_id=node.pk).count()
            == 1
        )
    finally:
        MigrationExecutor(connection).migrate(leaves)
