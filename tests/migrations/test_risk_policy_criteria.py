import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from governance.models import RiskPolicy, level_rank


@pytest.mark.django_db(transaction=True)
def test_score_policy_migration_never_widens_acceptance_or_defers_escalation():
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    previous = [("governance", "0020_assignment_holders_and_visibility")]
    try:
        legacy_apps = executor.migrate(previous).apps
        old_policy = legacy_apps.get_model("governance", "RiskPolicy")
        strict = old_policy.objects.create(
            version=101, semver="101.0.0", appetite_limit=1, tolerance_limit=1, escalation_threshold=12
        )
        empty_band = old_policy.objects.create(
            version=102,
            semver="102.0.0",
            medium_threshold=10,
            high_threshold=11,
            critical_threshold=12,
            appetite_limit=4,
            tolerance_limit=10,
            escalation_threshold=10,
        )
    finally:
        MigrationExecutor(connection).migrate(latest)

    for old in (strict, empty_band):
        policy = RiskPolicy.objects.get(pk=old.pk)
        for probability in range(1, 6):
            for impact in range(1, 6):
                score = probability * impact
                rank = level_rank(policy.level_for(probability, impact))
                if score >= old.escalation_threshold:
                    assert rank >= level_rank(policy.escalation_level)
                if score > old.tolerance_limit or score >= old.escalation_threshold:
                    assert policy.beyond_capacity(probability, impact)
                if score > old.appetite_limit:
                    assert rank > level_rank(policy.appetite_level)
    strict_policy = RiskPolicy.objects.get(pk=strict.pk)
    assert not strict_policy.beyond_capacity(1, 1)
    assert strict_policy.beyond_capacity(1, 5)
