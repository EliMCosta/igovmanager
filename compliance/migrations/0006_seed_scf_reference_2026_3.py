"""Freeze the 2026.3 reference edition without modifying imported releases."""

import hashlib
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from django.db import migrations

CATALOG_HASH = "a2b9dfe7e3de55bb62ca972af3c7a5f3846903024ca3575911d1ce9b379f8755"
MATRIX_HASH = "d1b85b12d3477ded45457c910270579649608f1bfb1eee708bd7fa90798c74b1"
SOURCE_HASH = "5a89bf2d3c106a9a87d4b6e3d62dd3e147d0e960d4c07473045a10aa8a7df697"


def _has_newer_bundled_edition(base_dir: Path, current: tuple[int, int]) -> bool:
    if not base_dir.is_dir():
        return False
    for entry in base_dir.iterdir():
        if not entry.is_dir() or not (entry / "manifest.json").is_file():
            continue
        parts = entry.name.split(".")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            if (int(parts[0]), int(parts[1])) > current:
                return True
    return False


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    base_dir = Path(__file__).resolve().parent.parent / "reference_data"
    Edition = apps.get_model("compliance", "SCFReferenceEdition")
    Release = apps.get_model("compliance", "SCFCatalogRelease")
    if (
        _has_newer_bundled_edition(base_dir, (2026, 3))
        and not Edition.objects.using(alias).exists()
        and not Release.objects.using(alias).exists()
    ):
        # Fresh installation with a newer bundled SCF edition: post_migrate installs only the latest.
        return
    root = base_dir / "2026.3"
    for name, expected in (("catalog.json", CATALOG_HASH), ("matrix.json", MATRIX_HASH)):
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"SCF 2026.3 bundled data hash mismatch: {name}")
    data = json.loads((root / "catalog.json").read_bytes())
    edition, _ = Edition.objects.using(alias).get_or_create(
        version="2026.3",
        defaults={
            "id": uuid5(NAMESPACE_URL, "https://securecontrolsframework.com/scf/2026.3"),
            "source_hash": SOURCE_HASH,
            "catalog_hash": CATALOG_HASH,
            "matrix_hash": MATRIX_HASH,
        },
    )
    if (edition.source_hash, edition.catalog_hash, edition.matrix_hash) != (
        SOURCE_HASH,
        CATALOG_HASH,
        MATRIX_HASH,
    ):
        raise ValueError("SCF 2026.3 edition already exists with different source data")
    for kind, model in (("risks", "SCFRiskCatalogEntry"), ("threats", "SCFThreatCatalogEntry")):
        manager = apps.get_model("compliance", model).objects.using(alias)
        for row in data[kind]:
            entry, created = manager.get_or_create(
                edition=edition,
                code=row["code"],
                defaults={
                    "id": uuid5(edition.id, f"{kind}/{row['code']}"),
                    **{key: value for key, value in row.items() if key != "code"},
                },
            )
            if not created and any(getattr(entry, key) != value for key, value in row.items()):
                raise ValueError(f"SCF 2026.3 reference differs: {row['code']}")


class Migration(migrations.Migration):
    dependencies = [("compliance", "0005_scfreferenceedition_scfriskcatalogentry_and_more")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
