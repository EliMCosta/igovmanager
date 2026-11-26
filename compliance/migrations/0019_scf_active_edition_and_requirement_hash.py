"""Add semantic SCF version ordering, requirement_hash, and self-contained reference payloads."""

from collections import defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import re

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

from core.database_protection import ensure_identity_triggers

_VERSION_RE = re.compile(r"^\s*(20\d{2})\.(\d+)\s*$")


def _parse_version(version: str) -> tuple[int, int]:
    match = _VERSION_RE.match(str(version or ""))
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def _requirement_hash(control, objectives) -> str:
    payload = {
        "code": str(control.code),
        "title": str(control.title),
        "description": str(control.description),
        "question": str(control.question),
        "maturity_criteria": {str(k): str(v) for k, v in (control.maturity_criteria or {}).items()},
        "deprecated": bool(control.deprecated),
        "assessment_objectives": sorted((str(code), str(stmt)) for code, stmt in objectives),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _reference_assets(edition):
    root = Path(__file__).resolve().parent.parent / "reference_data" / edition.version
    assets = []
    for name, expected in (("catalog.json", edition.catalog_hash), ("matrix.json", edition.matrix_hash)):
        path = root / name
        if not path.is_file():
            raise ValueError(f"SCF {edition.version} requires the historical reference asset {path}")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"SCF {edition.version} historical reference hash mismatch: {path}")
        assets.append(raw)
    return assets


def require_reference_assets_for_reverse(apps, schema_editor):
    Edition = apps.get_model("compliance", "SCFReferenceEdition")
    try:
        for edition in Edition.objects.using(schema_editor.connection.alias).iterator():
            _reference_assets(edition)
    except ValueError as exc:
        raise IrreversibleError(f"{exc}. Restore a pre-upgrade backup to downgrade.") from exc


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    SCFCatalogRelease = apps.get_model("compliance", "SCFCatalogRelease")
    SCFReferenceEdition = apps.get_model("compliance", "SCFReferenceEdition")
    SCFControl = apps.get_model("compliance", "SCFControl")
    SCFAssessmentObjective = apps.get_model("compliance", "SCFAssessmentObjective")

    releases = list(SCFCatalogRelease.objects.using(alias).all())
    for release in releases:
        release.version_year, release.version_minor = _parse_version(release.version)
    if releases:
        SCFCatalogRelease.objects.using(alias).bulk_update(
            releases, ["version_year", "version_minor"], batch_size=200
        )

    editions = list(SCFReferenceEdition.objects.using(alias).all())
    for edition in editions:
        edition.version_year, edition.version_minor = _parse_version(edition.version)
        if not edition.catalog_payload or not edition.matrix_payload:
            catalog_raw, matrix_raw = _reference_assets(edition)
            edition.catalog_payload = gzip.compress(catalog_raw, mtime=0)
            edition.matrix_payload = gzip.compress(matrix_raw, mtime=0)
    if editions:
        SCFReferenceEdition.objects.using(alias).bulk_update(
            editions,
            ["version_year", "version_minor", "catalog_payload", "matrix_payload"],
            batch_size=50,
        )

    objectives_by_control: defaultdict = defaultdict(list)
    for control_id, code, statement in SCFAssessmentObjective.objects.using(alias).values_list(
        "control_id", "code", "statement"
    ):
        objectives_by_control[control_id].append((code, statement))

    controls = list(SCFControl.objects.using(alias).all())
    for control in controls:
        control.requirement_hash = _requirement_hash(control, objectives_by_control.get(control.pk, ()))
    if controls:
        SCFControl.objects.using(alias).bulk_update(controls, ["requirement_hash"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0018_reconcile_copied_procedures"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="scfcatalogrelease",
            name="version_year",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="Version year"),
        ),
        migrations.AddField(
            model_name="scfcatalogrelease",
            name="version_minor",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="Version minor"),
        ),
        migrations.AlterModelOptions(
            name="scfcatalogrelease",
            options={
                "ordering": ["-is_builtin", "-version_year", "-version_minor", "-created_at"],
                "verbose_name": "SCF catalog release",
                "verbose_name_plural": "SCF catalog releases",
            },
        ),
        migrations.AddField(
            model_name="scfcontrol",
            name="requirement_hash",
            field=models.CharField(blank=True, db_index=True, max_length=64, verbose_name="Requirement hash"),
        ),
        migrations.AddField(
            model_name="scfreferenceedition",
            name="version_year",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="Version year"),
        ),
        migrations.AddField(
            model_name="scfreferenceedition",
            name="version_minor",
            field=models.PositiveSmallIntegerField(default=0, verbose_name="Version minor"),
        ),
        migrations.AddField(
            model_name="scfreferenceedition",
            name="catalog_payload",
            field=models.BinaryField(blank=True, default=b"", editable=False),
        ),
        migrations.AddField(
            model_name="scfreferenceedition",
            name="matrix_payload",
            field=models.BinaryField(blank=True, default=b"", editable=False),
        ),
        migrations.AlterModelOptions(
            name="scfreferenceedition",
            options={
                "ordering": ["-version_year", "-version_minor", "-created_at"],
                "verbose_name": "SCF reference edition",
            },
        ),
        migrations.RunPython(backfill, require_reference_assets_for_reverse),
        ensure_identity_triggers(),
    ]
