import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from compliance.models import ControlTest, ControlTestRevision
from compliance.models import TestExecution as ExecutionRecord
from core.models import Notification
from governance.models import GovernanceRisk, RiskInstitutionalOrigin
from tests import test_institutional_grc as cases

catalog_factory = cases.catalog_factory
grc_case = cases.grc_case
failed_assessment = cases.failed_assessment


@pytest.mark.django_db(transaction=True)
def test_institutional_and_procedure_migrations_preserve_existing_records(grc_case):
    a = failed_assessment(grc_case)
    owner, _, _, test, risk = grc_case
    risk.refresh_from_db()
    risk_uuid, unit_id, local_code = risk.pk, risk.unit_id, risk.code
    execution = a.test_runs.get()
    execution_snapshot = execution.test_snapshot
    ControlTest.objects.filter(pk=test.pk).update(approved_revision=None)
    ExecutionRecord.objects.filter(assessment=a).update(revision=None)
    ControlTestRevision.objects.filter(test=test).delete()
    RiskInstitutionalOrigin.objects.filter(risk=risk).delete()
    GovernanceRisk.objects.filter(pk=risk.pk).update(
        program=None, institutional_id=None, institutionalized_at=None
    )
    notification_count = Notification.objects.count()
    targets = [
        ("governance", "0036_institutional_risk_management"),
        ("compliance", "0014_procedure_reviews_and_dispositions"),
    ]
    executor = MigrationExecutor(connection)
    current = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(targets)
        MigrationExecutor(connection).migrate(current)
        risk.refresh_from_db()
        test.refresh_from_db()
        execution.refresh_from_db()
        assert (risk.pk, risk.unit_id, risk.owner_id, risk.code) == (risk_uuid, unit_id, owner.pk, local_code)
        assert risk.program.code == "RISCOS-TI"
        assert risk.institutional_origins.get().confirmed_at == a.approved_at
        assert risk.institutionalized_at >= a.approved_at
        assert risk.risk_factors == risk.observations == ""
        assert test.approved_revision_id is None
        assert test.revisions.get().state == "LEGACY"
        assert execution.test_snapshot == execution_snapshot
        assert Notification.objects.count() == notification_count
    finally:
        MigrationExecutor(connection).migrate(current)
