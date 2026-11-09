"""Complete builtin content, upgrade-only mutations, and historical read access."""

import gzip
import hashlib
import importlib
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.urls import reverse
from drf_spectacular.generators import SchemaGenerator

from compliance.forms import BaselineCreateForm
from compliance.models import (
    CatalogImportStatus,
    SCFAssessmentObjective,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFEvidenceRequest,
    SCFRiskReference,
    SCFThreatReference,
)
from compliance.reference_data.extract_scf_catalog import encode, extract_objectives
from compliance.reference_data.extract_scf_controls import encode_controls, extract_controls
from compliance.services.scf_references import ROOT
from core.jobs import handlers, load_handlers
from core.models import AuditEvent, BackgroundJob, Role
from tests.support.compliance import catalog_factory as _fixture_catalog_factory

catalog_factory = _fixture_catalog_factory

seed_module = importlib.import_module("compliance.migrations.0008_seed_builtin_scf_2026_3")
objective_seed = importlib.import_module("compliance.migrations.0010_seed_scf_assessment_objectives_2026_3")
API = "/api/v1/management/compliance/"


def test_complete_control_bundle_reproduces_all_original_workbook_cells():
    data = extract_controls(ROOT / "2026.3" / "source.xlsx")
    raw = (ROOT / "2026.3" / "controls.json.gz").read_bytes()
    assert encode_controls(data) == raw
    assert hashlib.sha256(raw).hexdigest() == seed_module.CONTROLS_HASH
    assert len(data["source_columns"]) == 431
    assert all(len(control["source_values"]) == 431 for control in data["controls"])
    assert data["summary"]["controls"] == 1591
    assert not data["warnings"]


@pytest.mark.django_db
def test_objectives_match_frozen_source_and_are_read_only_in_catalog(client, user_factory):
    root = ROOT / "2026.3"
    source = extract_objectives(root / "source.xlsx")
    assert gzip.compress(encode(source), mtime=0) == (root / "objectives.json.gz").read_bytes()
    objectives = SCFAssessmentObjective.objects.filter(control__release__is_builtin=True)
    fields = ("control", "code", "statement", "source_row", "source_metadata")
    assert list(objectives.values_list("control__code", *fields[1:])) == [
        tuple(row[field] for field in fields) for row in source["objectives"]
    ]
    first = objectives.first()
    with pytest.raises(ValidationError):
        first.save()
    with pytest.raises(ValidationError):
        first.delete()
    original_ids = list(objectives.values_list("pk", flat=True))
    objective_seed.seed(apps, SimpleNamespace(connection=connection))
    assert list(objectives.values_list("pk", flat=True)) == original_ids

    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.get(reverse("compliance:control-detail", args=[first.control_id]))
    assert page.status_code == 200 and first.code in page.text
    detail = client.get(f"{API}controls/{first.control_id}/").json()
    assert detail["assessment_objectives"][0]["statement"] == first.statement


@pytest.mark.django_db
def test_fresh_database_contains_entire_builtin_catalog_without_an_importer():
    data = seed_module.load_data()
    release = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    assert release.imported_by is None
    assert release.source_hash == seed_module.SOURCE_HASH
    assert release.summary == data["summary"]
    assert release.source_columns == data["source_columns"]
    assert not SCFCatalogImport.objects.exists()
    controls = {c.code: c for c in release.controls.select_related("domain", "parent")}
    assert len(controls) == 1591
    excluded = {
        "domain_code",
        "domain_name",
        "parent_code",
        "mappings",
        "erl_codes",
        "risk_codes",
        "threat_codes",
    }
    for item in data["controls"]:
        control = controls[item["code"]]
        for name, value in item.items():
            if name not in excluded:
                assert getattr(control, name) == value, (item["code"], name)
        assert control.domain.code == item["domain_code"]
        assert control.source_domain_name == item["domain_name"]
        assert (control.parent.code if control.parent else "") == item["parent_code"]
    sources = {s.key: s for s in release.reference_sources.all()}
    assert len(sources) == 281
    for item in data["sources"]:
        for name, value in item.items():
            assert getattr(sources[item["key"]], name) == value
    actual_mappings = set(
        SCFControlReferenceMapping.objects.filter(control__release=release).values_list(
            "control__code", "reference__source__key", "reference__reference"
        )
    )
    assert actual_mappings == {
        (item["code"], key, reference)
        for item in data["controls"]
        for key, values in item["mappings"].items()
        for reference in values
    }
    for model, column, key in (
        (SCFEvidenceRequest, "scfevidencerequest", "erl_codes"),
        (SCFRiskReference, "scfriskreference", "risk_codes"),
        (SCFThreatReference, "scfthreatreference", "threat_codes"),
    ):
        actual = set(
            model.controls.through.objects.filter(**{f"{column}__release": release}).values_list(
                "scfcontrol__code", f"{column}__code"
            )
        )
        assert actual == {(item["code"], code) for item in data["controls"] for code in item[key]}
    for record in (release, controls["GOV-01"], sources[next(iter(sources))]):
        with pytest.raises(ValidationError):
            record.save()
        with pytest.raises(ValidationError):
            record.delete()


@pytest.mark.django_db
def test_builtin_seed_replay_keeps_catalog_ids_and_does_not_create_import_history():
    before = list(SCFControl.objects.order_by("pk").values())
    catalogs = list(SCFCatalogRelease.objects.order_by("pk").values())
    audit_ids = list(AuditEvent.objects.values_list("pk", flat=True))
    seed_module.seed(apps, SimpleNamespace(connection=connection))
    assert list(SCFControl.objects.order_by("pk").values()) == before
    assert list(SCFCatalogRelease.objects.order_by("pk").values()) == catalogs
    assert list(AuditEvent.objects.values_list("pk", flat=True)) == audit_ids
    assert not SCFCatalogImport.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("role", [Role.ADMIN, Role.GOVERNANCE_MANAGER, Role.VIEWER])
def test_removed_upload_and_confirmation_routes_cannot_mutate_catalogs(client, user_factory, role):
    actor = user_factory(role=role)
    batch = SCFCatalogImport.objects.create(
        uploaded_by=actor,
        original_name="legacy.csv",
        source_hash="a" * 64,
        source_content=b"retained legacy source",
        status=CatalogImportStatus.VALIDATED,
    )
    before = list(SCFCatalogRelease.objects.values())
    client.force_login(actor)
    for url in (
        "/manage/operation/imports/scf-catalog/create/",
        f"/manage/operation/imports/scf-catalog/{batch.pk}/confirm/",
        API + "imports/upload/",
        API + f"imports/{batch.pk}/confirm/",
        API + "imports/",
    ):
        assert client.post(url, {"file": "arbitrary content"}).status_code in {403, 404, 405}, url
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.VALIDATED
    assert bytes(batch.source_content) == b"retained legacy source"
    assert list(SCFCatalogRelease.objects.values()) == before
    assert not BackgroundJob.objects.filter(job_type__startswith="compliance.catalog.").exists()


@pytest.mark.django_db
def test_import_history_is_read_only_and_queued_jobs_are_inert(client, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    batch = SCFCatalogImport.objects.create(
        uploaded_by=actor,
        original_name="legacy.csv",
        source_hash="a" * 64,
        source_content=b"private source bytes",
        status=CatalogImportStatus.VALIDATED,
    )
    client.force_login(actor)
    url = reverse("management:scf-import-detail", args=[batch.pk])
    result = client.get(url)
    assert result.status_code == 200
    assert b"Historical import record" in result.content
    assert b"Confirm import" not in result.content
    assert b"hx-trigger" not in result.content
    assert client.post(url, {}).status_code == 405
    result = client.get(API + f"imports/{batch.pk}/")
    assert result.status_code == 200
    assert "source_content" not in result.json()
    assert client.post(API + f"imports/{batch.pk}/", {}).status_code == 405
    load_handlers()
    before = list(SCFCatalogRelease.objects.values())
    for name in ("compliance.catalog.import", "compliance.catalog.validate"):
        assert handlers[name]({"batch_id": str(batch.pk)})["status"] == "RETIRED"
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.VALIDATED
    assert bytes(batch.source_content) == b"private source bytes"
    assert list(SCFCatalogRelease.objects.values()) == before


@pytest.mark.django_db
def test_catalog_and_baseline_picker_distinguish_builtin_from_preserved_edition(
    client, user_factory, catalog_factory
):
    legacy, _, _ = catalog_factory()
    SCFCatalogRelease.objects.filter(pk=legacy.pk).update(version="2026.3")
    legacy.refresh_from_db()
    builtin = SCFCatalogRelease.objects.get(is_builtin=True)
    client.force_login(user_factory(role=Role.GOVERNANCE_MANAGER))
    page = client.get(reverse("compliance:catalog-list"))
    assert page.status_code == 200
    assert b"Built-in" in page.content and b"Preserved import" in page.content
    assert b"Go to imports" not in page.content
    choices = dict(BaselineCreateForm().fields["release"].choices)
    assert str(choices[builtin.pk]) != str(choices[legacy.pk])
    schema = SchemaGenerator().get_schema(public=True)
    assert all(
        "/compliance/imports/upload/" not in path and "/compliance/imports/{id}/confirm/" not in path
        for path in schema["paths"]
    )
    assert "is_builtin" in schema["components"]["schemas"]["CatalogRelease"]["properties"]


@pytest.mark.django_db
def test_reconciliation_cancels_legacy_confirmation_without_losing_task_history(user_factory):
    from work.adapters import SourceTaskSpec
    from work.models import TaskKind, TaskOrigin, TaskStatus
    from work.reconciliation import reconcile_operational_tasks
    from work.services import upsert_source_task

    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    batch = SCFCatalogImport.objects.create(
        uploaded_by=actor,
        original_name="legacy.csv",
        source_hash="a" * 64,
        source_content=b"preserved",
        status=CatalogImportStatus.VALIDATED,
    )
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="operation",
            source_object_id=str(batch.pk),
            responsibility_key="scf-import-confirmation",
            title="Historical confirmation",
            unit_id=None,
            assignee_id=actor.pk,
            kind=TaskKind.EXECUTE,
            origin=TaskOrigin.OPERATION,
            source_url=reverse("management:scf-import-detail", args=[batch.pk]),
            snapshot={"access_capability": "compliance.catalog.import", "participant_ids": [actor.pk]},
        )
    )
    identity, source_key, source_url, snapshot = (
        task.pk,
        task.source_key,
        task.source_url,
        task.source_snapshot,
    )
    activities = set(task.activities.values_list("pk", flat=True))
    type(actor).objects.filter(pk=actor.pk).update(is_active=False)
    assert reconcile_operational_tasks()["closed"] == 1
    task.refresh_from_db()
    assert task.pk == identity and task.status == TaskStatus.CANCELLED
    assert (
        task.source_key == source_key and task.source_url == source_url and task.source_snapshot == snapshot
    )
    assert activities <= set(task.activities.values_list("pk", flat=True))
    assert task.activities.filter(event_type="SOURCE_CLOSED").exists()
    assert reconcile_operational_tasks()["closed"] == 0
    batch.refresh_from_db()
    assert batch.status == CatalogImportStatus.VALIDATED and bytes(batch.source_content) == b"preserved"
