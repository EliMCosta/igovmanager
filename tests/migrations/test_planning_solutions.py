"""Upgrade old competing decision sources without inventing an approved choice."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from governance import models as m
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = [pytest.mark.migration, pytest.mark.slow, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("agreed", [True, False])
def test_upgrade_preserves_evidence_and_leaves_decision_pending(planning_case, agreed):
    actor, _, _, _, need, revision, action = planning_case
    solution = action.solution
    assessment = solution.assessment
    option = assessment.option
    demand = need.inventory_item
    m.PlanningDemand.objects.filter(pk=demand.pk).update(
        selected_option=option if agreed else None,
        decision_reason="Recorded decision" if agreed else "",
        decided_by=actor if agreed else None,
    )
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(solution=None, demand=demand)
    m.PlanningAction.objects.filter(pk=action.pk).update(solution=None)
    m.PlanningSolution.objects.filter(pk=solution.pk).update(selected_option=None)
    m.PlanningSolutionOption.objects.filter(pk=option.pk).update(solution=None, demand=demand)
    solution.delete()
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        content_hash="historical", snapshot={"frozen": "original decision evidence"}
    )
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate([("governance", "0035_process_execution")])
        MigrationExecutor(connection).migrate(leaves)
        action.refresh_from_db()
        revision.refresh_from_db()
        assessment.refresh_from_db()
        migrated = assessment.solution
        assert migrated.state == "DRAFT"
        assert bool(migrated.selected_option_id) is agreed
        assert migrated.decision_reason == ("Recorded decision" if agreed else "")
        assert action.solution_id == migrated.pk
        assert action.execution_scope == ""  # Historical boundaries cannot be guessed.
        assert set(migrated.needs.values_list("pk", flat=True)) == {need.pk}
        assert assessment.option_id != option.pk
        assert m.PlanningSolutionOption.objects.get(pk=option.pk).demand_id == demand.pk
        assert revision.content_hash == "historical"
        assert revision.snapshot == {"frozen": "original decision evidence"}
    finally:
        MigrationExecutor(connection).migrate(leaves)
