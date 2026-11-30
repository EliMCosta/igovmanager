"""Extract any official SCF Excel workbook into a frozen, hash-verified edition bundle.

Official source repository:
    https://github.com/securecontrolsframework/securecontrolsframework

Supports both development CLI extraction and validated async UI workbook imports,
with optional sheet/column mapping overrides when a future SCF edition renames headers.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import shutil
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from compliance.scf_versioning import (
    control_body_hash,
    control_requirement_hash,
    objective_statement_hash,
    parse_scf_version,
)
from compliance.services.scf_xlsx_guard import MAX_WORKSHEET_COLUMNS, MAX_WORKSHEET_ROWS

RATINGS = ("Likely", "Possible", "Unlikely")
MATERIALITY = (
    "pre_tax_income_5_percent",
    "total_assets_0_5_percent",
    "total_equity_1_percent",
    "total_revenue_0_5_percent",
)
OBJECTIVE_METADATA = (
    "reciprocal_objectives",
    "parameters",
    "applicability",
    "rigor",
    "origins",
    "notes",
    "legacy_control",
    "cmmc_l1",
    "nist_800_53a",
    "nist_800_171a",
    "nist_800_171a_r3",
    "nist_800_172a",
)
SOURCE_REPOSITORY = "https://github.com/securecontrolsframework/securecontrolsframework"
SOURCE_URL = "https://securecontrolsframework.com/"
LICENSE_URL = "https://creativecommons.org/licenses/by-nd/4.0/"
COPYRIGHT = "Secure Controls Framework Council, LLC"
NOTICE = (
    "Original SCF content, unchanged; extracted into JSON for presentation. "
    "Local institutional records are maintained separately."
)

# Canonical structural columns for auto-mapping and UI header-override fallback.
REQUIRED_CONTROL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("domain", "SCF Domain"),
    ("title", "SCF Control"),
    ("code", "SCF #"),
    ("description", "Secure Controls Framework (SCF) Control Description"),
    ("cadence", "Conformity Validation Cadence"),
    ("erl", "Evidence Request List (ERL) #"),
    ("question", "SCF Control Question"),
    ("weight", "Relative Control Weighting"),
    ("pptdf", "PPTDF Applicability"),
    ("nist", "NIST CSF Function Grouping"),
    ("solutions.micro_small", "Possible Solutions & Considerations (Micro-Small Business)"),
    ("solutions.small", "Possible Solutions & Considerations (Small Business)"),
    ("solutions.medium", "Possible Solutions & Considerations (Medium Business)"),
    ("solutions.large", "Possible Solutions & Considerations (Large Business)"),
    ("solutions.enterprise", "Possible Solutions & Considerations (Enterprise)"),
    ("scrm_tiers.1", "SCRM Focus (TIER 1 Strategic)"),
    ("scrm_tiers.2", "SCRM Focus (TIER 2 Operational)"),
    ("scrm_tiers.3", "SCRM Focus (TIER 3 Tactical)"),
    ("maturity.0", "SCR-CMM Level 0"),
    ("maturity.1", "SCR-CMM Level 1"),
    ("maturity.2", "SCR-CMM Level 2"),
    ("maturity.3", "SCR-CMM Level 3"),
    ("maturity.4", "SCR-CMM Level 4"),
    ("maturity.5", "SCR-CMM Level 5"),
    ("community", "SCF Community Derived"),
    ("minimum_requirements", "Minimum Security Requirements"),
    ("errata", "Errata <version>"),
)


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _header_key(value) -> str:
    return " ".join(str(value or "").replace("\r", "\n").split()).casefold()


def _detect_version(book, explicit_version: str | None, *, sheet_overrides: dict | None = None) -> str:
    if explicit_version:
        year, minor = parse_scf_version(explicit_version)
        if not year:
            raise ValueError(f"Invalid SCF version format (expected YYYY.N): {explicit_version!r}")
        return f"{year}.{minor}"
    candidates = []
    sheet_names = list(book.sheetnames)
    if sheet_overrides and sheet_overrides.get("scf"):
        sheet_names = [sheet_overrides["scf"], *sheet_names]
    for name in sheet_names:
        match = re.search(r"\b(20\d{2})[.\-](\d+)\b", str(name).strip())
        if match and str(name).strip().casefold().startswith("scf"):
            ver = f"{match.group(1)}.{int(match.group(2))}"
            if ver not in candidates:
                candidates.append(ver)
    if len(candidates) == 1:
        return candidates[0]
    if sheet_overrides and sheet_overrides.get("scf") and candidates:
        return candidates[0]
    raise ValueError(
        f"Could not uniquely detect SCF version from sheets {book.sheetnames!r}; pass --version."
    )


def _resolve_sheet_optional(book, exact_name: str, prefix: str, override: str | None = None) -> str | None:
    if override and override in book.sheetnames:
        return override
    if exact_name and exact_name in book.sheetnames:
        return exact_name
    matches = [name for name in book.sheetnames if name.strip().startswith(prefix)]
    return matches[0] if len(matches) == 1 else None


def _resolve_sheet(book, exact_name: str, prefix: str, override: str | None = None) -> str:
    found = _resolve_sheet_optional(book, exact_name, prefix, override=override)
    if found:
        return found
    raise ValueError(f"Expected worksheet {exact_name!r} (or unique {prefix!r}*), found {book.sheetnames!r}")


class _CalamineBook:
    """Rust-backed XLSX reader (python-calamine) with openpyxl-equivalent normalized rows and sheet caching."""

    def __init__(self, source_bytes: bytes):
        from python_calamine import CalamineWorkbook

        self._wb = CalamineWorkbook.from_object(io.BytesIO(source_bytes))
        self.sheetnames: list[str] = list(self._wb.sheet_names)
        self._sheet_cache: dict[str, list[tuple]] = {}

    @staticmethod
    def _normalize_cell(value):
        if value == "":
            return None
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    def rows(self, sheet_name: str) -> list[tuple]:
        cached = self._sheet_cache.get(sheet_name)
        if cached is not None:
            return cached
        sheet = self._wb.get_sheet_by_name(sheet_name)
        if sheet.total_height > MAX_WORKSHEET_ROWS or sheet.total_width > MAX_WORKSHEET_COLUMNS:
            raise ValueError("Worksheet dimensions exceed safety limits")
        raw_rows = sheet.to_python(skip_empty_area=False)
        if len(raw_rows) > MAX_WORKSHEET_ROWS:
            raise ValueError("Worksheet dimensions exceed safety limits")
        if any(len(row) > MAX_WORKSHEET_COLUMNS for row in raw_rows):
            raise ValueError("Worksheet dimensions exceed safety limits")
        normalize = self._normalize_cell
        normalized = [tuple(normalize(cell) for cell in row[:MAX_WORKSHEET_COLUMNS]) for row in raw_rows]
        self._sheet_cache[sheet_name] = normalized
        return normalized

    def close(self) -> None:
        self._sheet_cache.clear()


def _open_workbook(source_bytes: bytes) -> _CalamineBook:
    return _CalamineBook(source_bytes)


def inspect_workbook_headers(
    source_bytes: bytes,
    *,
    version: str | None = None,
    mapping_overrides: dict | None = None,
) -> dict:
    """Inspect workbook sheets and headers to decide whether auto-mapping succeeds or UI mapping is needed."""
    overrides = mapping_overrides or {}
    sheet_overrides = overrides.get("sheets") or {}
    col_overrides = overrides.get("columns") or {}

    book = _open_workbook(source_bytes)
    try:
        available_sheets = list(book.sheetnames)
        detected_version = ""
        try:
            detected_version = _detect_version(book, version, sheet_overrides=sheet_overrides)
        except ValueError:
            pass

        sheet_specs = (
            (
                "scf",
                f"SCF {detected_version}" if detected_version else "",
                "SCF 20",
                "SCF controls worksheet",
            ),
            (
                "objectives",
                f"Assessment Objectives {detected_version}" if detected_version else "",
                "Assessment Objectives",
                "Assessment Objectives worksheet",
            ),
            ("risks", "Risk Catalog", "Risk Catalog", "Risk Catalog worksheet"),
            ("threats", "Threat Catalog", "Threat Catalog", "Threat Catalog worksheet"),
        )
        resolved_sheets: dict[str, str] = {}
        missing_sheets: list[dict[str, str]] = []
        for key, exact, prefix, label in sheet_specs:
            found = _resolve_sheet_optional(book, exact, prefix, override=sheet_overrides.get(key))
            if found:
                resolved_sheets[key] = found
            else:
                missing_sheets.append({"key": key, "label": label})

        available_columns: list[str] = []
        resolved_columns: dict[str, str] = {}
        missing_columns: list[dict[str, str]] = []
        if "scf" in resolved_sheets:
            header_row = next(_bounded_rows(book, resolved_sheets["scf"]), ())
            headers = [str(cell) for cell in header_row if cell is not None and str(cell).strip()]
            available_columns = headers
            by_key = {_header_key(h): h for h in headers}

            def _match(col_key: str, default_label: str, predicate=None) -> str | None:
                ov = str(col_overrides.get(col_key) or "").strip()
                if ov and _header_key(ov) in by_key:
                    return by_key[_header_key(ov)]
                if _header_key(default_label) in by_key:
                    return by_key[_header_key(default_label)]
                if predicate is not None:
                    for h in headers:
                        if predicate(_header_key(h)):
                            return h
                return None

            predicates = {
                "solutions.micro_small": lambda v: (
                    v.startswith("possible solutions & considerations") and "micro-small business" in v
                ),
                "solutions.small": lambda v: (
                    v.startswith("possible solutions & considerations")
                    and "small business" in v
                    and "micro-small business" not in v
                ),
                "solutions.medium": lambda v: (
                    v.startswith("possible solutions & considerations") and "medium business" in v
                ),
                "solutions.large": lambda v: (
                    v.startswith("possible solutions & considerations") and "large business" in v
                ),
                "solutions.enterprise": lambda v: (
                    v.startswith("possible solutions & considerations") and "enterprise" in v
                ),
                "scrm_tiers.1": lambda v: v.startswith("scrm focus") and "tier 1 strategic" in v,
                "scrm_tiers.2": lambda v: v.startswith("scrm focus") and "tier 2 operational" in v,
                "scrm_tiers.3": lambda v: v.startswith("scrm focus") and "tier 3 tactical" in v,
                "maturity.0": lambda v: v.startswith("scr-cmm level 0"),
                "maturity.1": lambda v: v.startswith("scr-cmm level 1"),
                "maturity.2": lambda v: v.startswith("scr-cmm level 2"),
                "maturity.3": lambda v: v.startswith("scr-cmm level 3"),
                "maturity.4": lambda v: v.startswith("scr-cmm level 4"),
                "maturity.5": lambda v: v.startswith("scr-cmm level 5"),
                "minimum_requirements": lambda v: v.startswith("minimum security requirements"),
                "errata": lambda v: v.startswith("errata "),
            }
            for col_key, default_label in REQUIRED_CONTROL_COLUMNS:
                matched = _match(col_key, default_label, predicate=predicates.get(col_key))
                if matched:
                    resolved_columns[col_key] = matched
                else:
                    missing_columns.append({"key": col_key, "label": default_label})

            if not detected_version and "errata" in resolved_columns:
                match = re.search(r"\b(20\d{2})[.\-](\d+)\b", _header_key(resolved_columns["errata"]))
                if match:
                    detected_version = f"{match.group(1)}.{int(match.group(2))}"

        return {
            "ready": bool(detected_version and not missing_sheets and not missing_columns),
            "detected_version": detected_version,
            "available_sheets": available_sheets,
            "resolved_sheets": resolved_sheets,
            "missing_sheets": missing_sheets,
            "available_columns": available_columns,
            "resolved_columns": resolved_columns,
            "missing_columns": missing_columns,
        }
    finally:
        book.close()


def _bounded_rows(book_or_worksheet, sheet_name: str | None = None):
    if isinstance(book_or_worksheet, _CalamineBook):
        assert sheet_name is not None
        return iter(book_or_worksheet.rows(sheet_name))
    worksheet = book_or_worksheet[sheet_name] if sheet_name is not None else book_or_worksheet
    if (worksheet.max_column or 0) > MAX_WORKSHEET_COLUMNS or (worksheet.max_row or 0) > MAX_WORKSHEET_ROWS:
        raise ValueError("Worksheet dimensions exceed safety limits")
    return (
        row[:MAX_WORKSHEET_COLUMNS]
        for row in worksheet.iter_rows(max_row=MAX_WORKSHEET_ROWS, values_only=True)
    )


def _extract_reference_catalog(
    book, version: str, *, sheet_overrides: dict | None = None
) -> tuple[dict, dict, int]:
    sheet_overrides = sheet_overrides or {}
    catalog = {"version": version, "risks": [], "threats": [], "controls": {}}
    for kind, sheet_key, default_sheet, prefix in (
        ("risks", "risks", "Risk Catalog", ("R-",)),
        ("threats", "threats", "Threat Catalog", ("NT-", "MT-")),
    ):
        sheet = _resolve_sheet(book, default_sheet, default_sheet, override=sheet_overrides.get(sheet_key))
        rows = list(_bounded_rows(book, sheet))
        expected_code_col = "Risk #" if kind == "risks" else "Threat #"
        expected_group_col = "Risk Grouping" if kind == "risks" else "Threat Grouping"
        header = next((r for r in rows if len(r) > 1 and r[1] == expected_code_col), None)
        if header is None or header[0] != expected_group_col:
            raise ValueError(f"Unexpected header in {sheet}")
        group = ""
        seen: set[str] = set()
        for row_number, row in enumerate(rows, 1):
            if len(row) <= 1:
                continue
            code = row[1]
            if not isinstance(code, str) or not code.startswith(prefix):
                continue
            group = row[0] or group  # Source workbook merges grouping cells vertically.
            title_i, desc_i, materiality_i = (3, 4, 6) if kind == "risks" else (2, 3, 4)
            if (
                len(row) < materiality_i + 4
                or code in seen
                or not group
                or not row[title_i]
                or not row[desc_i]
            ):
                raise ValueError(f"Duplicate or incomplete entry: {sheet}!B{row_number}")
            seen.add(code)
            catalog[kind].append(
                {
                    "code": code,
                    "grouping": group,
                    "title": row[title_i],
                    "description": row[desc_i],
                    "old_code": (row[2] or "") if kind == "risks" else "",
                    "nist_function": (row[5] or "") if kind == "risks" else "",
                    "materiality": dict(
                        zip(MATERIALITY, row[materiality_i : materiality_i + 4], strict=True)
                    ),
                    "source_order": len(catalog[kind]),
                    "source_row": row_number,
                }
            )
        if not seen:
            raise ValueError(f"No entries found in {sheet}")

    scf_sheet = _resolve_sheet(book, f"SCF {version}", "SCF 20", override=sheet_overrides.get("scf"))
    rows = _bounded_rows(book, scf_sheet)
    headers = next(rows, None)
    if not headers or len(headers) < 3:
        raise ValueError("Missing SCF control identity header")
    col_overrides = sheet_overrides.get("_columns") or {}
    if col_overrides.get("code"):
        target_key = _header_key(col_overrides["code"])
        code_idx = next((i for i, h in enumerate(headers) if _header_key(h) == target_key), None)
        if code_idx is None:
            raise ValueError(f"Mapped code column not found in {scf_sheet}: {col_overrides['code']!r}")
    else:
        code_idx = next((i for i, h in enumerate(headers) if _header_key(h) == "scf #"), None)
        if code_idx is None:
            raise ValueError("Missing SCF control identity header")
    if col_overrides.get("title"):
        target_key = _header_key(col_overrides["title"])
        title_idx = next((i for i, h in enumerate(headers) if _header_key(h) == target_key), None)
        if title_idx is None:
            raise ValueError(f"Mapped title column not found in {scf_sheet}: {col_overrides['title']!r}")
    else:
        title_idx = next((i for i, h in enumerate(headers) if _header_key(h) == "scf control"), None)
        if title_idx is None:
            raise ValueError("Missing SCF control identity header")

    columns = {
        i: h.splitlines()[-1]
        for i, h in enumerate(headers)
        if isinstance(h, str) and h.startswith(("Risk\nR-", "Threat\nNT-", "Threat\nMT-"))
    }
    codes = {r["code"] for kind in ("risks", "threats") for r in catalog[kind]}
    if set(columns.values()) != codes or len(columns) != len(codes):
        raise ValueError("Catalog and matrix codes differ")
    matrix = {code: {rating: [] for rating in RATINGS} for code in sorted(codes)}
    rating_count = 0
    for row in rows:
        if len(row) <= code_idx or not str(row[code_idx] or "").strip():
            continue
        control = str(row[code_idx]).strip()
        if control in catalog["controls"]:
            raise ValueError(f"Duplicate control: {control}")
        catalog["controls"][control] = row[title_idx] if title_idx < len(row) else ""
        for index, code in columns.items():
            rating = row[index] if index < len(row) else None
            if rating not in RATINGS:
                raise ValueError(f"Unknown source rating: {control}/{code}: {rating!r}")
            matrix[code][rating].append(control)
            rating_count += 1
    if not catalog["controls"]:
        raise ValueError("No SCF controls found in workbook")
    return catalog, matrix, rating_count


def _extract_objectives(book, version: str, *, sheet_overrides: dict | None = None) -> dict:
    sheet_overrides = sheet_overrides or {}
    ao_sheet = _resolve_sheet(
        book,
        f"Assessment Objectives {version}",
        "Assessment Objectives",
        override=sheet_overrides.get("objectives"),
    )
    rows = _bounded_rows(book, ao_sheet)
    header = next(rows, None)
    if header is None or len(header) < 2 or tuple(header[:2]) != ("SCF #", "SCF AO #"):
        raise ValueError("Missing SCF assessment objective identity headers")
    objectives = []
    seen: set[str] = set()
    for source_row, row in enumerate(rows, 2):
        head = tuple(row[:3])
        if not any(cell is not None and str(cell).strip() for cell in head):
            continue
        if len(row) < 3:
            raise ValueError(f"Duplicate or incomplete SCF assessment objective at row {source_row}")
        control, code, statement = row[:3]
        control_str = str(control or "").strip()
        code_str = str(code or "").strip()
        statement_str = str(statement or "")
        if (
            not control_str
            or not code_str
            or not statement_str.strip()
            or not code_str.startswith(f"{control_str}_A")
            or code_str in seen
        ):
            raise ValueError(f"Duplicate or incomplete SCF assessment objective at row {source_row}")
        seen.add(code_str)
        metadata_slice = list(row[3 : 3 + len(OBJECTIVE_METADATA)])
        if len(metadata_slice) < len(OBJECTIVE_METADATA):
            metadata_slice.extend([None] * (len(OBJECTIVE_METADATA) - len(metadata_slice)))
        objectives.append(
            {
                "control": control_str,
                "code": code_str,
                "statement": statement_str,
                "statement_hash": objective_statement_hash(statement_str),
                "source_row": source_row,
                "source_metadata": {
                    name: value
                    for name, value in zip(OBJECTIVE_METADATA, metadata_slice, strict=True)
                    if value is not None
                },
            }
        )
    if not objectives:
        raise ValueError("No SCF assessment objectives found in workbook")
    return {"version": version, "objectives": objectives}


def _extract_controls(
    book,
    version: str,
    objectives_by_control: dict[str, list[tuple[str, str]]],
    *,
    sheet_overrides: dict | None = None,
    column_overrides: dict | None = None,
) -> dict:
    from compliance.services.catalog import parse_scf_rows

    sheet_overrides = sheet_overrides or {}
    scf_sheet = _resolve_sheet(book, f"SCF {version}", "SCF 20", override=sheet_overrides.get("scf"))
    rows = list(_bounded_rows(book, scf_sheet))
    if not rows:
        raise ValueError("SCF controls worksheet is empty")
    headers, *values = rows
    if column_overrides and column_overrides.get("code"):
        target_key = _header_key(column_overrides["code"])
        code_idx = next((i for i, h in enumerate(headers) if _header_key(h) == target_key), None)
        if code_idx is None:
            raise ValueError(f"Mapped code column not found in {scf_sheet}: {column_overrides['code']!r}")
    else:
        code_idx = next((i for i, h in enumerate(headers) if _header_key(h) == "scf #"), None)
        if code_idx is None:
            raise ValueError("Missing SCF control identity header")
    values = [row for row in values if len(row) > code_idx and str(row[code_idx] or "").strip()]
    str_headers = ["" if cell is None else str(cell) for cell in headers]
    str_rows = (["" if cell is None else str(cell) for cell in row] for row in values)
    parsed = asdict(parse_scf_rows(str_headers, str_rows, column_overrides=column_overrides))
    if parsed["version"] != version:
        raise ValueError(f"Errata header version {parsed['version']!r} does not match {version!r}")
    parsed["source_columns"] = list(headers)
    for control, row in zip(parsed["controls"], values, strict=True):
        ao_pairs = objectives_by_control.get(control["code"], ())
        control["source_values"] = list(row)
        control["requirement_hash"] = control_requirement_hash(
            code=control["code"],
            title=control["title"],
            description=control["description"],
            question=control["question"],
            maturity_criteria=control["maturity_criteria"],
            deprecated=control["deprecated"],
            objectives=ao_pairs,
        )
        control["body_hash"] = control_body_hash(
            title=control["title"],
            description=control["description"],
            question=control["question"],
            maturity_criteria=control["maturity_criteria"],
            deprecated=control["deprecated"],
            objective_statements=(stmt for _, stmt in ao_pairs),
        )
    return parsed


def extract_edition_bytes(
    source_bytes: bytes,
    *,
    version: str | None = None,
    mapping_overrides: dict | None = None,
) -> dict:
    """Extract an in-memory verified bundle dict directly from workbook bytes."""
    overrides = mapping_overrides or {}
    sheet_overrides = dict(overrides.get("sheets") or {})
    column_overrides = dict(overrides.get("columns") or {})
    if column_overrides:
        sheet_overrides["_columns"] = column_overrides

    source_hash = hashlib.sha256(source_bytes).hexdigest()
    book = _open_workbook(source_bytes)
    try:
        resolved_version = _detect_version(book, version, sheet_overrides=sheet_overrides)
        catalog, matrix, rating_count = _extract_reference_catalog(
            book, resolved_version, sheet_overrides=sheet_overrides
        )
        objectives = _extract_objectives(book, resolved_version, sheet_overrides=sheet_overrides)
        ao_controls = {item["control"] for item in objectives["objectives"]}
        catalog_controls = set(catalog["controls"])
        if not ao_controls <= catalog_controls:
            orphan = sorted(ao_controls - catalog_controls)[:10]
            raise ValueError(f"Assessment objectives reference unknown controls: {', '.join(orphan)}")
        objectives_by_control: dict[str, list[tuple[str, str]]] = {}
        for item in objectives["objectives"]:
            objectives_by_control.setdefault(item["control"], []).append((item["code"], item["statement"]))
        controls = _extract_controls(
            book,
            resolved_version,
            objectives_by_control,
            sheet_overrides=sheet_overrides,
            column_overrides=column_overrides,
        )
        if {item["code"] for item in controls["controls"]} != catalog_controls:
            raise ValueError("Parsed control codes do not match reference catalog controls")
    finally:
        book.close()

    year, minor = parse_scf_version(resolved_version)
    catalog_bytes = encode(catalog)
    matrix_bytes = encode(matrix)
    controls_bytes = gzip.compress(encode(controls), mtime=0)
    objectives_bytes = gzip.compress(encode(objectives), mtime=0)
    manifest = {
        "schema_version": 2,
        "version": resolved_version,
        "version_year": year,
        "version_minor": minor,
        "files": {
            "source.xlsx": source_hash,
            "catalog.json": hashlib.sha256(catalog_bytes).hexdigest(),
            "matrix.json": hashlib.sha256(matrix_bytes).hexdigest(),
            "controls.json.gz": hashlib.sha256(controls_bytes).hexdigest(),
            "objectives.json.gz": hashlib.sha256(objectives_bytes).hexdigest(),
        },
        "counts": {
            "risks": len(catalog["risks"]),
            "threats": len(catalog["threats"]),
            "controls": len(controls["controls"]),
            "ratings": rating_count,
            "assessment_objectives": len(objectives["objectives"]),
        },
        "copyright": COPYRIGHT,
        "source_repository": SOURCE_REPOSITORY,
        "source_url": SOURCE_URL,
        "license_url": LICENSE_URL,
        "notice": NOTICE,
    }
    return {
        "version": resolved_version,
        "manifest": manifest,
        "source_hash": source_hash,
        "raw": {
            "catalog.json": catalog_bytes,
            "matrix.json": matrix_bytes,
            "controls.json.gz": controls_bytes,
            "objectives.json.gz": objectives_bytes,
        },
        "catalog": catalog,
        "matrix": matrix,
        "controls": controls,
        "objectives": objectives,
    }


def extract_edition(
    source_path: Path,
    *,
    version: str | None = None,
    output_dir: Path | None = None,
    copy_source: bool = False,
    mapping_overrides: dict | None = None,
) -> tuple[dict, dict, dict, dict, dict]:
    """Extract all JSON/gzip assets and manifest from an official SCF workbook path."""
    source_bytes = Path(source_path).read_bytes()
    extracted = extract_edition_bytes(source_bytes, version=version, mapping_overrides=mapping_overrides)
    if output_dir is not None:
        if (output_dir / "manifest.json").exists():
            raise FileExistsError(f"SCF edition already exists in {output_dir}")
        output_dir.mkdir(parents=True, exist_ok=True)
        if copy_source:
            target_source = output_dir / "source.xlsx"
            if Path(source_path).resolve() != target_source.resolve():
                shutil.copyfile(source_path, target_source)
        for filename, content in extracted["raw"].items():
            (output_dir / filename).write_bytes(content)
        (output_dir / "manifest.json").write_bytes(encode(extracted["manifest"]))
    return (
        extracted["manifest"],
        extracted["catalog"],
        extracted["matrix"],
        extracted["controls"],
        extracted["objectives"],
    )


def summarize_bundle_diff(previous_dir: Path, new_controls: dict) -> dict[str, list[str]]:
    """Compare a newly extracted edition against an existing bundled edition directory."""
    prev_controls = json.loads(gzip.decompress((previous_dir / "controls.json.gz").read_bytes()))
    prev_objectives_raw = json.loads(gzip.decompress((previous_dir / "objectives.json.gz").read_bytes()))
    prev_ao: dict[str, list[tuple[str, str]]] = {}
    for item in prev_objectives_raw["objectives"]:
        prev_ao.setdefault(item["control"], []).append((item["code"], item["statement"]))

    old_by_code = {}
    for item in prev_controls["controls"]:
        req_hash = item.get("requirement_hash") or control_requirement_hash(
            code=item["code"],
            title=item["title"],
            description=item["description"],
            question=item["question"],
            maturity_criteria=item["maturity_criteria"],
            deprecated=item["deprecated"],
            objectives=prev_ao.get(item["code"], ()),
        )
        old_by_code[item["code"]] = (item["content_hash"], req_hash, bool(item["deprecated"]))

    new_by_code = {
        item["code"]: (item["content_hash"], item["requirement_hash"], bool(item["deprecated"]))
        for item in new_controls["controls"]
    }
    shared = set(old_by_code) & set(new_by_code)
    return {
        "added": sorted(set(new_by_code) - set(old_by_code)),
        "removed": sorted(set(old_by_code) - set(new_by_code)),
        "newly_deprecated": sorted(
            code for code in shared if not old_by_code[code][2] and new_by_code[code][2]
        ),
        "requirement_changed": sorted(
            code for code in shared if old_by_code[code][1] != new_by_code[code][1]
        ),
        "metadata_only_changed": sorted(
            code
            for code in shared
            if old_by_code[code][1] == new_by_code[code][1] and old_by_code[code][0] != new_by_code[code][0]
        ),
        "unchanged": sorted(
            code
            for code in shared
            if old_by_code[code][0] == new_by_code[code][0] and old_by_code[code][1] == new_by_code[code][1]
        ),
    }


def main():
    import django

    django.setup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to official SCF Excel workbook (.xlsx)")
    parser.add_argument("--version", help="SCF version (e.g. 2026.4). Auto-detected from sheet if omitted.")
    parser.add_argument("--output", type=Path, help="Output directory (defaults to reference_data/<version>)")
    parser.add_argument("--previous", help="Previous edition version (e.g. 2026.3) to summarize deltas")
    parser.add_argument(
        "--copy-source",
        action="store_true",
        help="Copy source.xlsx into the output directory (excluded from runtime images by .dockerignore)",
    )
    args = parser.parse_args()
    base_dir = Path(__file__).resolve().parent
    output_parent = args.output.parent if args.output else base_dir
    output_parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".scf-", dir=output_parent) as temporary:
        staged = Path(temporary) / "edition"
        manifest, _, _, controls, _ = extract_edition(
            args.source, version=args.version, output_dir=staged, copy_source=args.copy_source
        )
        output_dir = args.output or (base_dir / manifest["version"])
        if output_dir.exists() or output_dir.is_symlink():
            parser.error(f"Output directory already exists: {output_dir}")
        diff = summarize_bundle_diff(base_dir / args.previous, controls) if args.previous else None
        staged.rename(output_dir)
    print(f"Extracted SCF {manifest['version']} into {output_dir}: {json.dumps(manifest['counts'])}")
    if diff is not None:
        print(
            f"Diff vs {args.previous}: " + ", ".join(f"{key}={len(values)}" for key, values in diff.items())
        )


if __name__ == "__main__":
    main()
