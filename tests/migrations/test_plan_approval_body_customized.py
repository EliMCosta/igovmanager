"""After the upgrade, only plans whose authority was chosen (audit trail) keep a body other than their cycle's."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.models import AuditEvent
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = [pytest.mark.migration, pytest.mark.slow, pytest.mark.django_db(transaction=True)]


def test_upgrade_marks_only_plans_whose_other_authority_was_chosen(planning_case):
    revision = planning_case[5]
    cycle = revision.plan.cycle
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        state = migrate("0072_release_stage_blocker_i18n")
        Plan = state.get_model("governance", "ICTPlan")
        # The historical model: later migrations add columns the old schema lacks.
        Body = state.get_model("governance", "GovernanceBody")
        other = Body.objects.create(code="OTHER", name="Other", mandate="Approve.")
        # Chosen on the authority page.
        Plan.objects.filter(pk=revision.plan_id).update(approval_body_id=other.pk)
        AuditEvent.append(
            action="WORKFLOW_PLANNING_AUTHORITY",
            object_type="governance.ictplan",
            object_id=str(revision.plan_id),
        )
        # Created with a chosen authority.
        created = Plan.objects.create(
            cycle_id=cycle.pk,
            kind="TACTICAL",
            code="CREATED",
            title="Created",
            slug="created",
            approval_body_id=other.pk,
        )
        AuditEvent.append(
            action="WORKFLOW_TACTICAL_PLAN_CREATE",
            object_type="governance.ictplan",
            object_id=str(created.pk),
        )
        # Left behind by a cycle edit: no one chose it.
        stale = Plan.objects.create(
            cycle_id=cycle.pk,
            kind="TACTICAL",
            code="STALE",
            title="Stale",
            slug="stale",
            approval_body_id=other.pk,
        )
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
        assert flags == {
            revision.plan.code: True,
            created.code: True,
            stale.code: False,
            follows.code: False,
            unset.code: False,
        }
    finally:
        MigrationExecutor(connection).migrate(leaves)
