from __future__ import annotations

import csv
import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from django.utils.functional import Promise

FORMULA_PREFIXES = ("=", "+", "-", "@")
UNSAFE_FIRST = ("\t", "\r")
# A negative amount, with optional grouping and decimals ("-1,234.56", "-1.234,56"), is no formula.
PLAIN_NUMBER = re.compile(r"-?\d+(?:[.,]\d+)*", re.ASCII)
# Spreadsheet applications keep numbers as doubles and show at most 15 significant digits.
XLSX_EXACT_DIGITS = 15


def neutralize_spreadsheet_cell(value: Any) -> Any:
    """Keep untrusted text literal when CSV/XLSX files are opened in office suites."""
    if isinstance(value, Promise):
        value = str(value)
    if not isinstance(value, str):
        return value
    index = 0
    while index < len(value):
        character = value[index]
        category = unicodedata.category(character)
        if not (character.isspace() or category.startswith("C") or category.startswith("Z")):
            break
        index += 1
    if PLAIN_NUMBER.fullmatch(value):
        return value
    if value.startswith(UNSAFE_FIRST) or (index < len(value) and value[index] in FORMULA_PREFIXES):
        return f"'{value}"
    return value


def neutralize_spreadsheet_row(row: Iterable[Any]) -> list[Any]:
    return [neutralize_spreadsheet_cell(value) for value in row]


def xlsx_cell(value: Any) -> Any:
    """Neutralize an XLSX value; decimals a spreadsheet number can't hold exactly stay text."""
    if isinstance(value, Decimal) and value.is_finite():
        if len(value.normalize().as_tuple().digits) > XLSX_EXACT_DIGITS:
            return str(value)
        return float(value)
    return neutralize_spreadsheet_cell(value)


class CsvEcho:
    """A file-like object that just returns what it is given, for streaming CSV responses."""

    def write(self, value):
        return value


class SafeCsvWriter:
    def __init__(self, target, **kwargs: Any) -> None:
        self._writer = csv.writer(target, **kwargs)

    def writerow(self, row: Iterable[Any]) -> Any:
        return self._writer.writerow(neutralize_spreadsheet_row(row))

    def writerows(self, rows: Iterable[Iterable[Any]]) -> None:
        for row in rows:
            self.writerow(row)


def safe_csv_writer(target, **kwargs: Any) -> SafeCsvWriter:
    return SafeCsvWriter(target, **kwargs)
