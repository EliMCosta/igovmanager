"""Build the complete, frozen control edition for an application release.

Run with DJANGO_SETTINGS_MODULE set. This tool is never called by migrations,
requests, workers, or deployment initialization.
"""

import csv
import gzip
import hashlib
import io
import json
from dataclasses import asdict
from pathlib import Path

from compliance.reference_data.extract_scf_catalog import SOURCE_HASH, VERSION, encode


def extract_controls(path):
    from openpyxl import load_workbook

    from compliance.services.catalog import parse_scf_csv

    if hashlib.sha256(Path(path).read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("The workbook does not match the frozen SCF 2026.3 source.")
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        rows = list(book[f"SCF {VERSION}"].iter_rows(values_only=True))
    finally:
        book.close()
    headers, *values = rows
    values = [row for row in values if row[2]]
    csv_content = io.StringIO(newline="")
    writer = csv.writer(csv_content)
    writer.writerow(headers)
    writer.writerows(values)
    parsed = asdict(parse_scf_csv(csv_content.getvalue().encode("utf-8")))
    if parsed["version"] != VERSION or len(parsed["controls"]) != 1591:
        raise ValueError("Unexpected SCF control edition or count")
    parsed["source_columns"] = list(headers)
    for control, row in zip(parsed["controls"], values, strict=True):
        # Retain every original column, including metadata without a normalized model field.
        control["source_values"] = list(row)
    return parsed


def encode_controls(data):
    return gzip.compress(encode(data), mtime=0)


def main():
    import argparse

    import django

    django.setup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    target = args.output or args.source.with_name("controls.json.gz")
    content = encode_controls(extract_controls(args.source))
    target.write_bytes(content)
    manifest_path = target.with_name("manifest.json")
    manifest = json.loads(manifest_path.read_bytes())
    manifest["files"][target.name] = hashlib.sha256(content).hexdigest()
    manifest_path.write_bytes(encode(manifest))
    print(f"{target}: sha256={hashlib.sha256(content).hexdigest()}, bytes={len(content)}")


if __name__ == "__main__":
    main()
