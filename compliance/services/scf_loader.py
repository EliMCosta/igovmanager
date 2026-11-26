"""Idempotent, hash-verified loader and active-edition resolver for bundled SCF catalogs."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q

from compliance.models import (
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceEdition,
    SCFReferenceSource,
    SCFRiskCatalogEntry,
    SCFRiskReference,
    SCFThreatCatalogEntry,
    SCFThreatReference,
)
from compliance.scf_versioning import (
    control_body_hash,
    control_requirement_hash,
    control_translation_hash,
    domain_translation_hash,
    objective_statement_hash,
    parse_scf_version,
    reference_entry_translation_hash,
)
from core.models import AuditEvent, lock_task_graph

REFERENCE_DATA_ROOT = Path(__file__).resolve().parent.parent / "reference_data"
_VERSION_DIR_RE = re.compile(r"^20\d{2}\.\d+$")
REQUIRED_BUNDLE_FILES = ("catalog.json", "matrix.json", "controls.json.gz", "objectives.json.gz")


def available_bundled_editions(*, root: Path = REFERENCE_DATA_ROOT) -> list[str]:
    """Return bundled SCF edition versions sorted newest-first by semantic version."""
    if not root.is_dir():
        return []
    versions = [
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and _VERSION_DIR_RE.fullmatch(entry.name) and (entry / "manifest.json").is_file()
    ]
    return sorted(versions, key=parse_scf_version, reverse=True)


def latest_bundled_version(*, root: Path = REFERENCE_DATA_ROOT) -> str | None:
    editions = available_bundled_editions(root=root)
    return editions[0] if editions else None


def active_scf_release(*, using: str = DEFAULT_DB_ALIAS) -> SCFCatalogRelease | None:
    """Return the newest built-in SCF catalog release (logical active edition)."""
    return (
        SCFCatalogRelease.objects.using(using)
        .filter(is_builtin=True)
        .order_by("-version_year", "-version_minor", "-created_at")
        .first()
    )


def previous_scf_release(version: str, *, using: str = DEFAULT_DB_ALIAS) -> SCFCatalogRelease | None:
    year, minor = parse_scf_version(version)
    return (
        SCFCatalogRelease.objects.using(using)
        .filter(is_builtin=True)
        .filter(Q(version_year__lt=year) | Q(version_year=year, version_minor__lt=minor))
        .order_by("-version_year", "-version_minor", "-created_at")
        .first()
    )


class CatalogPreviewOutdated(ValueError):
    """The predecessor used for the reviewed preview has changed."""


def active_reference_edition(*, using: str = DEFAULT_DB_ALIAS) -> SCFReferenceEdition | None:
    """Return the newest SCF risk/threat reference edition."""
    return (
        SCFReferenceEdition.objects.using(using)
        .order_by("-version_year", "-version_minor", "-created_at")
        .first()
    )


def verify_bundle(version: str, *, root: Path = REFERENCE_DATA_ROOT) -> dict:
    """Verify manifest integrity and SHA-256 hashes of all JSON/gzip assets before DB writes."""
    if not _VERSION_DIR_RE.fullmatch(str(version or "")):
        raise ValueError(f"Invalid SCF edition version: {version!r}")
    edition_dir = root / version
    manifest_path = edition_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"SCF {version} manifest is missing: {manifest_path}")
    manifest = json.loads(manifest_path.read_bytes())
    if manifest.get("version") != version:
        raise ValueError(
            f"SCF manifest version mismatch: expected {version!r}, got {manifest.get('version')!r}"
        )
    files = manifest.get("files") or {}
    source_hash = files.get("source.xlsx", "")
    if not source_hash or len(source_hash) != 64:
        raise ValueError(f"SCF {version} manifest is missing source.xlsx SHA-256")
    raw_files: dict[str, bytes] = {}
    for name in REQUIRED_BUNDLE_FILES:
        expected = files.get(name)
        if not expected:
            raise ValueError(f"SCF {version} manifest is missing hash for {name}")
        path = edition_dir / name
        if not path.is_file():
            raise ValueError(f"SCF {version} bundled asset is missing: {name}")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"SCF {version} bundled data hash mismatch: {name}")
        raw_files[name] = raw

    catalog_data = json.loads(raw_files["catalog.json"])
    controls_data = json.loads(gzip.decompress(raw_files["controls.json.gz"]))
    objectives_data = json.loads(gzip.decompress(raw_files["objectives.json.gz"]))
    if (
        catalog_data.get("version") != version
        or controls_data.get("version") != version
        or objectives_data.get("version") != version
    ):
        raise ValueError(f"SCF {version} internal JSON version mismatch")

    return {
        "version": version,
        "manifest": manifest,
        "source_hash": source_hash,
        "raw": raw_files,
        "catalog": catalog_data,
        "controls": controls_data,
        "objectives": objectives_data,
    }


def _sync_reference_edition(bundle: dict, *, using: str) -> tuple[SCFReferenceEdition, bool]:
    version = bundle["version"]
    year, minor = parse_scf_version(version)
    files = bundle["manifest"]["files"]
    source_hash = bundle["source_hash"]
    catalog_hash = files["catalog.json"]
    matrix_hash = files["matrix.json"]
    catalog_payload = gzip.compress(bundle["raw"]["catalog.json"], mtime=0)
    matrix_payload = gzip.compress(bundle["raw"]["matrix.json"], mtime=0)

    edition, created = SCFReferenceEdition.objects.using(using).get_or_create(
        version=version,
        defaults={
            "id": uuid5(NAMESPACE_URL, f"https://securecontrolsframework.com/scf/{version}"),
            "version_year": year,
            "version_minor": minor,
            "source_hash": source_hash,
            "catalog_hash": catalog_hash,
            "matrix_hash": matrix_hash,
            "catalog_payload": catalog_payload,
            "matrix_payload": matrix_payload,
        },
    )
    if (edition.source_hash, edition.catalog_hash, edition.matrix_hash) != (
        source_hash,
        catalog_hash,
        matrix_hash,
    ):
        raise ValueError(f"SCF {version} reference edition already exists with different source data")
    if (
        not edition.catalog_payload
        or not edition.matrix_payload
        or (
            edition.version_year,
            edition.version_minor,
        )
        != (year, minor)
    ):
        SCFReferenceEdition.objects.using(using).filter(pk=edition.pk).update(
            version_year=year,
            version_minor=minor,
            catalog_payload=catalog_payload,
            matrix_payload=matrix_payload,
        )
    data = bundle["catalog"]
    for kind, model in (("risks", SCFRiskCatalogEntry), ("threats", SCFThreatCatalogEntry)):
        manager = model.objects.using(using)
        existing_entries = {row.code: row for row in manager.filter(edition=edition)}
        to_create = []
        for row in data[kind]:
            entry = existing_entries.get(row["code"])
            if entry is not None:
                if any(getattr(entry, key) != value for key, value in row.items()):
                    raise ValueError(f"SCF {version} reference differs: {row['code']}")
                continue
            to_create.append(
                model(
                    id=uuid5(edition.id, f"{kind}/{row['code']}"),
                    edition=edition,
                    translation_hash=reference_entry_translation_hash(
                        grouping=row["grouping"],
                        title=row["title"],
                        description=row["description"],
                    ),
                    **row,
                )
            )
        if to_create:
            manager.bulk_create(to_create, batch_size=200)
    return edition, created


def _sync_control_release(
    bundle: dict,
    *,
    using: str,
    source_name: str | None = None,
    imported_by=None,
) -> tuple[SCFCatalogRelease, bool]:
    version = bundle["version"]
    year, minor = parse_scf_version(version)
    source_hash = bundle["source_hash"]
    data = bundle["controls"]
    objectives_list = bundle["objectives"]["objectives"]

    objectives_by_control: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for item in objectives_list:
        objectives_by_control[item["control"]].append((item["code"], item["statement"]))

    parsed_controls = [SimpleNamespace(**item) for item in data["controls"]]
    parsed_sources = [SimpleNamespace(**item) for item in data["sources"]]

    req_hashes = {
        item.code: getattr(item, "requirement_hash", "")
        or control_requirement_hash(
            code=item.code,
            title=item.title,
            description=item.description,
            question=item.question,
            maturity_criteria=item.maturity_criteria,
            deprecated=item.deprecated,
            objectives=objectives_by_control.get(item.code, ()),
        )
        for item in parsed_controls
    }
    body_hashes = {
        item.code: getattr(item, "body_hash", "")
        or control_body_hash(
            title=item.title,
            description=item.description,
            question=item.question,
            maturity_criteria=item.maturity_criteria,
            deprecated=item.deprecated,
            objective_statements=(stmt for _, stmt in objectives_by_control.get(item.code, ())),
        )
        for item in parsed_controls
    }

    manager = SCFCatalogRelease.objects.using(using)
    existing = manager.filter(is_builtin=True, version=version).first()
    existing = existing or manager.filter(source_hash=source_hash).first()
    if existing is not None:
        expected = {c.code: c.content_hash for c in parsed_controls}
        stored = dict(
            SCFControl.objects.using(using).filter(release=existing).values_list("code", "content_hash")
        )
        if (
            existing.version != version
            or existing.source_hash != source_hash
            or stored != expected
            or existing.summary != data["summary"]
        ):
            raise ValueError(
                f"Existing SCF {version} builtin edition differs from the frozen bundle; investigate before upgrading"
            )
        controls_map = {c.code: c for c in SCFControl.objects.using(using).filter(release=existing)}
        missing_hashes = []
        for code, control in controls_map.items():
            changed = False
            if not control.requirement_hash:
                control.requirement_hash = req_hashes[code]
                changed = True
            if not control.body_hash:
                control.body_hash = body_hashes[code]
                changed = True
            if not control.translation_hash:
                control.translation_hash = control_translation_hash(
                    title=control.title,
                    description=control.description,
                    question=control.question,
                    maturity_criteria=control.maturity_criteria,
                    solutions=control.solutions,
                )
                changed = True
            if changed:
                missing_hashes.append(control)
        if missing_hashes:
            SCFControl.objects.using(using).bulk_update(
                missing_hashes, ["requirement_hash", "body_hash", "translation_hash"], batch_size=500
            )
        if not existing.is_builtin or (existing.version_year, existing.version_minor) != (year, minor):
            manager.filter(pk=existing.pk).update(
                is_builtin=True,
                version_year=year,
                version_minor=minor,
            )
        _sync_objectives(existing, controls_map, objectives_list, version=version, using=using)
        return existing, False

    release = manager.create(
        version=version,
        version_year=year,
        version_minor=minor,
        is_builtin=True,
        source_hash=source_hash,
        source_name=source_name or f"SCF {version} · application distribution",
        source_columns=data["source_columns"],
        imported_by=imported_by,
        summary=data["summary"],
    )
    domain_order: dict[str, str] = {}
    for item in parsed_controls:
        domain_order.setdefault(item.domain_code, item.domain_name)
    domains = [
        SCFDomain(
            release=release,
            code=code,
            name=name,
            sort_order=index,
            translation_hash=domain_translation_hash(name),
        )
        for index, (code, name) in enumerate(domain_order.items())
    ]
    SCFDomain.objects.using(using).bulk_create(domains, batch_size=500)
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
            requirement_hash=req_hashes[item.code],
            body_hash=body_hashes[item.code],
            translation_hash=control_translation_hash(
                title=item.title,
                description=item.description,
                question=item.question,
                maturity_criteria=item.maturity_criteria,
                solutions=item.solutions,
            ),
            source_order=item.source_order,
            source_values=item.source_values,
        )
        for item in parsed_controls
    ]
    SCFControl.objects.using(using).bulk_create(controls, batch_size=1000)
    controls_by_code = {item.code: item for item in controls}
    parsed_by_code = {item.code: item for item in parsed_controls}
    parent_updates = []
    for code, control in controls_by_code.items():
        parent_code = parsed_by_code[code].parent_code
        if parent_code:
            control.parent = controls_by_code[parent_code]
            parent_updates.append(control)
    if parent_updates:
        SCFControl.objects.using(using).bulk_update(parent_updates, ["parent"], batch_size=1000)

    mapping_counts: defaultdict[str, int] = defaultdict(int)
    for item in parsed_controls:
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
        for item in parsed_sources
    ]
    SCFReferenceSource.objects.using(using).bulk_create(sources, batch_size=500)
    sources_by_key = {item.key: item for item in sources}
    reference_keys = {
        (source_key, reference)
        for item in parsed_controls
        for source_key, references in item.mappings.items()
        for reference in references
    }
    references = [
        SCFReference(source=sources_by_key[source_key], reference=reference)
        for source_key, reference in sorted(reference_keys)
    ]
    SCFReference.objects.using(using).bulk_create(references, batch_size=2000)
    references_by_key = {(item.source.key, item.reference): item for item in references}
    control_mappings = [
        SCFControlReferenceMapping(
            control=controls_by_code[item.code],
            reference=references_by_key[(source_key, reference)],
        )
        for item in parsed_controls
        for source_key, values in item.mappings.items()
        for reference in values
    ]
    SCFControlReferenceMapping.objects.using(using).bulk_create(control_mappings, batch_size=4000)

    erl_codes = sorted({code for item in parsed_controls for code in item.erl_codes})
    erl_items = [SCFEvidenceRequest(release=release, code=code) for code in erl_codes]
    SCFEvidenceRequest.objects.using(using).bulk_create(erl_items, batch_size=500)
    erl_by_code = {item.code: item for item in erl_items}
    erl_through = SCFEvidenceRequest.controls.through
    erl_through.objects.using(using).bulk_create(
        [
            erl_through(
                scfevidencerequest_id=erl_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk
            )
            for item in parsed_controls
            for code in item.erl_codes
        ],
        batch_size=4000,
    )

    risk_codes = sorted({code for item in parsed_controls for code in item.risk_codes})
    risks = [SCFRiskReference(release=release, code=code) for code in risk_codes]
    SCFRiskReference.objects.using(using).bulk_create(risks, batch_size=500)
    risks_by_code = {item.code: item for item in risks}
    risk_through = SCFRiskReference.controls.through
    risk_through.objects.using(using).bulk_create(
        [
            risk_through(
                scfriskreference_id=risks_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk
            )
            for item in parsed_controls
            for code in item.risk_codes
        ],
        batch_size=4000,
    )

    threat_codes = sorted({code for item in parsed_controls for code in item.threat_codes})
    threats = [SCFThreatReference(release=release, code=code) for code in threat_codes]
    SCFThreatReference.objects.using(using).bulk_create(threats, batch_size=500)
    threats_by_code = {item.code: item for item in threats}
    threat_through = SCFThreatReference.controls.through
    threat_through.objects.using(using).bulk_create(
        [
            threat_through(
                scfthreatreference_id=threats_by_code[code].pk,
                scfcontrol_id=controls_by_code[item.code].pk,
            )
            for item in parsed_controls
            for code in item.threat_codes
        ],
        batch_size=4000,
    )

    _sync_objectives(release, controls_by_code, objectives_list, version=version, using=using)
    return release, True


def _sync_objectives(
    release: SCFCatalogRelease,
    controls_by_code: dict[str, SCFControl],
    objectives_list: list[dict],
    *,
    version: str,
    using: str,
) -> None:
    ao_controls = {item["control"] for item in objectives_list}
    if not ao_controls <= set(controls_by_code):
        raise ValueError(f"SCF {version} assessment objectives reference unknown controls")
    manager = SCFAssessmentObjective.objects.using(using)
    expected = {
        (controls_by_code[item["control"]].pk, item["code"]): (
            item["statement"],
            item["source_row"],
            item["source_metadata"],
        )
        for item in objectives_list
    }
    for row in manager.filter(control__release=release):
        if expected.pop((row.control_id, row.code), None) != (
            row.statement,
            row.source_row,
            row.source_metadata,
        ):
            raise ValueError(f"Existing SCF {version} assessment objective differs: {row.code}")
    if expected:
        manager.bulk_create(
            [
                SCFAssessmentObjective(
                    control_id=control_id,
                    code=code,
                    statement=statement,
                    statement_hash=objective_statement_hash(statement),
                    source_row=source_row,
                    source_metadata=metadata,
                )
                for (control_id, code), (statement, source_row, metadata) in expected.items()
            ],
            batch_size=1000,
        )


def install_verified_bundle(
    bundle: dict,
    *,
    using: str = DEFAULT_DB_ALIAS,
    record_audit: bool = True,
    audit_action: str = "SCF_CATALOG_EDITION_INSTALLED",
    actor=None,
    source: str = "SYSTEM",
    source_name: str | None = None,
    equivalence_overrides: dict[str, str] | None = None,
    reviewed_plan: dict | None = None,
) -> dict:
    """Install a verified in-memory bundle (from disk or UI import) and persist equivalences."""
    from compliance.services.scf_equivalence import compute_equivalences_for_preview, persist_equivalences

    target = bundle["version"]
    with transaction.atomic(using=using):
        lock_task_graph(using=using)
        previous_release = previous_scf_release(target, using=using)
        if reviewed_plan is not None:
            previous_id = str(previous_release.pk) if previous_release is not None else ""
            if reviewed_plan.get("source_release_id") != previous_id:
                raise CatalogPreviewOutdated
        edition, edition_created = _sync_reference_edition(bundle, using=using)
        release, release_created = _sync_control_release(
            bundle, using=using, source_name=source_name, imported_by=actor
        )
        equivalences_created = 0
        if release_created and previous_release is not None:
            eq_plan = reviewed_plan
            if eq_plan is None:
                eq_plan = compute_equivalences_for_preview(
                    previous_release,
                    bundle["controls"],
                    bundle["objectives"],
                    equivalence_overrides=equivalence_overrides,
                    using=using,
                )
            equivalences_created = persist_equivalences(previous_release, release, eq_plan, using=using)
        if edition_created or release_created:
            from compliance.services.scf_translations import sync_initialized_languages_for_edition

            sync_initialized_languages_for_edition(release.version, using=using)
        if record_audit and (edition_created or release_created) and using == DEFAULT_DB_ALIAS:
            AuditEvent.append(
                action=audit_action,
                object_type="compliance.scfcatalogrelease",
                object_id=str(release.pk),
                actor=actor,
                source=source,
                after={
                    "version": release.version,
                    "source_hash": release.source_hash,
                    "controls": release.summary.get("controls", 0),
                    "reference_edition_id": str(edition.pk),
                    "equivalences_created": equivalences_created,
                },
            )
    return {
        "version": target,
        "status": "installed" if (edition_created or release_created) else "unchanged",
        "release_id": str(release.pk),
        "reference_edition_id": str(edition.pk),
        "equivalences_created": equivalences_created,
    }


def sync_scf_edition(
    version: str | None = None,
    *,
    using: str = DEFAULT_DB_ALIAS,
    root: Path = REFERENCE_DATA_ROOT,
    record_audit: bool = True,
) -> dict:
    """Install (or verify if already present) the specified or latest bundled SCF edition."""
    target = version or latest_bundled_version(root=root)
    if not target:
        raise ValueError(f"No bundled SCF editions found in {root}")
    bundle = verify_bundle(target, root=root)
    return install_verified_bundle(bundle, using=using, record_audit=record_audit)


def check_scf_catalogs(
    *,
    using: str = DEFAULT_DB_ALIAS,
    root: Path = REFERENCE_DATA_ROOT,
    offline: bool = False,
) -> list[str]:
    """Return a list of integrity or sync errors across bundled and installed SCF editions."""
    errors: list[str] = []
    editions = available_bundled_editions(root=root)
    if not editions:
        return [f"No bundled SCF editions found in {root}"]
    verified: dict[str, dict] = {}
    for version in editions:
        try:
            verified[version] = verify_bundle(version, root=root)
        except ValueError as exc:
            errors.append(str(exc))
    if offline or errors:
        return errors

    latest = editions[0]
    bundle = verified[latest]
    release = SCFCatalogRelease.objects.using(using).filter(is_builtin=True, version=latest).first()
    if release is None:
        errors.append(f"Latest bundled SCF control edition {latest} is not installed")
    elif release.source_hash != bundle["source_hash"]:
        errors.append(f"Installed SCF control edition {latest} source_hash differs from manifest")

    ref_edition = SCFReferenceEdition.objects.using(using).filter(version=latest).first()
    if ref_edition is None:
        errors.append(f"Latest bundled SCF reference edition {latest} is not installed")
    elif ref_edition.source_hash != bundle["source_hash"]:
        errors.append(f"Installed SCF reference edition {latest} source_hash differs from manifest")
    return errors
