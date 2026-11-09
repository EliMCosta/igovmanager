"""Reproduce the bundled SCF reference data from its unmodified source workbook.

This is a release tool, never a request-time or migration-time Excel reader.
"""

import argparse
import gzip
import hashlib
import json
import shutil
from pathlib import Path

VERSION = "2026.3"
SOURCE_HASH = "5a89bf2d3c106a9a87d4b6e3d62dd3e147d0e960d4c07473045a10aa8a7df697"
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


def extract(path):
    from openpyxl import load_workbook

    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("The workbook does not match the frozen SCF 2026.3 source.")
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        catalog = {"version": VERSION, "risks": [], "threats": [], "controls": {}}
        for kind, sheet, prefix, expected in (
            ("risks", "Risk Catalog", ("R-",), 65),
            ("threats", "Threat Catalog", ("NT-", "MT-"), 45),
        ):
            rows = list(book[sheet].iter_rows(values_only=True))
            header = next(r for r in rows if r[1] == ("Risk #" if kind == "risks" else "Threat #"))
            if header[0] != ("Risk Grouping" if kind == "risks" else "Threat Grouping"):
                raise ValueError(f"Unexpected header in {sheet}")
            group = ""
            seen = set()
            for row_number, row in enumerate(rows, 1):
                code = row[1]
                if not isinstance(code, str) or not code.startswith(prefix):
                    continue
                group = row[0] or group  # The source merges grouping cells vertically.
                title_i, desc_i, materiality_i = (3, 4, 6) if kind == "risks" else (2, 3, 4)
                if code in seen or not group or not row[title_i] or not row[desc_i]:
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
            if len(seen) != expected:
                raise ValueError(f"Unexpected number of entries in {sheet}: {len(seen)}")
        rows = book[f"SCF {VERSION}"].iter_rows(values_only=True)
        headers = next(rows)
        if headers[2] != "SCF #":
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
        for row in rows:
            if not row[2]:
                continue
            control = row[2]
            if control in catalog["controls"]:
                raise ValueError(f"Duplicate control: {control}")
            catalog["controls"][control] = row[1]
            for index, code in columns.items():
                rating = row[index]
                if rating not in RATINGS:
                    raise ValueError(f"Unknown source rating: {control}/{code}: {rating!r}")
                matrix[code][rating].append(control)
        if len(catalog["controls"]) != 1591:
            raise ValueError("Unexpected SCF control count")
        return catalog, matrix
    finally:
        book.close()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def extract_objectives(path):
    from openpyxl import load_workbook

    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("The workbook does not match the frozen SCF 2026.3 source.")
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        rows = book[f"Assessment Objectives {VERSION}"].iter_rows(values_only=True)
        if next(rows)[:2] != ("SCF #", "SCF AO #"):
            raise ValueError("Missing SCF assessment objective identity headers")
        objectives = []
        seen = set()
        for source_row, row in enumerate(rows, 2):
            control, code, statement = row[:3]
            if (
                not control
                or not code
                or not statement
                or not code.startswith(f"{control}_A")
                or code in seen
            ):
                raise ValueError(f"Duplicate or incomplete SCF assessment objective at row {source_row}")
            seen.add(code)
            objectives.append(
                {
                    "control": control,
                    "code": code,
                    "statement": statement,
                    "source_row": source_row,
                    "source_metadata": {
                        name: value
                        for name, value in zip(OBJECTIVE_METADATA, row[3:15], strict=True)
                        if value is not None
                    },
                }
            )
        if len(objectives) != 6446:
            raise ValueError("Unexpected number of SCF assessment objectives")
        return {"version": VERSION, "objectives": objectives}
    finally:
        book.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / VERSION)
    args = parser.parse_args()
    catalog, matrix = extract(args.source)
    objectives = extract_objectives(args.source)
    if {item["control"] for item in objectives["objectives"]} != set(catalog["controls"]):
        raise ValueError("SCF assessment objectives do not cover the frozen control catalog")
    args.output.mkdir(parents=True, exist_ok=True)
    source = args.output / "source.xlsx"
    if args.source.resolve() != source.resolve():
        shutil.copyfile(args.source, source)
    files = {"source.xlsx": SOURCE_HASH}
    controls = args.output / "controls.json.gz"
    if controls.exists():
        files[controls.name] = hashlib.sha256(controls.read_bytes()).hexdigest()
    for name, data in (("catalog.json", catalog), ("matrix.json", matrix)):
        content = encode(data)
        (args.output / name).write_bytes(content)
        files[name] = hashlib.sha256(content).hexdigest()
    content = gzip.compress(encode(objectives), mtime=0)
    (args.output / "objectives.json.gz").write_bytes(content)
    files["objectives.json.gz"] = hashlib.sha256(content).hexdigest()
    (args.output / "manifest.json").write_bytes(
        encode(
            {
                "version": VERSION,
                "files": files,
                "counts": {
                    "risks": 65,
                    "threats": 45,
                    "controls": 1591,
                    "ratings": 175010,
                    "assessment_objectives": len(objectives["objectives"]),
                },
                "copyright": "Secure Controls Framework Council, LLC",
                "source_url": "https://securecontrolsframework.com/",
                "license_url": "https://creativecommons.org/licenses/by-nd/4.0/",
                "notice": "Original SCF content, unchanged; extracted into JSON for presentation. Local institutional records are maintained separately.",
            }
        )
    )


if __name__ == "__main__":
    main()
