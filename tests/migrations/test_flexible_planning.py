from uuid import uuid4

import pytest
from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.models import Role
from governance import models as m
from tests.support.planning_helpers import planned_objective

pytestmark = pytest.mark.django_db(transaction=True)


def test_legacy_alignment_backfill_hash_and_identity_survive_round_trip(user_factory):
    from governance.services.planning import plan_payload

    m.PlanningTemplate.objects.get_or_create(
        code="STANDARD", defaults={"name": "Standard", "is_default": True}
    )
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    objective = planned_objective(code="MIGRATION", owner=actor).versions.get()
    revision = objective.plan_revision
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="DRAFT")
    revision.refresh_from_db()
    goal = m.PlanningGoal.objects.create(
        plan_revision=revision,
        strategic_objective=objective,
        code="GOAL",
        title="Goal",
        description="Goal",
        target_description="Result",
        target_date=revision.end_date,
        owner=actor,
    )
    action = m.PlanningAction.objects.create(
        plan_revision=revision,
        goal=goal,
        code="MACRO",
        title="Macro",
        description="Macro",
        owner=actor,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    original = plan_payload(revision)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        content_hash="historical", snapshot={"frozen": True}
    )
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        executor = MigrationExecutor(connection)
        executor.migrate([("governance", "0033_planning_risk_contingency_lessons")])
        MigrationExecutor(connection).migrate(leaves)
        action.refresh_from_db()
        revision.refresh_from_db()
        assert action.objective_id == objective.pk
        assert revision.content_hash == "historical"
        assert revision.snapshot == {"frozen": True}
        assert plan_payload(revision) == original
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            m.PlanningAction.objects.filter(pk=action.pk).update(id=uuid4())
        m.PlanningAction.objects.filter(pk=action.pk).update(goal=None)
        with pytest.raises(RuntimeError, match="Cannot reverse"):
            MigrationExecutor(connection).migrate([("governance", "0033_planning_risk_contingency_lessons")])
        # Later migrations may already have reversed before the older guard refuses.
        assert (
            m.PlanningAction.objects.filter(pk=action.pk).values_list("objective_id", flat=True).get()
            == objective.pk
        )
    finally:
        MigrationExecutor(connection).migrate(leaves)


def test_routine_data_blocks_lossy_downgrade(unit, user_factory):
    from work import routines
    from work.models import Routine

    actor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    routine = routines.save_routine(
        actor,
        {"title": "Keep history", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={
            "effective_from": timezone.localdate(),
            "start_date": timezone.localdate(),
            "frequency": "DAILY",
        },
    )
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        with pytest.raises(RuntimeError, match="would be lost"):
            MigrationExecutor(connection).migrate([("work", "0008_remove_project_okrs")])
        assert Routine.objects.filter(pk=routine.pk).exists()
    finally:
        # Later migrations may already have reversed before the guard refuses.
        MigrationExecutor(connection).migrate(leaves)
