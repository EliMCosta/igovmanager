import hashlib
import json
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from compliance.models import (
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from core.management.commands.verify_audit import verify_chain
from core.models import Role
from governance.models import GovernanceRisk, GovernanceRiskAssessment
from governance.services.risks import record_risk_snapshot
from tests.support.risk_governance import create_risk


def fingerprint(model, ids):
    rows = list(model.objects.filter(pk__in=ids).order_by("pk").values())
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


def assert_identity_guard(record, operation):
    model = type(record)
    field = model._meta.pk
    replacement = uuid4() if field.get_internal_type() == "UUIDField" else record.pk + 1_000_000
    with pytest.raises(DatabaseError, match="Record identifier is immutable"), transaction.atomic():
        if operation == "queryset":
            model.objects.filter(pk=record.pk).update(id=replacement)
        else:
            quote = connection.ops.quote_name
            with connection.cursor() as cursor:
                cursor.execute(
                    f"UPDATE {quote(model._meta.db_table)} SET {quote(field.column)} = %s "
                    f"WHERE {quote(field.column)} = %s",
                    [
                        field.get_db_prep_value(replacement, connection),
                        field.get_db_prep_value(record.pk, connection),
                    ],
                )
        transaction.set_rollback(True)


@pytest.mark.parametrize("operation", ["queryset", "sql"])
@pytest.mark.django_db(transaction=True)
def test_existing_database_upgrade_protects_catalog_and_link_identifiers(
    unit, user_factory, operation, legacy_catalog_database
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    old_versions = {
        "compliance": "0004_controltestrevision_approval_context_procedurereuse",
        "governance": "0010_publication_correction_request",
    }
    # Target only the two apps being rewound. Targeting dependent leaf migrations
    # would ask Django to reapply them in the same plan that rolls them back.
    previous = list(old_versions.items())
    catalogs = [
        (app, "0005_scfreferenceedition_scfriskcatalogentry_and_more" if app == "compliance" else name)
        for app, name in previous
    ]
    links = [
        (app, "0011_governancerisk_scf_risks_governancerisk_scf_threats" if app == "governance" else name)
        for app, name in catalogs
    ]
    try:
        MigrationExecutor(connection).migrate(previous)
        for _ in range(2):
            executor = MigrationExecutor(connection)
            executor.migrate(catalogs)
            historical = executor.loader.project_state(catalogs).apps
            edition = historical.get_model("compliance", "SCFReferenceEdition").objects.create(
                version="2099.1", source_hash="a" * 64, catalog_hash="b" * 64, matrix_hash="c" * 64
            )
            # Test this migration before governance 0011 can repair its guards incidentally.
            assert_identity_guard(edition, operation)
            references = []
            for name in ("SCFRiskCatalogEntry", "SCFThreatCatalogEntry"):
                entry = historical.get_model("compliance", name).objects.create(
                    edition=edition,
                    code="UPGRADE-1",
                    grouping="Upgrade regression",
                    title="Original reference",
                    description="Original source description",
                    source_row=1,
                )
                assert_identity_guard(entry, operation)
                references.append(entry)
            executor = MigrationExecutor(connection)
            executor.migrate(links)
            historical = executor.loader.project_state(links).apps
            historical_risk = historical.get_model("governance", "GovernanceRisk")
            for name, entry in zip(("scf_risks", "scf_threats"), references, strict=True):
                through = historical_risk._meta.get_field(name).remote_field.through
                link = through.objects.create(
                    governancerisk_id=risk.pk,
                    **{f"{entry._meta.model_name}_id": entry.pk},
                )
                assert_identity_guard(link, operation)
            executor = MigrationExecutor(connection)
            executor.migrate(previous)
            historical = executor.loader.project_state(previous).apps
            assert_identity_guard(
                historical.get_model("governance", "GovernanceRisk").objects.get(pk=risk.pk), operation
            )
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
def test_reference_upgrade_preserves_existing_risks_assessments_and_imports(
    unit, user_factory, legacy_catalog_database
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk = create_risk(unit, owner)
    record_risk_snapshot(risk, owner)
    release = SCFCatalogRelease.objects.create(
        version="2026.3",
        source_hash="d" * 64,
        source_name="original.csv",
        imported_by=owner,
        summary={"controls": 1},
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Original")
    SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        title="Original",
        description="Original",
        weight=5,
        content_hash="e" * 64,
    )
    models = [GovernanceRisk, GovernanceRiskAssessment, SCFCatalogRelease, SCFDomain, SCFControl]
    ids = {model: list(model.objects.values_list("pk", flat=True)) for model in models}
    before = [fingerprint(model, ids[model]) for model in models]
    audit = verify_chain()
    previous = [
        ("compliance", "0004_controltestrevision_approval_context_procedurereuse"),
        ("governance", "0010_publication_correction_request"),
    ]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(previous)
        historical = MigrationExecutor(connection).loader.project_state(previous).apps
        assert historical.get_model("governance", "GovernanceRisk").objects.filter(pk=risk.pk).exists()
    finally:
        MigrationExecutor(connection).migrate(latest)
    assert [fingerprint(model, ids[model]) for model in models] == before
    assert SCFRiskCatalogEntry.objects.count() == 65
    assert SCFThreatCatalogEntry.objects.count() == 45
    assert not risk.scf_risks.exists() and not risk.scf_threats.exists()
    assert verify_chain()["head_hash"] == audit["head_hash"]
