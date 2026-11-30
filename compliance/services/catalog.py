"""Parse official SCF sources during release preparation; no runtime catalog writes."""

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
from django.utils.text import slugify
from django.utils.translation import gettext

from compliance.models import (
    ControlCadence,
    ReferenceSourceKind,
)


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


def parse_scf_csv(content: bytes, *, column_overrides: dict[str, str] | None = None) -> ParsedCatalog:
    if len(content) > MAX_CATALOG_SIZE:
        raise CatalogParseError(
            gettext("The catalog exceeds the maximum allowed size ({limit} MB).").format(
                limit=MAX_CATALOG_SIZE // (1024 * 1024)
            )
        )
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
    return parse_scf_rows(headers, rows, column_overrides=column_overrides)


def parse_scf_rows(
    headers: list[str],
    rows,
    *,
    column_overrides: dict[str, str] | None = None,
) -> ParsedCatalog:
    """Parse already-tokenized SCF control rows without a CSV serialize/parse round-trip."""
    overrides = {k: str(v).strip() for k, v in (column_overrides or {}).items() if str(v or "").strip()}

    def _override_index(key: str) -> int | None:
        if key not in overrides:
            return None
        return _optional_index(headers, overrides[key])

    if len(headers) < 24:
        raise CatalogParseError(
            gettext("The CSV does not contain the expected structural columns of the SCF.")
        )

    def _req(key: str, default_header: str) -> int:
        idx = _override_index(key)
        if idx is not None:
            return idx
        return _required_index(headers, default_header)

    def _find(key: str, predicate, description: str) -> int:
        idx = _override_index(key)
        if idx is not None:
            return idx
        return _find_index(headers, predicate, description)

    indexes = {
        "domain": _req("domain", "SCF Domain"),
        "title": _req("title", "SCF Control"),
        "code": _req("code", "SCF #"),
        "description": _req("description", "Secure Controls Framework (SCF) Control Description"),
        "cadence": _req("cadence", "Conformity Validation Cadence"),
        "erl": _req("erl", "Evidence Request List (ERL) #"),
        "question": _req("question", "SCF Control Question"),
        "weight": _req("weight", "Relative Control Weighting"),
        "pptdf": _req("pptdf", "PPTDF Applicability"),
        "nist": _req("nist", "NIST CSF Function Grouping"),
    }
    solution_indexes: dict[str, int] = {}
    for sol_key in ("micro_small", "small", "medium", "large", "enterprise"):
        idx = _override_index(f"solutions.{sol_key}")
        if idx is not None:
            solution_indexes[sol_key] = idx
    for index, header in enumerate(headers):
        key = _header_key(header)
        if not key.startswith("possible solutions & considerations"):
            continue
        if "micro-small business" in key:
            solution_indexes.setdefault("micro_small", index)
        elif "small business" in key:
            solution_indexes.setdefault("small", index)
        elif "medium business" in key:
            solution_indexes.setdefault("medium", index)
        elif "large business" in key:
            solution_indexes.setdefault("large", index)
        elif "enterprise" in key:
            solution_indexes.setdefault("enterprise", index)
    if set(solution_indexes) != {"micro_small", "small", "medium", "large", "enterprise"}:
        raise CatalogParseError(gettext("The five columns of solutions per size were not found."))

    tier_indexes: list[int] = []
    for tier_num, tier in enumerate(("tier 1 strategic", "tier 2 operational", "tier 3 tactical"), start=1):
        tier_indexes.append(
            _find(
                f"scrm_tiers.{tier_num}",
                lambda value, tier=tier: value.startswith("scrm focus") and tier in value,
                tier,
            )
        )
    maturity_indexes: list[int] = []
    for level in range(6):
        maturity_indexes.append(
            _find(
                f"maturity.{level}",
                lambda value, level=level: value.startswith(f"scr-cmm level {level}"),
                f"SCR-CMM Level {level}",
            )
        )

    community_index = _find(
        "community", lambda value: value == "scf community derived", "SCF Community Derived"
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
    minimum_requirements_index = _find(
        "minimum_requirements",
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
    errata_index = _find("errata", lambda value: value.startswith("errata "), "Errata <version>")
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
