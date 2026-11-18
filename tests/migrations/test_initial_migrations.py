from importlib import import_module

import pytest
from django.db import DatabaseError, connection, transaction

from core.access_control import (
    PROTECTED_ROLE_DEFINITIONS,
    granular_capability_definitions,
    granular_codes_for_capability,
)
from core.models import AccessRole, AuditEvent, Capability

access_catalog = import_module("core.migrations.0002_access_catalog")


@pytest.mark.django_db
def test_seeded_access_catalog_matches_application_catalog():
    # Keep the historical seed intact; post_migrate installs resources added
    # since that migration. Verify both the seed and the complete live catalog.
    expected = set(granular_capability_definitions())
    assert set(access_catalog.CAPABILITIES) <= expected
    assert set(Capability.objects.values_list("code", flat=True)) == expected
    financial_catalog = import_module("core.migrations.0005_standard_financial_roles")
    executor_catalog = import_module("core.migrations.0008_compliance_executor_role")
    assert set(access_catalog.ROLES) | set(financial_catalog.ROLES) | set(executor_catalog.ROLES) == set(
        PROTECTED_ROLE_DEFINITIONS
    )
    assert set(AccessRole.objects.filter(protected=True).values_list("code", flat=True)) == set(
        PROTECTED_ROLE_DEFINITIONS
    )
    labels = [(name, description) for name, _, description in access_catalog.CAPABILITIES.values()]
    assert all("baseline" not in name and "pool" not in description for name, description in labels)
    assert any("linhas de base" in name for name, _ in labels)
    for code, (name, description, capabilities) in PROTECTED_ROLE_DEFINITIONS.items():
        role = AccessRole.objects.get(pk=code)
        granted = set(role.capabilities.values_list("code", flat=True))
        if code in access_catalog.ROLES:
            stored_name, stored_description, historical_grants = access_catalog.ROLES[code]
            historical = AccessRole(
                code=code, name=stored_name, description=stored_description, protected=True
            )
            assert (historical.display_name, historical.display_description) == (name, description)
            assert set(historical_grants) == granted
        assert (role.display_name, role.display_description) == (name, description)
        assert set(granted) == {
            granular for capability in capabilities for granular in granular_codes_for_capability(capability)
        }
    roles = set(access_catalog.ROLES)
    assert all({a, b} <= roles for a, b, _ in access_catalog.SEGREGATION_RULES)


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
