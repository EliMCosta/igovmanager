"""Exercise the plaintext-to-ciphertext cutover against PostgreSQL protections."""

import hashlib

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.postgres
def test_security_cutover_preserves_approved_history_and_encrypts_long_credentials():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL release-history and encryption migration regression")
    old_targets = [
        ("core", "0018_production_operations"),
        ("governance", "0017_alter_application_options_and_more"),
        ("integrations", "0004_alter_externalmapping_options_and_more"),
    ]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    executor.migrate(old_targets)
    old = executor.loader.project_state(old_targets).apps
    try:
        user = old.get_model("auth", "User").objects.create(username="migration-creator")
        unit = old.get_model("core", "OrganizationUnit").objects.create(code="SEC-MIG", name="Migration")
        document = old.get_model("governance", "TechnicalDocument").objects.create(
            code="SEC-MIG", title="Historical document", unit_id=unit.pk, owner_id=user.pk
        )
        version = old.get_model("governance", "ItemVersion").objects.create(
            technical_document_id=document.pk,
            label="1",
            unit_id=unit.pk,
            owner_id=user.pk,
            url="https://example.org/manual",
            sha256=hashlib.sha256(b"https://example.org/manual").hexdigest(),
            state="READY",
            approved_by_id=user.pk,
            approved_at=timezone.now(),
        )
        from django.contrib.auth import get_user_model

        from core.models import AuditEvent

        AuditEvent.append(
            action="CREATE",
            object_type="governance.itemversion",
            object_id=str(version.pk),
            actor=get_user_model().objects.get(pk=user.pk),
        )
        glpi = old.get_model("integrations", "GLPIConnection").objects.create(
            name="Migration credentials",
            base_url="https://glpi.example",
            app_token="a" * 255,
            webhook_secret="b" * 255,
            verify_tls=False,
        )
        old.get_model("integrations", "ReleaseExecutor").objects.create(
            name="Migration executor", unit_id=unit.pk, endpoint="https://executor.example", secret="c" * 255
        )
        old.get_model("core", "TotpCredential").objects.create(
            user_id=user.pk, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now()
        )
        old.get_model("core", "TotpEnrollmentAuthorization").objects.create(user_id=user.pk)
        from django.contrib.sessions.backends.db import SessionStore

        session = SessionStore()
        session["_govtic_mfa_enrollment_secret"] = "obsolete-plaintext-seed"
        session.create()
        MigrationExecutor(connection).migrate(latest)
        from core.models import TotpCredential, TotpEnrollmentAuthorization
        from governance.release_models import ItemVersion
        from integrations.models import GLPIConnection
        from integrations.release_models import ReleaseExecutor

        migrated = ItemVersion.objects.get(pk=version.pk)
        assert migrated.created_by_id == user.pk
        assert migrated.state == "READY" and migrated.approved_by_id == user.pk
        assert migrated.sha256 == ""
        assert not TotpEnrollmentAuthorization.objects.exists()
        assert "_govtic_mfa_enrollment_secret" not in SessionStore(session_key=session.session_key)
        assert TotpCredential.objects.get(user_id=user.pk).secret == "JBSWY3DPEHPK3PXP"
        assert ReleaseExecutor.objects.get(name="Migration executor").secret == "c" * 255
        assert GLPIConnection.objects.get(pk=glpi.pk).verify_tls
        with connection.cursor() as cursor:
            cursor.execute("SELECT app_token FROM integrations_glpiconnection WHERE id = %s", [glpi.pk])
            ciphertext = cursor.fetchone()[0]
        assert ciphertext.startswith("v1:") and len(ciphertext) > 255 and "a" * 255 not in ciphertext
        # Both the restored history guard and the new creator guard survive cutover.
        with pytest.raises(IntegrityError), transaction.atomic():
            ItemVersion.objects.filter(pk=version.pk).update(content={"tampered": True})
        with pytest.raises(IntegrityError), transaction.atomic():
            ItemVersion.objects.filter(pk=version.pk).update(created_by_id=None)
    finally:
        MigrationExecutor(connection).migrate(latest)
