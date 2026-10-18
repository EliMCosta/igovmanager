from importlib import import_module
from types import SimpleNamespace

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from governance.expense_nature import class_for

classification = import_module("governance.migrations.0014_planning_classification")


@pytest.mark.django_db(transaction=True)
def test_classification_seed_survives_rollback_reapply_and_preserves_customization():
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()

    def migrate(name):
        # Governance alone: Django unapplies the dependent migrations of other apps, so the database and
        # the project state stay at the same governance migration.
        targets = [("governance", name)]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    try:
        migrate("0013_strategic_plan_direction_and_diagnosis")
        apps = migrate("0014_planning_classification")
        ReferenceValue = apps.get_model("governance", "ReferenceValue")
        classes = ReferenceValue.objects.filter(kind="EXPENDITURE_CLASS")
        assert dict(classes.values_list("code", "match_prefix")) == {"OPEX": "3", "CAPEX": "4"}
        identities = dict(classes.values_list("code", "pk"))
        classes.filter(code="OPEX").update(label="Custom operating costs", sort_order=77, active=False)
        classes.filter(code="CAPEX").update(match_prefix="4.4")
        classification.seed(apps, SimpleNamespace(connection=connection))
        assert classes.get(code="CAPEX").match_prefix == "4.4"

        migrate("0013_strategic_plan_direction_and_diagnosis")
        apps = migrate("0014_planning_classification")
        ReferenceValue = apps.get_model("governance", "ReferenceValue")
        classes = ReferenceValue.objects.filter(kind="EXPENDITURE_CLASS")
        assert dict(classes.values_list("code", "pk")) == identities
        assert dict(classes.values_list("code", "match_prefix")) == {"OPEX": "3", "CAPEX": "4"}
        opex = classes.get(code="OPEX")
        assert (opex.label, opex.sort_order, opex.active) == ("Custom operating costs", 77, False)
        assert class_for("3.3.90.40", list(classes)).code == "OPEX"
        assert class_for("4.4.90.52", list(classes)).code == "CAPEX"
    finally:
        MigrationExecutor(connection).migrate(leaves)
