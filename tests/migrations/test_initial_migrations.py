from importlib import import_module

import pytest
from django.db import DatabaseError, connection, transaction

from core.access_control import (
    PROTECTED_ROLE_DEFINITIONS,
    granular_capability_definitions,
    granular_codes_for_capability,
)
from core.models import AccessRole, AuditEvent

access_catalog = import_module("core.migrations.0002_access_catalog")


def test_seeded_access_catalog_matches_application_catalog():
    # The migration seeds stored labels; post_migrate only adds missing rows from code.
    assert set(access_catalog.CAPABILITIES) == set(granular_capability_definitions())
    assert set(access_catalog.ROLES) == set(PROTECTED_ROLE_DEFINITIONS)
    labels = [(name, description) for name, _, description in access_catalog.CAPABILITIES.values()]
    assert all("baseline" not in name and "pool" not in description for name, description in labels)
    assert any("linhas de base" in name for name, _ in labels)
    for code, (name, description, capabilities) in PROTECTED_ROLE_DEFINITIONS.items():
        stored_name, stored_description, granted = access_catalog.ROLES[code]
        role = AccessRole(code=code, name=stored_name, description=stored_description, protected=True)
        assert (role.display_name, role.display_description) == (name, description)
        assert set(granted) == {
            granular for capability in capabilities for granular in granular_codes_for_capability(capability)
        }
    roles = set(access_catalog.ROLES)
    assert all({a, b} <= roles for a, b, _ in access_catalog.SEGREGATION_RULES)


def test_contract_acquisition_grants_are_seeded_for_new_installations():
    grants = import_module("core.migrations.0026_contract_acquisition_execution").GRANTS
    assert set(grants) == {"CONTRACT_MANAGER", "CONTRACT_INSPECTOR"}
    for role, codes in grants.items():
        assert set(codes) <= set(access_catalog.ROLES[role][2])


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
