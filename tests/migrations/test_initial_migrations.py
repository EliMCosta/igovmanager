from datetime import date, timedelta

import pytest
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from core.access_control import (
    PROTECTED_ROLE_DEFINITIONS,
    granular_capability_definitions,
    granular_codes_for_capability,
)
from core.models import AccessRole, AuditEvent, Capability
from governance.models import (
    GovernanceBody,
    PlanningTemplate,
    ReferenceValue,
    RiskManagementProgram,
    RiskPolicy,
)


@pytest.mark.django_db(transaction=True)
def test_clean_install_seeds_catalogs_and_can_be_reapplied():
    executor = MigrationExecutor(connection)
    current = executor.loader.graph.leaf_nodes()
    try:
        # Exercise the reverse operations before rebuilding all apps from zero.
        executor.migrate([(app, None) for app in sorted(executor.loader.migrated_apps)])
        assert not set(connection.introspection.table_names()) - {"django_migrations"}
        call_command("migrate", verbosity=0)

        assert set(Capability.objects.values_list("code", flat=True)) == set(
            granular_capability_definitions()
        )
        assert set(AccessRole.objects.values_list("code", flat=True)) == set(PROTECTED_ROLE_DEFINITIONS)
        labels = list(Capability.objects.values_list("name", "description"))
        assert all("baseline" not in name and "pool" not in description for name, description in labels)
        assert any("linhas de base" in name for name, _ in labels)
        for code, (name, description, capabilities) in PROTECTED_ROLE_DEFINITIONS.items():
            role = AccessRole.objects.get(code=code)
            assert role.display_name == name and role.display_description == description
            assert role.active and role.protected
            assert set(role.capabilities.values_list("code", flat=True)) == {
                granular
                for capability in capabilities
                for granular in granular_codes_for_capability(capability)
            }

        assert ReferenceValue.objects.count() == 37
        assert not ReferenceValue.objects.filter(active=False).exists()
        assert set(ReferenceValue.objects.filter(kind="PROCESS_CATEGORY").values_list("code", flat=True)) == {
            "GOVERNANCE",
            "MANAGEMENT",
            "OPERATION",
        }
        assert ReferenceValue.objects.get(kind="RISK_CATEGORY", code="CONTINUITY").label == "Continuidade"
        assert not ReferenceValue.objects.filter(kind="DECISION_BODY").exists()
        assert set(GovernanceBody.objects.values_list("code", flat=True)) == {
            "CAB",
            "EXECUTIVE_MANAGEMENT",
            "ICT_GOVERNANCE_COMMITTEE",
        }

        template = PlanningTemplate.objects.get()
        assert template.code == "SISP" and template.active and template.is_default
        assert template.minimum_pdti_months is None
        assert template.maximum_review_interval_months == 12
        policy = RiskPolicy.objects.get()
        assert policy.version == 1 and policy.state == "APPROVED"
        assert (policy.medium_threshold, policy.high_threshold, policy.critical_threshold) == (6, 12, 20)
        assert (policy.appetite_limit, policy.tolerance_limit, policy.escalation_threshold) == (6, 12, 12)
        assert policy.effective_from == date.today()
        assert policy.next_review == policy.effective_from + timedelta(days=365)
        assert policy.created_by_id is None and policy.approved_by_id is None and policy.approved_at is None
        assert RiskManagementProgram.objects.get().code == "RISCOS-TI"

        models = (
            Capability,
            AccessRole,
            ReferenceValue,
            GovernanceBody,
            PlanningTemplate,
            RiskPolicy,
            RiskManagementProgram,
        )
        identifiers = {model: set(model.objects.values_list("id", flat=True)) for model in models}
        for model, values in identifiers.items():
            assert None not in values and len(values) == model.objects.count()
        call_command("migrate", verbosity=0)
        for model, values in identifiers.items():
            assert set(model.objects.values_list("id", flat=True)) == values
    finally:
        MigrationExecutor(connection).migrate(current)


@pytest.mark.postgres
@pytest.mark.django_db
def test_postgresql_installs_search_indexes_and_audit_protection():
    if connection.vendor != "postgresql":
        pytest.skip("Database extensions and audit triggers require PostgreSQL.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT extname FROM pg_extension")
        assert {"pg_trgm", "unaccent"} <= {row[0] for row in cursor.fetchall()}
        cursor.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
        assert {"service_name_trgm_idx", "supplier_name_trgm_idx", "contract_object_trgm_idx"} <= {
            row[0] for row in cursor.fetchall()
        }

    event = AuditEvent.append(action="CREATE", object_type="migration.test")
    for statement in (
        "UPDATE core_auditevent SET action = 'TAMPERED' WHERE id = %s",
        "DELETE FROM core_auditevent WHERE id = %s",
    ):
        with (
            pytest.raises(DatabaseError, match="append-only"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(statement, [event.pk])
    event.refresh_from_db()
    assert event.action == "CREATE"
