from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import DatabaseError, close_old_connections, connection, connections, transaction
from psycopg import sql

from core.management.commands.verify_audit import verify_chain
from core.models import AuditEvent
from tests.support.paths import REPO_ROOT as REPO_ROOT

ROOT = REPO_ROOT


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_serialized_fixture_restore_keeps_audit_history_and_guards():
    event = AuditEvent.append(action="RESTORE_BASELINE", object_type="test")
    expected = list(AuditEvent.objects.order_by("id").values_list("id", "entry_hash"))
    snapshot = connection.creation.serialize_db_to_string()
    for _ in range(2):
        AuditEvent.append(action="AFTER_SNAPSHOT", object_type="test")
        connection.creation.deserialize_db_from_string(snapshot)
        assert AuditEvent.objects.filter(pk=event.pk, action="RESTORE_BASELINE").exists()
        assert AuditEvent.objects.get(pk=event.pk).occurred_at == event.occurred_at
        assert list(AuditEvent.objects.order_by("id").values_list("id", "entry_hash")) == expected
        assert not AuditEvent.objects.filter(action="AFTER_SNAPSHOT").exists()
        assert verify_chain()["status"] == "ok"
        with pytest.raises(DatabaseError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("UPDATE core_auditevent SET action='TAMPERED' WHERE id=%s", [event.pk])
    AuditEvent.append(action="AFTER_RESTORE", object_type="test")
    from core.models import AccessRole, Capability

    role = AccessRole.objects.create(code="RESTORED_ROLE", name="Restored role")
    role.capabilities.add(Capability.objects.get(code="contracts.records.read"))
    assert AuditEvent.objects.filter(action="M2M_ADD", object_id=str(role.pk)).exists()
    assert verify_chain()["status"] == "ok"


@pytest.mark.postgres
@pytest.mark.django_db
def test_audited_updates_lock_only_base_rows_with_nullable_related_ordering(user_factory):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL required")
    from core.models import AssignmentSource, RoleAssignment

    user = user_factory()
    assignment = RoleAssignment.objects.get(user=user)
    assert assignment.unit_id is None
    assignment.source = AssignmentSource.LDAP
    assignment.save(update_fields=["source"])
    RoleAssignment.objects.select_related("unit").filter(pk=assignment.pk).update(
        source=AssignmentSource.LOCAL
    )
    assignment.refresh_from_db()
    assert assignment.source == AssignmentSource.LOCAL
    assert (
        AuditEvent.objects.filter(
            object_type="core.roleassignment", object_id=str(assignment.pk), action="UPDATE"
        ).count()
        == 2
    )
    assert verify_chain()["status"] == "ok"


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_audit_appends_have_one_valid_chain():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL required")

    def append(index):
        close_old_connections()
        try:
            AuditEvent.append(action="CONCURRENT", object_type="test", object_id=str(index))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append, range(12)))
    assert AuditEvent.objects.filter(action="CONCURRENT").count() == 12
    assert verify_chain()["status"] == "ok"


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_provisioned_runtime_role_cannot_mutate_audit_or_schema():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL required")
    role = "govtic_runtime_readiness_test"
    password = "isolated-runtime-test-password-only"
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "POSTGRES_DB": connection.settings_dict["NAME"],
        "POSTGRES_RUNTIME_USER": role,
        "POSTGRES_RUNTIME_PASSWORD": password,
    }
    subprocess.run(
        [sys.executable, "-m", "deploy.provision_database"],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
    )
    event = AuditEvent.append(action="PERMISSIONS", object_type="test")
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
        for statement in (
            "UPDATE core_auditevent SET action='TAMPERED' WHERE id=%s",
            "DELETE FROM core_auditevent WHERE id=%s",
            "TRUNCATE core_auditevent",
            "ALTER TABLE core_auditevent DISABLE TRIGGER ALL",
            "CREATE TABLE public.forbidden_table (id int)",
            "CREATE TEMP TABLE forbidden_temporary_table (id int)",
        ):
            with pytest.raises(DatabaseError), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(statement, [event.pk] if "%s" in statement else None)
        # Normal audit inserts must still work for the restricted runtime role.
        AuditEvent.append(action="RUNTIME_INSERT", object_type="test")
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            cursor.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
