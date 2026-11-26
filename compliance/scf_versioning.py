"""Version parsing and canonical requirement/content hashing for SCF catalogs."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable

_VERSION_RE = re.compile(r"^\s*(20\d{2})\.(\d+)\s*$")


def parse_scf_version(version: str) -> tuple[int, int]:
    """Return numeric ``(year, minor)`` for an SCF version like ``2026.3``."""
    match = _VERSION_RE.match(str(version or ""))
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def normalize_scf_text(text: str) -> str:
    """Collapse formatting-only whitespace differences for content-equivalence matching."""
    return " ".join(str(text or "").split())


def objective_statement_hash(statement: str) -> str:
    """Hash an Assessment Objective statement independently of its AO code."""
    return hashlib.sha256(normalize_scf_text(statement).encode()).hexdigest()


def domain_translation_hash(name: str) -> str:
    """Hash translatable SCF domain text independently of release/order."""
    return hashlib.sha256(normalize_scf_text(name).encode()).hexdigest()


def control_translation_hash(
    *,
    title: str,
    description: str,
    question: str,
    maturity_criteria: dict[str, str] | None = None,
    solutions: dict[str, str] | None = None,
) -> str:
    """Hash only a control's own translatable text fields (independent of AOs, code, or mappings)."""
    payload = {
        "title": normalize_scf_text(title),
        "description": normalize_scf_text(description),
        "question": normalize_scf_text(question),
        "maturity_criteria": {str(k): normalize_scf_text(v) for k, v in (maturity_criteria or {}).items()},
        "solutions": {str(k): normalize_scf_text(v) for k, v in (solutions or {}).items()},
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def reference_entry_translation_hash(*, grouping: str, title: str, description: str) -> str:
    """Hash translatable fields of an SCF risk or threat catalog entry."""
    payload = {
        "grouping": normalize_scf_text(grouping),
        "title": normalize_scf_text(title),
        "description": normalize_scf_text(description),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def control_requirement_hash(
    *,
    code: str,
    title: str,
    description: str,
    question: str,
    maturity_criteria: dict[str, str],
    deprecated: bool,
    objectives: Iterable[tuple[str, str]] = (),
) -> str:
    """Hash only the substantive compliance requirement and assessment objectives.

    External framework mappings, errata notes, SCRM tiers, and size-based solutions
    are intentionally excluded so mapping-only SCF releases do not invalidate
    approved test procedures for unchanged controls.
    """
    ordered_objectives = sorted((str(ao_code), str(statement)) for ao_code, statement in objectives)
    payload = {
        "code": str(code),
        "title": str(title),
        "description": str(description),
        "question": str(question),
        "maturity_criteria": {str(k): str(v) for k, v in (maturity_criteria or {}).items()},
        "deprecated": bool(deprecated),
        "assessment_objectives": ordered_objectives,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def control_body_hash(
    *,
    title: str,
    description: str,
    question: str,
    maturity_criteria: dict[str, str],
    deprecated: bool,
    objective_statements: Iterable[str] = (),
) -> str:
    """Hash substantive control content independently of control code and AO numbering.

    Allows automatic content-equality detection when SCF renames a control code or
    renumbers its assessment objectives without changing the underlying requirement.
    """
    payload = {
        "title": normalize_scf_text(title),
        "description": normalize_scf_text(description),
        "question": normalize_scf_text(question),
        "maturity_criteria": {str(k): normalize_scf_text(v) for k, v in (maturity_criteria or {}).items()},
        "deprecated": bool(deprecated),
        "objective_statements": sorted(normalize_scf_text(stmt) for stmt in objective_statements),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
