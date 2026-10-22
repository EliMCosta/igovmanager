from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext

from compliance.models import (
    CatalogImportStatus,
    ControlCadence,
    ReferenceSourceKind,
    SCFCatalogImport,
    SCFCatalogRelease,
    SCFControl,
    SCFControlReferenceMapping,
    SCFDomain,
    SCFEvidenceRequest,
    SCFReference,
    SCFReferenceSource,
    SCFRiskReference,
    SCFThreatReference,
)
from core.models import AuditEvent


class CatalogParseError(ValidationError):
    pass


MAX_CATALOG_SIZE = 20 * 1024 * 1024


@dataclass(slots=True)
class ParsedSource:
    key: str
    name: str
    raw_header: str
    kind: str
    header_lines: list[str]
    source_order: int


@dataclass(slots=True)
class ParsedControl:
    code: str
    domain_code: str
    domain_name: str
    parent_code: str
    title: str
    description: str
    cadence: str
    source_cadence: str
    question: str
    weight: int
    pptdf: str
    nist_function: str
    scrm_tiers: dict[str, str]
    solutions: dict[str, str]
    maturity_criteria: dict[str, str]
    community_reference: str
    errata: str
    deprecated: bool
    content_hash: str
    source_order: int
    mappings: dict[str, list[str]]
    erl_codes: list[str]
    risk_codes: list[str]
    threat_codes: list[str]


@dataclass(slots=True)
class ParsedCatalog:
    version: str
    controls: list[ParsedControl]
    sources: list[ParsedSource]
    warnings: list[str]
    summary: dict[str, int]


def _header_key(value: str) -> str:
    return " ".join(str(value or "").replace("\r", "\n").split()).casefold()


def _lines(value: str) -> list[str]:
    return [line.strip() for line in str(value or "").replace("\r", "\n").split("\n") if line.strip()]


def _unique_lines(value: str) -> list[str]:
    return list(dict.fromkeys(_lines(value)))


def _literal_lines(value: str) -> list[str]:
    lines = str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return list(dict.fromkeys(line for line in lines if line.strip()))


def _source_key(kind: str, header: str) -> str:
    normalized = _header_key(header)
    readable = slugify("-".join(_lines(header)))[:150] or kind.casefold()
    digest = hashlib.sha256(normalized.encode()).hexdigest()[:12]
    return f"{kind.casefold()}-{readable}-{digest}"


def _content_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _csv_rows(reader):
    while True:
        try:
            yield next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            raise CatalogParseError(
                gettext("Structurally invalid CSV near line {value0}: {value1}.").format(
                    value0=f"{reader.line_num}", value1=f"{exc}"
                )
            ) from exc


def _optional_index(headers: list[str], expected: str) -> int | None:
    expected_key = _header_key(expected)
    for index, header in enumerate(headers):
        if _header_key(header) == expected_key:
            return index
    return None


def _required_index(headers: list[str], expected: str) -> int:
    index = _optional_index(headers, expected)
    if index is not None:
        return index
    raise CatalogParseError(gettext("Compulsory column absent: {value0}.").format(value0=f"{expected}"))


def _find_index(headers: list[str], predicate, description: str) -> int:
    for index, header in enumerate(headers):
        if predicate(_header_key(header)):
            return index
    raise CatalogParseError(gettext("Compulsory column absent: {value0}.").format(value0=f"{description}"))


def _cadence(raw: str, row_number: int, warnings: list[str]) -> str:
    value = raw.strip().casefold()
    mapping = {
        "monthly": ControlCadence.MONTHLY,
        "quarterly": ControlCadence.QUARTERLY,
        "semi-annual": ControlCadence.SEMIANNUAL,
        "semiannual": ControlCadence.SEMIANNUAL,
        "annual": ControlCadence.ANNUAL,
        "on demand": ControlCadence.ON_DEMAND,
        "on-demand": ControlCadence.ON_DEMAND,
    }
    if not value:
        warnings.append(gettext("Row {value0}: validation cadence is not defined.").format(value0=row_number))
        return ControlCadence.UNSPECIFIED
    if value not in mapping:
        warnings.append(
            gettext("Row {value0}: unknown cadence preserved as unspecified: {value1}.").format(
                value0=row_number, value1=repr(raw)
            )
        )
        return ControlCadence.UNSPECIFIED
    return mapping[value]


def parse_scf_csv(content: bytes) -> ParsedCatalog:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CatalogParseError(gettext("CSV should use UTF-8 encoding.")) from exc
    if "\x00" in text:
        raise CatalogParseError(gettext("CSV contains invalid bytes NUL for UTF-8 text."))
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        rows = _csv_rows(reader)
        headers = next(rows)
    except StopIteration as exc:
        raise CatalogParseError(gettext("The file does not contain a valid CSV header.")) from exc
    if len(headers) < 24:
        raise CatalogParseError(
            gettext("The CSV does not contain the expected structural columns of the SCF.")
        )

    indexes = {
        "domain": _required_index(headers, "SCF Domain"),
        "title": _required_index(headers, "SCF Control"),
        "code": _required_index(headers, "SCF #"),
        "description": _required_index(headers, "Secure Controls Framework (SCF) Control Description"),
        "cadence": _required_index(headers, "Conformity Validation Cadence"),
        "erl": _required_index(headers, "Evidence Request List (ERL) #"),
        "question": _required_index(headers, "SCF Control Question"),
        "weight": _required_index(headers, "Relative Control Weighting"),
        "pptdf": _required_index(headers, "PPTDF Applicability"),
        "nist": _required_index(headers, "NIST CSF Function Grouping"),
    }
    solution_indexes: dict[str, int] = {}
    for index, header in enumerate(headers):
        key = _header_key(header)
        if not key.startswith("possible solutions & considerations"):
            continue
        if "micro-small business" in key:
            solution_indexes["micro_small"] = index
        elif "small business" in key:
            solution_indexes["small"] = index
        elif "medium business" in key:
            solution_indexes["medium"] = index
        elif "large business" in key:
            solution_indexes["large"] = index
        elif "enterprise" in key:
            solution_indexes["enterprise"] = index
    if set(solution_indexes) != {"micro_small", "small", "medium", "large", "enterprise"}:
        raise CatalogParseError(gettext("The five columns of solutions per size were not found."))

    tier_indexes: list[int] = []
    for tier in ("tier 1 strategic", "tier 2 operational", "tier 3 tactical"):
        tier_indexes.append(
            _find_index(
                headers, lambda value, tier=tier: value.startswith("scrm focus") and tier in value, tier
            )
        )
    maturity_indexes: list[int] = []
    for level in range(6):
        maturity_indexes.append(
            _find_index(
                headers,
                lambda value, level=level: value.startswith(f"scr-cmm level {level}"),
                f"SCR-CMM Level {level}",
            )
        )

    community_index = _find_index(
        headers, lambda value: value == "scf community derived", "SCF Community Derived"
    )
    external_start = next(
        (
            index
            for index in range(community_index + 1, len(headers))
            if not _header_key(headers[index]).startswith("scf ")
        ),
        None,
    )
    if external_start is None:
        raise CatalogParseError(gettext("Unable to locate start of external mappings."))
    minimum_requirements_index = _find_index(
        headers,
        lambda value: value.startswith("minimum security requirements"),
        "Minimum Security Requirements",
    )
    profile_indexes = list(range(community_index + 1, external_start))
    external_indexes = list(range(external_start, minimum_requirements_index))

    risk_summary_index = _optional_index(headers, "Risk Threat Summary")
    threat_summary_index = _optional_index(headers, "Control Threat Summary")
    risk_indexes = [
        index for index, header in enumerate(headers) if _header_key(header).startswith("risk r-")
    ]
    threat_indexes = [
        index
        for index, header in enumerate(headers)
        if _header_key(header).startswith(("threat nt-", "threat mt-"))
    ]
    errata_index = _find_index(headers, lambda value: value.startswith("errata "), "Errata <version>")
    version_match = re.search(r"\b(20\d{2})[.\-](\d+)\b", _header_key(headers[errata_index]))
    if not version_match:
        raise CatalogParseError(gettext("Unable to identify version in errata header."))
    version = f"{version_match.group(1)}.{int(version_match.group(2))}"

    sources: list[ParsedSource] = []
    source_by_index: dict[int, ParsedSource] = {}
    source_keys: set[str] = set()
    for kind, source_indexes in (
        (ReferenceSourceKind.PROFILE, profile_indexes),
        (ReferenceSourceKind.EXTERNAL, external_indexes),
    ):
        for index in source_indexes:
            header_lines = _lines(headers[index])
            if not header_lines:
                raise CatalogParseError(
                    gettext("Empty fonthead in column {value0}.").format(value0=f"{index + 1}")
                )
            source_key = _source_key(kind, headers[index])
            if source_key in source_keys:
                raise CatalogParseError(
                    gettext("Duplicate source header: {value0}.").format(value0=f"{headers[index]!r}")
                )
            source_keys.add(source_key)
            source = ParsedSource(
                key=source_key,
                name=" · ".join(header_lines),
                raw_header=headers[index],
                kind=kind,
                header_lines=header_lines,
                source_order=index,
            )
            sources.append(source)
            source_by_index[index] = source

    warnings: list[str] = []
    controls: list[ParsedControl] = []
    seen_codes: set[str] = set()
    domains: OrderedDict[str, str] = OrderedDict()
    source_mapping_counts: defaultdict[str, int] = defaultdict(int)
    external_mapping_count = 0
    profile_mapping_count = 0
    risk_mapping_count = 0
    threat_mapping_count = 0
    erl_mapping_count = 0

    for row_number, row in enumerate(rows, start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(headers):
            raise CatalogParseError(
                gettext("Line {value0}: expected {value1} columns, received {value2}.").format(
                    value0=f"{row_number}", value1=f"{len(headers)}", value2=f"{len(row)}"
                )
            )
        code = row[indexes["code"]].strip()
        title = row[indexes["title"]]
        domain_name = row[indexes["domain"]]
        description = row[indexes["description"]]
        if not code or not title.strip() or not domain_name.strip() or not description.strip():
            raise CatalogParseError(
                gettext(
                    "Line {value0}: domain, code, name and description of the control are required."
                ).format(value0=f"{row_number}")
            )
        if code in seen_codes:
            raise CatalogParseError(
                gettext("Line {value0}: duplicate SCF code: {value1}.").format(
                    value0=f"{row_number}", value1=f"{code}"
                )
            )
        seen_codes.add(code)
        if "-" not in code:
            raise CatalogParseError(
                gettext("Line {value0}: invalid SCF code: {value1}.").format(
                    value0=f"{row_number}", value1=f"{code}"
                )
            )
        domain_code = code.split("-", 1)[0]
        canonical_domain_name = domain_name.strip()
        if domain_code in domains and domains[domain_code] != canonical_domain_name:
            warnings.append(
                gettext(
                    "Row {value0} ({value1}): domain label {value2} differs from {value3}; the row value was preserved in the control."
                ).format(
                    value0=row_number,
                    value1=code,
                    value2=repr(domain_name),
                    value3=repr(domains[domain_code]),
                )
            )
        domains.setdefault(domain_code, canonical_domain_name)
        parent_code = code.rsplit(".", 1)[0] if "." in code else ""
        try:
            weight = int(row[indexes["weight"]].strip())
        except ValueError as exc:
            raise CatalogParseError(
                gettext("Line {value0}: Invalid relative weight.").format(value0=f"{row_number}")
            ) from exc
        if not 0 <= weight <= 10:
            raise CatalogParseError(
                gettext("Line {value0}: relative weight should be between 0 and 10.").format(
                    value0=f"{row_number}"
                )
            )

        mappings: dict[str, list[str]] = {}
        for index, source in source_by_index.items():
            references = _literal_lines(row[index])
            if not references:
                continue
            mappings[source.key] = references
            source_mapping_counts[source.key] += len(references)
            if source.kind == ReferenceSourceKind.EXTERNAL:
                external_mapping_count += len(references)
            else:
                profile_mapping_count += len(references)

        risk_codes = [
            _lines(headers[index])[-1]
            for index in risk_indexes
            if row[index].strip() and _lines(headers[index])
        ]
        threat_codes = [
            _lines(headers[index])[-1]
            for index in threat_indexes
            if row[index].strip() and _lines(headers[index])
        ]
        if risk_summary_index is not None and set(_unique_lines(row[risk_summary_index])) != set(risk_codes):
            warnings.append(
                gettext(
                    "Row {value0} ({value1}): risk summary differs from individual columns; the individual columns were preserved."
                ).format(value0=row_number, value1=code)
            )
        if threat_summary_index is not None and set(_unique_lines(row[threat_summary_index])) != set(
            threat_codes
        ):
            warnings.append(
                gettext(
                    "Row {value0} ({value1}): threat summary differs from individual columns; the individual columns were preserved."
                ).format(value0=row_number, value1=code)
            )
        erl_codes = _unique_lines(row[indexes["erl"]])
        risk_mapping_count += len(risk_codes)
        threat_mapping_count += len(threat_codes)
        erl_mapping_count += len(erl_codes)
        source_cadence = row[indexes["cadence"]]
        solutions = {key: row[index] for key, index in solution_indexes.items()}
        maturity = {str(level): row[index] for level, index in enumerate(maturity_indexes)}
        scrm_tiers = {
            str(level): row[index] for level, index in enumerate(tier_indexes, start=1) if row[index].strip()
        }
        payload = {
            "code": code,
            "domain": domain_name,
            "title": title,
            "description": description,
            "cadence": source_cadence,
            "question": row[indexes["question"]],
            "weight": weight,
            "pptdf": row[indexes["pptdf"]],
            "nist": row[indexes["nist"]],
            "tiers": scrm_tiers,
            "solutions": solutions,
            "maturity": maturity,
            "community": row[community_index],
            "errata": row[errata_index],
            "mappings": mappings,
            "erl": erl_codes,
            "risks": risk_codes,
            "threats": threat_codes,
        }
        controls.append(
            ParsedControl(
                code=code,
                domain_code=domain_code,
                domain_name=domain_name,
                parent_code=parent_code,
                title=title,
                description=description,
                cadence=_cadence(source_cadence, row_number, warnings),
                source_cadence=source_cadence,
                question=row[indexes["question"]],
                weight=weight,
                pptdf=row[indexes["pptdf"]],
                nist_function=row[indexes["nist"]],
                scrm_tiers=scrm_tiers,
                solutions=solutions,
                maturity_criteria=maturity,
                community_reference=row[community_index],
                errata=row[errata_index],
                deprecated="[deprecated" in description.casefold()
                or "[deprecated" in row[indexes["question"]].casefold(),
                content_hash=_content_hash(payload),
                source_order=len(controls),
                mappings=mappings,
                erl_codes=erl_codes,
                risk_codes=risk_codes,
                threat_codes=threat_codes,
            )
        )

    if not controls:
        raise CatalogParseError(gettext("The CSV does not contain SCF controls."))
    missing_parents = sorted(
        {item.parent_code for item in controls if item.parent_code and item.parent_code not in seen_codes}
    )
    if missing_parents:
        raise CatalogParseError(gettext("Absent parent controls:") + ", ".join(missing_parents[:20]))
    active_external_sources = sum(
        bool(source_mapping_counts[source.key])
        for source in sources
        if source.kind == ReferenceSourceKind.EXTERNAL
    )
    summary = {
        "controls": len(controls),
        "domains": len(domains),
        "profiles": sum(source.kind == ReferenceSourceKind.PROFILE for source in sources),
        "external_sources": sum(source.kind == ReferenceSourceKind.EXTERNAL for source in sources),
        "active_external_sources": active_external_sources,
        "external_mappings": external_mapping_count,
        "profile_mappings": profile_mapping_count,
        "risk_mappings": risk_mapping_count,
        "threat_mappings": threat_mapping_count,
        "erl_mappings": erl_mapping_count,
        "warnings": len(warnings),
    }
    return ParsedCatalog(
        version=version,
        controls=controls,
        sources=sources,
        warnings=warnings,
        summary=summary,
    )


def catalog_diff(parsed: ParsedCatalog) -> dict[str, int | str]:
    current = SCFCatalogRelease.objects.order_by("-created_at").first()
    if not current:
        return {
            "from_version": "",
            "controls_added": len(parsed.controls),
            "controls_changed": 0,
            "controls_removed": 0,
            "sources_added": len(parsed.sources),
            "sources_removed": 0,
            "mappings_added": sum(
                len(values) for item in parsed.controls for values in item.mappings.values()
            ),
            "mappings_removed": 0,
        }
    existing_controls = dict(current.controls.values_list("code", "content_hash"))
    parsed_controls = {item.code: item.content_hash for item in parsed.controls}
    existing_sources = set(current.reference_sources.values_list("key", flat=True))
    parsed_sources = {item.key for item in parsed.sources}
    existing_mappings = set(
        SCFControlReferenceMapping.objects.filter(control__release=current).values_list(
            "control__code", "reference__source__key", "reference__reference"
        )
    )
    parsed_mappings = {
        (item.code, source_key, reference)
        for item in parsed.controls
        for source_key, references in item.mappings.items()
        for reference in references
    }
    return {
        "from_version": current.version,
        "controls_added": len(set(parsed_controls) - set(existing_controls)),
        "controls_changed": sum(
            existing_controls.get(code) != digest
            for code, digest in parsed_controls.items()
            if code in existing_controls
        ),
        "controls_removed": len(set(existing_controls) - set(parsed_controls)),
        "sources_added": len(parsed_sources - existing_sources),
        "sources_removed": len(existing_sources - parsed_sources),
        "mappings_added": len(parsed_mappings - existing_mappings),
        "mappings_removed": len(existing_mappings - parsed_mappings),
    }


@transaction.atomic
def create_catalog_import(content: bytes, filename: str, user) -> SCFCatalogImport:
    if not content:
        raise ValidationError(gettext("SCF's CSV is empty."))
    if len(content) > MAX_CATALOG_SIZE:
        raise ValidationError(gettext("The SCF CSV exceeds the 20 MiB limit."))
    digest = hashlib.sha256(content).hexdigest()
    if (
        SCFCatalogImport.objects.filter(source_hash=digest).exists()
        or SCFCatalogRelease.objects.filter(source_hash=digest).exists()
    ):
        raise ValidationError(gettext("This SCF file has already been sent before."))
    return SCFCatalogImport.objects.create(
        original_name=filename[:255],
        source_hash=digest,
        source_content=content,
        uploaded_by=user,
    )


@transaction.atomic
def stage_catalog_import(batch: SCFCatalogImport) -> SCFCatalogImport:
    batch = SCFCatalogImport.objects.select_for_update(of=("self",)).get(pk=batch.pk)
    if batch.status == CatalogImportStatus.VALIDATED:
        return batch
    if batch.status != CatalogImportStatus.UPLOADED or not batch.source_content:
        raise ValidationError(gettext("Import does not have a CSV pending for validation."))
    content = bytes(batch.source_content)
    batch.status = CatalogImportStatus.VALIDATING
    batch.save(update_fields=["status", "updated_at"])
    try:
        parsed = parse_scf_csv(content)
        if SCFCatalogRelease.objects.filter(version=parsed.version).exists():
            raise CatalogParseError(
                gettext("The SCF {value0} version has already been imported.").format(
                    value0=f"{parsed.version}"
                )
            )
        diff = catalog_diff(parsed)
    except ValidationError as exc:
        batch.status = CatalogImportStatus.FAILED
        batch.error = "; ".join(exc.messages)
        batch.source_content = None
        batch.save(update_fields=["status", "error", "source_content", "updated_at"])
        return batch
    batch.status = CatalogImportStatus.VALIDATED
    batch.detected_version = parsed.version
    batch.summary = parsed.summary
    batch.diff = diff
    batch.warnings = parsed.warnings
    batch.error = ""
    batch.save(
        update_fields=[
            "status",
            "detected_version",
            "summary",
            "diff",
            "warnings",
            "error",
            "updated_at",
        ]
    )
    return batch


def _bulk_create_catalog(parsed: ParsedCatalog, batch: SCFCatalogImport) -> SCFCatalogRelease:
    release = SCFCatalogRelease.objects.create(
        version=parsed.version,
        source_hash=batch.source_hash,
        source_name=batch.original_name,
        imported_by=batch.uploaded_by,
        summary=parsed.summary,
    )
    domain_order: OrderedDict[str, str] = OrderedDict()
    for item in parsed.controls:
        domain_order.setdefault(item.domain_code, item.domain_name)
    domains = [
        SCFDomain(release=release, code=code, name=name, sort_order=index)
        for index, (code, name) in enumerate(domain_order.items())
    ]
    SCFDomain.objects.bulk_create(domains, batch_size=500)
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
        )
        for item in parsed.controls
    ]
    SCFControl.objects.bulk_create(controls, batch_size=1000)
    controls_by_code = {item.code: item for item in controls}
    parsed_by_code = {item.code: item for item in parsed.controls}
    parent_updates = []
    for code, control in controls_by_code.items():
        parent_code = parsed_by_code[code].parent_code
        if parent_code:
            control.parent = controls_by_code[parent_code]
            parent_updates.append(control)
    if parent_updates:
        SCFControl.objects.bulk_update(parent_updates, ["parent"], batch_size=1000)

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
    SCFReferenceSource.objects.bulk_create(sources, batch_size=500)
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
    SCFReference.objects.bulk_create(references, batch_size=2000)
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
    SCFControlReferenceMapping.objects.bulk_create(control_mappings, batch_size=4000)

    erl_codes = sorted({code for item in parsed.controls for code in item.erl_codes})
    erl_items = [SCFEvidenceRequest(release=release, code=code) for code in erl_codes]
    SCFEvidenceRequest.objects.bulk_create(erl_items, batch_size=500)
    erl_by_code = {item.code: item for item in erl_items}
    erl_through = SCFEvidenceRequest.controls.through
    erl_links = [
        erl_through(scfevidencerequest_id=erl_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.erl_codes
    ]
    erl_through.objects.bulk_create(erl_links, batch_size=4000)

    risk_codes = sorted({code for item in parsed.controls for code in item.risk_codes})
    risks = [SCFRiskReference(release=release, code=code) for code in risk_codes]
    SCFRiskReference.objects.bulk_create(risks, batch_size=500)
    risks_by_code = {item.code: item for item in risks}
    risk_through = SCFRiskReference.controls.through
    risk_links = [
        risk_through(scfriskreference_id=risks_by_code[code].pk, scfcontrol_id=controls_by_code[item.code].pk)
        for item in parsed.controls
        for code in item.risk_codes
    ]
    risk_through.objects.bulk_create(risk_links, batch_size=4000)

    threat_codes = sorted({code for item in parsed.controls for code in item.threat_codes})
    threats = [SCFThreatReference(release=release, code=code) for code in threat_codes]
    SCFThreatReference.objects.bulk_create(threats, batch_size=500)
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
    threat_through.objects.bulk_create(threat_links, batch_size=4000)
    return release


@transaction.atomic
def confirm_catalog_import(batch: SCFCatalogImport) -> SCFCatalogRelease:
    batch = (
        SCFCatalogImport.objects.select_for_update(of=("self",))
        .select_related("uploaded_by")
        .get(pk=batch.pk)
    )
    if batch.status == CatalogImportStatus.COMPLETED:
        return SCFCatalogRelease.objects.get(source_hash=batch.source_hash)
    if batch.status != CatalogImportStatus.VALIDATED or not batch.source_content:
        raise ValidationError(gettext("The import is not ready for confirmation."))
    parsed = parse_scf_csv(bytes(batch.source_content))
    if parsed.version != batch.detected_version:
        raise ValidationError(gettext("The CSV version changed after validation."))
    if SCFCatalogRelease.objects.filter(version=parsed.version).exists():
        raise ValidationError(
            gettext("The SCF {value0} version has already been imported.").format(value0=f"{parsed.version}")
        )
    batch.status = CatalogImportStatus.PROCESSING
    batch.confirmed_at = timezone.now()
    batch.save(update_fields=["status", "confirmed_at", "updated_at"])
    release = _bulk_create_catalog(parsed, batch)
    batch.status = CatalogImportStatus.COMPLETED
    batch.completed_at = timezone.now()
    batch.source_content = None
    batch.summary = release.summary
    batch.save(update_fields=["status", "completed_at", "source_content", "summary", "updated_at"])
    AuditEvent.append(
        action="SCF_CATALOG_IMPORTED",
        object_type="compliance.scfcatalogrelease",
        object_id=str(release.pk),
        actor=batch.uploaded_by,
        source="SYSTEM",
        after={
            "version": release.version,
            "source_hash": release.source_hash,
            "summary": release.summary,
        },
    )
    return release
