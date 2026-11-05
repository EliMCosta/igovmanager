import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from compliance.models import ControlAssessment
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
PREVIOUS = [("compliance", "0002_initial")]
CURRENT = [("compliance", "0003_english_assessment_codes")]


def _key(assessment):
    return ControlAssessment._meta.pk.get_db_prep_value(assessment.pk, connection)


def _stored(assessment):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT state, result FROM compliance_controlassessment WHERE id = %s", [_key(assessment)]
        )
        return tuple(cursor.fetchone())


@pytest.mark.django_db(transaction=True)
def test_assessment_codes_convert_both_ways(catalog_factory, user_factory, unit, legacy_catalog_database):
    *_, assessment = running_campaign(catalog_factory, user_factory, unit)
    ControlAssessment.objects.filter(pk=assessment.pk).update(state="SUBMITTED", result="NONCONFORMING")
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(PREVIOUS)
        assert _stored(assessment) == ("SUBMETIDA", "NAO_CONFORME")
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE compliance_controlassessment SET state = 'APROVADA', result = 'PARCIAL' WHERE id = %s",
                [_key(assessment)],
            )
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert _stored(assessment) == ("APPROVED", "PARTIAL")
    if connection.vendor == "sqlite":
        # Altering the field rebuilt the table; its identifier trigger is back.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'compliance_controlassessment_identity_immutable'"
            )
            assert cursor.fetchall()
