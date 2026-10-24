import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.models import Role
from governance.models import GuidingDocumentRevision, InstitutionalIndicatorTarget
from governance.services.guiding_documents import approve_revision, revision_content_hash, submit_revision
from tests.support import institutional_targets as institutional

pei = institutional.pei
oei = institutional.oei


@pytest.mark.django_db(transaction=True)
def test_upgrade_preserves_a_submitted_legacy_hash(pei, oei, user_factory):
    _, revision, manager = pei
    identity, version = oei
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=institutional.institutional_indicator(identity, manager),
        fiscal_year=timezone.localdate().year,
        target_value=90,
        baseline_value=20,
    )
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    revision = submit_revision(revision, manager, reviewer)
    legacy_hash = revision_content_hash(revision, version=1)
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(content_hash=legacy_hash)
    previous = [("governance", "0004_processinstance_subject_target_date")]
    current = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(previous)
        old_apps = MigrationExecutor(connection).loader.project_state(previous).apps
        stored = old_apps.get_model("governance", "GuidingDocumentRevision").objects.get(pk=revision.pk)
        assert stored.content_hash == legacy_hash
        assert not hasattr(stored, "content_hash_version")
    finally:
        MigrationExecutor(connection).migrate(current)
    revision.refresh_from_db()
    assert revision.content_hash_version == 1
    assert revision.content_hash == legacy_hash
    assert approve_revision(revision, reviewer).state == "APPROVED"
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name IN "
                "('governance_indicatormeasurement_identity_immutable', "
                "'governance_guidingdocumentrevision_identity_immutable')"
            )
            assert len(cursor.fetchall()) == 2


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_live_measurement_uniqueness_survives_concurrent_inserts(pei, oei):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from django.db import IntegrityError, connections, transaction

    _, _, manager = pei
    identity, _ = oei
    indicator = institutional.institutional_indicator(identity, manager)
    barrier = Barrier(2)
    today = timezone.localdate()

    def insert():
        try:
            with transaction.atomic(), connections["default"].cursor() as cursor:
                barrier.wait(timeout=10)
                cursor.execute(
                    "INSERT INTO governance_indicatormeasurement "
                    "(id, created_at, updated_at, indicator_id, period_start, period_end, "
                    "actual_value, deduction_amount, source_reference, evidence_url, notes, "
                    "measured_by_id, state, return_reason, legacy_unplanned, initial_partial, partial_reason) "
                    "VALUES (%s, NOW(), NOW(), %s, %s, %s, 50, 0, '', '', '', %s, 'DRAFT', '', FALSE, FALSE, '')",
                    [uuid4(), indicator.pk, today, today, manager.pk],
                )
            return "created"
        except IntegrityError as exc:
            assert exc.__cause__.diag.constraint_name == "uniq_indicator_period"
            return "duplicate"
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: insert(), range(2)))
    assert sorted(results) == ["created", "duplicate"]
    assert indicator.measurements.count() == 1
