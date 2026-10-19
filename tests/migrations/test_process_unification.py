"""Governance 0102–0106 and work 0024 (processes in projects, schedules, the light cycle, suspension, contexts and
migrated flow templates) roll back and forward again on a database holding a project's process instance."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.project_processes import begin, world

actors = _fixture_actors
process = _fixture_process
world = world

pytestmark = [pytest.mark.migration, pytest.mark.slow, pytest.mark.django_db(transaction=True)]


def test_the_process_unification_migrations_roll_back_and_forward_keeping_the_instances(world):
    w = world
    instance = begin(w)
    tokens = set(instance.tokens.values_list("pk", flat=True))
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        # Governance 0101 unapplies work 0024, which depends on governance 0106.
        apps = migrate([("governance", "0101_ledger_check_constraints"), ("work", "0023_project_templates")])
        Instance = apps.get_model("governance", "ProcessInstance")
        assert Instance.objects.filter(pk=instance.pk).exists()
        assert not hasattr(Instance.objects.get(pk=instance.pk), "project_id")
        assert (
            set(apps.get_model("governance", "ProcessToken").objects.values_list("pk", flat=True)) >= tokens
        )

        apps = migrate(leaves)
        found = apps.get_model("governance", "ProcessInstance").objects.get(pk=instance.pk)
        # The project link, holders and schedule go with the rollback; the instance and its history stay.
        assert (found.project_id, found.responsibilities, found.planned, found.context) == (
            None,
            {},
            False,
            "",
        )
        assert found.state == instance.state
        assert apps.get_model("governance", "ProcessCycle").objects.filter(light=True).count() == 0
        assert not apps.get_model("work", "FlowTemplate").objects.exclude(migrated_to=None).exists()
    finally:
        MigrationExecutor(connection).migrate(leaves)
