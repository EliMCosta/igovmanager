"""Upgrade a populated legacy database without replacing any historical identity."""

import importlib
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection, router
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder

from compliance.models import (
    CatalogImportStatus,
    SCFAssessmentObjective,
    SCFCatalogImport,
    SCFCatalogRelease,
)
from compliance.services.evidence import create_evidence
from compliance.services.workflow import approve_assessment, submit_assessment
from core.management.commands.verify_audit import verify_chain
from core.models import Role
from tests.migrations.test_scf_reference_catalogs import assert_identity_guard
from tests.support.scf_upgrade import discard_unreferenced_builtin_test_fixture
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance_campaigns import running_campaign
from tests.support.compliance import evidence_file

catalog_factory = _fixture_catalog_factory
seed_module = importlib.import_module("compliance.migrations.0008_seed_builtin_scf_2026_3")
payload_migration = importlib.import_module(
    "compliance.migrations.0019_scf_active_edition_and_requirement_hash"
)


@pytest.mark.django_db(transaction=True)
def test_current_catalog_upgrade_protects_ids_and_requires_historical_payloads(tmp_path, monkeypatch):
    before = [("compliance", "0018_reconcile_copied_procedures")]
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    release_id = SCFCatalogRelease.objects.get(is_builtin=True).pk
    scf_tables = {
        "scfassessmentobjective",
        "scfcatalogimport",
        "scfcatalogrelease",
        "scfcatalogtranslation",
        "scfcontrol",
        "scfcontrolequivalence",
        "scfdomain",
        "scfobjectiveequivalence",
        "scfreferenceedition",
        "scfriskcatalogentry",
        "scfthreatcatalogentry",
    }
    try:
        MigrationExecutor(connection).migrate(before)
        with monkeypatch.context() as patch:
            patch.setattr(payload_migration, "__file__", str(tmp_path / "migrations" / "0019.py"))
            with pytest.raises(ValueError, match="requires the historical reference asset"):
                call_command("migrate", "compliance", "0019", verbosity=0)
        assert ("compliance", "0019_scf_active_edition_and_requirement_hash") not in MigrationRecorder(
            connection
        ).applied_migrations()

        # This command emits post_migrate even though two later SCF migrations are pending.
        call_command("migrate", "compliance", "0019", verbosity=0)
        for _ in range(2):
            MigrationExecutor(connection).migrate(latest)
            assert_identity_guard(SCFCatalogRelease.objects.get(pk=release_id), "queryset")
            assert_identity_guard(SCFCatalogRelease.objects.get(pk=release_id), "sql")
            with connection.cursor() as cursor:
                if connection.vendor == "postgresql":
                    cursor.execute(
                        "SELECT relname FROM pg_trigger JOIN pg_class ON pg_class.oid = tgrelid "
                        "WHERE tgname = 'govtic_identity_immutable'"
                    )
                else:
                    cursor.execute(
                        "SELECT tbl_name FROM sqlite_master WHERE name LIKE '%_identity_immutable'"
                    )
                guarded_tables = {row[0] for row in cursor.fetchall()}
            assert {f"compliance_{table}" for table in scf_tables} <= guarded_tables
            MigrationExecutor(connection).migrate(before)
            historical = MigrationExecutor(connection).loader.project_state(before).apps
            release = historical.get_model("compliance", "SCFCatalogRelease").objects.get(pk=release_id)
            assert_identity_guard(release, "sql")
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
def test_upgrade_adds_full_builtin_and_preserves_every_existing_row_and_link(
    catalog_factory, user_factory, unit, monkeypatch
):
    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    previous = [("compliance", "0007_builtin_catalog_origin")]
    try:
        discard_unreferenced_builtin_test_fixture()
        actor, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
        legacy = campaign.baseline.release
        SCFCatalogRelease.objects.filter(pk=legacy.pk).update(
            version="2026.3", version_year=2026, version_minor=3
        )
        other, _, _ = catalog_factory("2025.1")
        evidence = create_evidence(
            actor=assessment.executor,
            program=campaign.program,
            assessment=assessment,
            title="Historical evidence",
            upload=evidence_file("https://example.org/original-evidence"),
        )
        assessment.test_runs.update(result="PASS")
        assessment.snapshot.pop("assessment_objectives")
        assessment.result = "CONFORMS"
        assessment.actual_maturity = 3
        assessment.save()
        submit_assessment(assessment, actor)
        approve_assessment(assessment, user_factory(role=Role.COMPLIANCE_MANAGER))
        for index, status in enumerate(
            (
                CatalogImportStatus.COMPLETED,
                CatalogImportStatus.FAILED,
                CatalogImportStatus.UPLOADED,
                CatalogImportStatus.VALIDATED,
            ),
            1,
        ):
            SCFCatalogImport.objects.create(
                uploaded_by=actor,
                original_name=f"historical-{index}.csv",
                source_hash=str(index) * 64,
                source_content=b"retained source",
                status=status,
                detected_version="2026.3",
                summary={"controls": 1},
                warnings=["Retained warning"],
            )
        models = [
            model
            for model in apps.get_models(include_auto_created=True)
            if model._meta.app_label in {"core", "governance", "work", "compliance"} and model._meta.managed
        ]
        snapshots = {model: list(model.objects.order_by("pk").values()) for model in models}
        chain = verify_chain()
        original_route = router.db_for_write
        relation_tables = {
            "compliance_scfevidencerequest_controls",
            "compliance_scfriskreference_controls",
            "compliance_scfthreatreference_controls",
        }

        def route_catalog_relations(model, **hints):
            # migrate's selected database must override application write routing.
            if model._meta.db_table in relation_tables:
                return "unexpected_catalog_database"
            return original_route(model, **hints)

        with monkeypatch.context() as routed:
            routed.setattr(router, "db_for_write", route_catalog_relations)
            MigrationExecutor(connection).migrate(previous)
            MigrationExecutor(connection).migrate(latest)
        builtin = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
        assert builtin.pk != legacy.pk and builtin.controls.count() == 1591
        assert SCFCatalogRelease.objects.filter(version="2026.3").count() == 2
        assert SCFAssessmentObjective.objects.filter(control__release=builtin).count() == 6446
        assert not SCFAssessmentObjective.objects.filter(control__release=legacy).exists()
        assert SCFCatalogRelease.objects.filter(pk=other.pk).exists()
        for model, rows in snapshots.items():
            assert (
                list(
                    model.objects.filter(pk__in=[row[model._meta.pk.attname] for row in rows])
                    .order_by("pk")
                    .values()
                )
                == rows
            ), model._meta.label
        campaign.baseline.refresh_from_db()
        assert campaign.baseline.release_id == legacy.pk
        assessment.refresh_from_db()
        assert assessment.state == "APPROVED"
        assert "assessment_objectives" not in assessment.snapshot
        evidence.refresh_from_db()
        assert evidence.assessment_id == assessment.pk
        assert verify_chain()["head_hash"] == chain["head_hash"]
        seed_module.seed(apps, SimpleNamespace(connection=connection))
        assert SCFCatalogRelease.objects.get(is_builtin=True).pk == builtin.pk
    finally:
        MigrationExecutor(connection).migrate(latest)


@pytest.mark.migration
@pytest.mark.django_db(transaction=True)
def test_invalid_builtin_asset_aborts_upgrade_without_partial_writes(monkeypatch):
    previous = list(SCFCatalogRelease.objects.values())
    original = seed_module.Path.read_bytes

    def tampered(path):
        return b"tampered" if path.name == "controls.json.gz" else original(path)

    monkeypatch.setattr(seed_module.Path, "read_bytes", tampered)
    with pytest.raises(ValueError, match="hash mismatch"):
        seed_module.seed(apps, SimpleNamespace(connection=connection))
    assert list(SCFCatalogRelease.objects.values()) == previous
