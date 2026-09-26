"""Budget expense nature codes (C.G.MM.EE[.SS]) and the economic class they belong to."""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

CODE = re.compile(r"\d(\.\d(\.\d{2}(\.\d{2}(\.\d{2})?)?)?)?", re.ASCII)
UNDOTTED = re.compile(r"\d|\d{2}|\d{4}|\d{6}|\d{8}", re.ASCII)
SEGMENTS = (1, 1, 2, 2, 2)


def _dotted(value: str) -> str | None:
    value = (value or "").strip()
    if not value or CODE.fullmatch(value):
        return value
    if UNDOTTED.fullmatch(value):
        parts, start = [], 0
        for size in SEGMENTS:
            if start < len(value):
                parts.append(value[start : start + size])
                start += size
        return ".".join(parts)
    return None


def normalize_expense_nature(value: str, field: str = "expense_nature") -> str:
    """Return the dotted code; accept partial codes ("4", "3.3") and undotted digits ("33904006")."""
    dotted = _dotted(value)
    if dotted is not None:
        return dotted
    raise ValidationError({field: gettext("Enter an expense nature code such as 3.3.90.40 or 4.4.90.52.")})


def class_for(code: str, classes) -> object | None:
    """Longest matching prefix wins, so "4.5" (financial investment) beats "4" (CAPEX).

    Undotted legacy codes are matched as dotted without rewriting them (they are part of hashed snapshots).
    """
    code = _dotted(code)
    if not code:
        return None
    matches = [c for c in classes if code == c.match_prefix or code.startswith(f"{c.match_prefix}.")]
    return max(matches, key=lambda c: len(c.match_prefix), default=None)


def expenditure_classes():
    from governance.models import ReferenceValue, ReferenceValueKind

    return list(
        ReferenceValue.objects.filter(kind=ReferenceValueKind.EXPENDITURE_CLASS, active=True).exclude(
            match_prefix=""
        )
    )


def expenditure_class_for(code: str):
    return class_for(code, expenditure_classes())
