"""Plans whose authority already differs from their cycle's final-draft body keep it after the upgrade."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from governance import models as m
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = [pytest.mark.migration, pytest.mark.slow, pytest.mark.django_db(transaction=True)]


def test_upgrade_marks_only_plans_with_another_authority(planning_case):
    revision = planning_case[5]
    cycle = revision.plan.cycle
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        targets = [(app, migration) for app, migration in leaves if app != "governance"]
        targets.append(("governance", name))
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        Plan = migrate("0072_release_stage_blocker_i18n").get_model("governance", "ICTPlan")
        other = m.GovernanceBody.objects.create(code="OTHER", name="Other", mandate="Approve.")
        Plan.objects.filter(pk=revision.plan_id).update(approval_body_id=other.pk)
        follows = Plan.objects.create(
            cycle_id=cycle.pk,
            kind="STRATEGIC",
            code="FOLLOWS",
            title="Follows",
            slug="follows",
            approval_body_id=cycle.final_body_id,
        )
        unset = Plan.objects.create(
            cycle_id=cycle.pk, kind="TACTICAL", code="UNSET", title="Unset", slug="unset"
        )

        Plan = migrate("0073_plan_approval_body_customized").get_model("governance", "ICTPlan")

        flags = dict(Plan.objects.filter(cycle_id=cycle.pk).values_list("code", "approval_body_customized"))
        assert flags == {revision.plan.code: True, follows.code: False, unset.code: False}
    finally:
        migrate(dict(leaves)["governance"])
