"""Install the Assessment Objectives tab from the frozen SCF 2026.3 workbook."""

import gzip
import hashlib
import json
from pathlib import Path

from django.db import migrations

VERSION = "2026.3"
SOURCE_HASH = "5a89bf2d3c106a9a87d4b6e3d62dd3e147d0e960d4c07473045a10aa8a7df697"
OBJECTIVES_HASH = "dbc2a1418d4141a497e70d637de8ba07cc3cb7fa243c0f9a891cebb3217f7b06"


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    release = (
        apps.get_model("compliance", "SCFCatalogRelease")
        .objects.using(alias)
        .filter(version=VERSION, is_builtin=True, source_hash=SOURCE_HASH)
        .first()
    )
    if release is None:
        base_dir = Path(__file__).resolve().parent.parent / "reference_data"
        has_newer = base_dir.is_dir() and any(
            entry.is_dir()
            and (entry / "manifest.json").is_file()
            and len(entry.name.split(".")) == 2
            and all(p.isdigit() for p in entry.name.split("."))
            and tuple(int(p) for p in entry.name.split(".")) > (2026, 3)
            for entry in base_dir.iterdir()
        )
        if has_newer:
            return
        raise ValueError("Built-in SCF 2026.3 control catalog is missing")
    root = Path(__file__).resolve().parent.parent / "reference_data" / VERSION
    raw = (root / "objectives.json.gz").read_bytes()
    if hashlib.sha256(raw).hexdigest() != OBJECTIVES_HASH:
        raise ValueError("SCF 2026.3 assessment objectives hash mismatch")
    data = json.loads(gzip.decompress(raw))
    if data["version"] != VERSION or len(data["objectives"]) != 6446:
        raise ValueError("Unexpected SCF assessment objective edition")
    controls = dict(
        apps.get_model("compliance", "SCFControl")
        .objects.using(alias)
        .filter(release=release)
        .values_list("code", "pk")
    )
    if {item["control"] for item in data["objectives"]} != controls.keys():
        raise ValueError("SCF assessment objectives do not match the built-in controls")

    Objective = apps.get_model("compliance", "SCFAssessmentObjective")
    objectives = Objective.objects.using(alias)
    expected = {
        (controls[item["control"]], item["code"]): (
            item["statement"],
            item["source_row"],
            item["source_metadata"],
        )
        for item in data["objectives"]
    }
    for row in objectives.filter(control__release=release):
        if expected.pop((row.control_id, row.code), None) != (
            row.statement,
            row.source_row,
            row.source_metadata,
        ):
            raise ValueError(f"Existing SCF assessment objective differs from the frozen release: {row.code}")
    objectives.bulk_create(
        [
            Objective(
                control_id=control_id,
                code=code,
                statement=statement,
                source_row=source_row,
                source_metadata=metadata,
            )
            for (control_id, code), (statement, source_row, metadata) in expected.items()
        ],
        batch_size=1000,
    )


class Migration(migrations.Migration):
    dependencies = [("compliance", "0009_assessment_methods_and_objectives")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
