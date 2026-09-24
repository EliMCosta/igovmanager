from datetime import date
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor


@pytest.mark.django_db(transaction=True)
def test_existing_sqlite_database_repairs_identifiers_and_preserves_them_on_roundtrip():
    if connection.vendor != "sqlite":
        pytest.skip("Repair for SQLite table rebuilds; PostgreSQL retains its triggers")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    previous = [("governance", "0061_glossary_labels")]
    affected = {
        "governance_continuityexercise",
        "governance_planningaction",
        "governance_planningbudgetexecution",
        "governance_planningbudgetitem",
    }

    def guarded_tables():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'trigger' "
                "AND name LIKE '%_identity_immutable'"
            )
            return {row[0] for row in cursor.fetchall()}

    try:
        executor.migrate(previous)
        apps = executor.loader.project_state(previous).apps
        actor = apps.get_model("auth", "User").objects.create(username="identifier-repair")
        unit = apps.get_model("core", "OrganizationUnit").objects.create(code="GUARD", name="Guard")
        reference = apps.get_model("governance", "ReferenceValue")
        strategy = reference.objects.create(kind="CONTINUITY_STRATEGY", code="GUARD", label="Guard")
        exercise_type = reference.objects.create(kind="EXERCISE_TYPE", code="GUARD", label="Guard")
        product = apps.get_model("governance", "Product").objects.create(
            name="Guard", description="Guard", purpose="Guard", unit=unit, owner=actor, expected_results="Guard"
        )
        plan = apps.get_model("governance", "ContinuityPlan").objects.create(
            code="GUARD",
            title="Guard",
            product=product,
            unit=unit,
            owner=actor,
            strategy=strategy,
            next_review=date.today(),
        )
        exercise = apps.get_model("governance", "ContinuityExercise").objects.create(
            plan=plan, exercise_type=exercise_type, scheduled_for=date.today(), led_by=actor
        )
        original_id = exercise.pk
        # Reproduce an already-migrated database from before the 0058/0059 fixes.
        # Those migrations are recorded as applied, but their rebuilt tables lost guards.
        with connection.cursor() as cursor:
            for table in sorted(affected):
                cursor.execute(f"DROP TRIGGER {connection.ops.quote_name(table + '_identity_immutable')}")
        assert not affected & guarded_tables()
        executor = MigrationExecutor(connection)
        assert any(
            migration.name == "0062_restore_sqlite_identifier_protection" and not backwards
            for migration, backwards in executor.migration_plan(leaves)
        )

        for targets in (
            leaves,
            previous,
            [("governance", "0057_planning_authorization_expired")],
            [("governance", "0058_continuity_exercise_achieved_nonnegative")],
            [("governance", "0059_planning_money_fields_nonnegative")],
            leaves,
        ):
            executor = MigrationExecutor(connection)
            executor.migrate(targets)
            assert affected <= guarded_tables()
            model = executor.loader.project_state(targets).apps.get_model("governance", "ContinuityExercise")
            with pytest.raises(IntegrityError, match="Record identifier is immutable"), transaction.atomic():
                model.objects.filter(pk=original_id).update(id=uuid4())
            # The repair preserves existing records and still permits ordinary updates.
            assert model.objects.filter(pk=original_id).update(findings="Preserved") == 1
            assert model.objects.get(pk=original_id).findings == "Preserved"
    finally:
        MigrationExecutor(connection).migrate(leaves)
