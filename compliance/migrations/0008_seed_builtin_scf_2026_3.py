"""Install the complete SCF 2026.3 edition without replacing historical catalogs.

Frozen loader: reads verified release JSON with historical models only. Keep this
migration and its asset unchanged when shipping additional SCF editions.
"""

import gzip
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

from django.db import migrations

SOURCE_HASH = "5a89bf2d3c106a9a87d4b6e3d62dd3e147d0e960d4c07473045a10aa8a7df697"
CONTROLS_HASH = "89cfa91c4bbf6a1a11e4daac412742990bc9ae2967453a604f0f5898034a3072"
VERSION = "2026.3"


def load_data():
    root = Path(__file__).resolve().parent.parent / "reference_data" / VERSION
    raw = (root / "controls.json.gz").read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONTROLS_HASH:
        raise ValueError("SCF 2026.3 bundled controls hash mismatch")
    data = json.loads(gzip.decompress(raw))
    if data["version"] != VERSION or len(data["controls"]) != 1591:
        raise ValueError("Unexpected SCF control edition")
    return data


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
    SCFCatalogRelease = apps.get_model("compliance", "SCFCatalogRelease")
    base_dir = Path(__file__).resolve().parent.parent / "reference_data"
    if (
        _has_newer_bundled_edition(base_dir, (2026, 3))
        and not SCFCatalogRelease.objects.using(alias).exists()
    ):
        # Fresh installation with a newer bundled SCF edition: post_migrate installs only the latest.
        return
    data = load_data()
    SCFDomain = apps.get_model("compliance", "SCFDomain")
    SCFControl = apps.get_model("compliance", "SCFControl")
    SCFReferenceSource = apps.get_model("compliance", "SCFReferenceSource")
    SCFReference = apps.get_model("compliance", "SCFReference")
    SCFControlReferenceMapping = apps.get_model("compliance", "SCFControlReferenceMapping")
    SCFEvidenceRequest = apps.get_model("compliance", "SCFEvidenceRequest")
    SCFRiskReference = apps.get_model("compliance", "SCFRiskReference")
    SCFThreatReference = apps.get_model("compliance", "SCFThreatReference")
    parsed = SimpleNamespace(
        controls=[SimpleNamespace(**item) for item in data["controls"]],
        sources=[SimpleNamespace(**item) for item in data["sources"]],
    )
    manager = SCFCatalogRelease.objects.using(alias)
    existing = manager.filter(is_builtin=True, version=VERSION).first()
    existing = existing or manager.filter(source_hash=SOURCE_HASH).first()
    if existing:
        # No rewriting a published edition. This also supports replay after a
        # schema rollback that retained catalog rows and dropped only the new fields.
        expected = {c.code: c.content_hash for c in parsed.controls}
        stored = dict(
            SCFControl.objects.using(alias).filter(release=existing).values_list("code", "content_hash")
        )
        if (
            existing.version != VERSION
            or existing.source_hash != SOURCE_HASH
            or stored != expected
            or existing.summary != data["summary"]
        ):
            raise ValueError(
                "Existing SCF builtin edition differs from the frozen release; restore or investigate before upgrading"
            )
        if existing.source_columns and existing.source_columns != data["source_columns"]:
            raise ValueError("Existing SCF source columns differ from the frozen release")
        controls = {c.code: c for c in SCFControl.objects.using(alias).filter(release=existing)}
        missing = []
        for item in parsed.controls:
            control = controls[item.code]
            if control.source_values and control.source_values != item.source_values:
                raise ValueError(f"Existing SCF source values differ: {item.code}")
            if not control.source_values:
                control.source_values = item.source_values
                missing.append(control)
        if missing:
            SCFControl.objects.using(alias).bulk_update(missing, ["source_values"], batch_size=100)
        if not existing.is_builtin or not existing.source_columns:
            manager.filter(pk=existing.pk).update(is_builtin=True, source_columns=data["source_columns"])
        return
    # Same version, different legacy source: coexist without changing its UUID,
    # importer, content, assessments, baselines, snapshots, or any through table.
    release = manager.create(
        version=VERSION,
        is_builtin=True,
        source_hash=SOURCE_HASH,
        source_name="SCF 2026.3 · application distribution",
        source_columns=data["source_columns"],
        imported_by=None,
        summary=data["summary"],
    )
    domain_order: dict[str, str] = {}
    for item in parsed.controls:
        domain_order.setdefault(item.domain_code, item.domain_name)
    domains = [
        SCFDomain(release=release, code=code, name=name, sort_order=index)
        for index, (code, name) in enumerate(domain_order.items())
    ]
    SCFDomain.objects.using(alias).bulk_create(domains, batch_size=500)
    domains_by_code = {item.code: item for item in domains}
    controls = [
        SCFControl(
            release=release,
            domain=domains_by_code[item.domain_code],
            code=item.code,
            source_domain_name=item.domain_name,
            title=item.title,
            description=item.description,
            cadence=item.cadence,
            source_cadence=item.source_cadence,
            question=item.question,
            weight=item.weight,
            pptdf=item.pptdf,
            nist_function=item.nist_function,
            scrm_tiers=item.scrm_tiers,
            solutions=item.solutions,
            maturity_criteria=item.maturity_criteria,
            community_reference=item.community_reference,
            errata=item.errata,
            deprecated=item.deprecated,
            content_hash=item.content_hash,
            source_order=item.source_order,
            source_values=item.source_values,
        )
        for item in parsed.controls
    ]
    SCFControl.objects.using(alias).bulk_create(controls, batch_size=1000)
    controls_by_code = {item.code: item for item in controls}
    parsed_by_code = {item.code: item for item in parsed.controls}
    parent_updates = []
    for code, control in controls_by_code.items():
        parent_code = parsed_by_code[code].parent_code
        if parent_code:
            control.parent = controls_by_code[parent_code]
            parent_updates.append(control)
    if parent_updates:
        SCFControl.objects.using(alias).bulk_update(parent_updates, ["parent"], batch_size=1000)

    mapping_counts: defaultdict[str, int] = defaultdict(int)
    for item in parsed.controls:
        for key, values in item.mappings.items():
            mapping_counts[key] += len(values)
    sources = [
        SCFReferenceSource(
            release=release,
            key=item.key,
            name=item.name,
            raw_header=item.raw_header,
            kind=item.kind,
            header_lines=item.header_lines,
            source_order=item.source_order,
            mapping_count=mapping_counts[item.key],
        )
        for item in parsed.sources
    ]
    SCFReferenceSource.objects.using(alias).bulk_create(sources, batch_size=500)
    sources_by_key = {item.key: item for item in sources}
    reference_keys = {
        (source_key, reference)
        for item in parsed.controls
        for source_key, references in item.mappings.items()
        for reference in references
    }
    references = [
        SCFReference(source=sources_by_key[source_key], reference=reference)
        for source_key, reference in sorted(reference_keys)
    ]
    SCFReference.objects.using(alias).bulk_create(references, batch_size=2000)
    references_by_key = {(item.source.key, item.reference): item for item in references}
    control_mappings = [
        SCFControlReferenceMapping(
            control=controls_by_code[item.code],
            reference=references_by_key[(source_key, reference)],
        )
        for item in parsed.controls
        for source_key, values in item.mappings.items()
        for reference in values
    ]
    SCFControlReferenceMapping.objects.using(alias).bulk_create(control_mappings, batch_size=4000)

    erl_codes = sorted({code for item in parsed.controls for code in item.erl_codes})
    erl_items = [SCFEvidenceRequest(release=release, code=code) for code in erl_codes]
    SCFEvidenceRequest.objects.using(alias).bulk_create(erl_items, batch_size=500)
    erl_by_code = {item.code: item for item in erl_items}
    erl_through = SCFEvidenceRequest.controls.through
    erl_links = [
        erl_through(scfevidencerequest_id=erl_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.erl_codes
    ]
    erl_through.objects.using(alias).bulk_create(erl_links, batch_size=4000)

    risk_codes = sorted({code for item in parsed.controls for code in item.risk_codes})
    risks = [SCFRiskReference(release=release, code=code) for code in risk_codes]
    SCFRiskReference.objects.using(alias).bulk_create(risks, batch_size=500)
    risks_by_code = {item.code: item for item in risks}
    risk_through = SCFRiskReference.controls.through
    risk_links = [
        risk_through(scfriskreference_id=risks_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.risk_codes
    ]
    risk_through.objects.using(alias).bulk_create(risk_links, batch_size=4000)

    threat_codes = sorted({code for item in parsed.controls for code in item.threat_codes})
    threats = [SCFThreatReference(release=release, code=code) for code in threat_codes]
    SCFThreatReference.objects.using(alias).bulk_create(threats, batch_size=500)
    threats_by_code = {item.code: item for item in threats}
    threat_through = SCFThreatReference.controls.through
    threat_links = [
        threat_through(
            scfthreatreference_id=threats_by_code[code].pk,
            scfcontrol_id=controls_by_code[item.code].pk,
        )
        for item in parsed.controls
        for code in item.threat_codes
    ]
    threat_through.objects.using(alias).bulk_create(threat_links, batch_size=4000)
    return release


class Migration(migrations.Migration):
    dependencies = [("compliance", "0007_builtin_catalog_origin")]
    # Rollback retains the catalog and every link. Downgrading the origin schema
    # is possible only if its previous unique-version constraint is satisfied.
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
