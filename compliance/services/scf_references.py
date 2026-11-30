"""Read-only, version-exact resolution of bundled SCF catalogs and matrices."""

import gzip
import hashlib
import json
import re
import threading
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from compliance.models import (
    SCFCatalogTranslationKind,
    SCFControl,
    SCFReferenceEdition,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.permissions import can_access_compliance
from compliance.services.scf_translations import (
    attach_translations,
    matching_translated_hashes,
    resolve_field,
    resolve_lang,
)
from core.module_access import availability_for_request

ROOT = Path(__file__).resolve().parent.parent / "reference_data"
RATINGS = ("Likely", "Possible", "Unlikely")
KINDS = {"risks": SCFRiskCatalogEntry, "threats": SCFThreatCatalogEntry}
MATERIALITY_LABELS = {
    "pre_tax_income_5_percent": _("≥ 5% of pre-tax income"),
    "total_assets_0_5_percent": _("≥ 0.5% of total assets"),
    "total_equity_1_percent": _("≥ 1% of total equity"),
    "total_revenue_0_5_percent": _("≥ 0.5% of total revenue"),
}


def _build_inverse(matrix):
    inverse = {}
    for code, buckets in matrix.items():
        for rating in RATINGS:
            for control in buckets[rating]:
                inverse.setdefault(control, {})[code] = rating
    return inverse


@lru_cache(maxsize=16)
def bundle(version):
    # A DB edition can never select an arbitrary filesystem path.
    if not re.fullmatch(r"20\d{2}\.\d+", version):
        raise ImproperlyConfigured("Invalid SCF reference edition")
    root = ROOT / version
    try:
        manifest = json.loads((root / "manifest.json").read_bytes())
        content = {}
        for name in ("catalog.json", "matrix.json"):
            raw = (root / name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != manifest["files"][name]:
                raise ValueError(f"SCF data hash mismatch: {name}")
            content[name] = json.loads(raw)
        return (
            manifest,
            content["catalog.json"],
            content["matrix.json"],
            _build_inverse(content["matrix.json"]),
        )
    except (OSError, ValueError, KeyError) as exc:
        raise ImproperlyConfigured(f"SCF {version} reference assets are missing or invalid") from exc


_STORED_BUNDLE_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_STORED_BUNDLE_LOCK = threading.Lock()
_STORED_BUNDLE_MAXSIZE = 16


def _clear_stored_bundle_cache() -> None:
    with _STORED_BUNDLE_LOCK:
        _STORED_BUNDLE_CACHE.clear()


def _stored_bundle_cached(edition):
    cat_bytes = memoryview(edition.catalog_payload)
    mat_bytes = memoryview(edition.matrix_payload)
    cache_key = (
        str(edition.pk),
        edition.version,
        edition.source_hash,
        edition.catalog_hash,
        edition.matrix_hash,
        edition.updated_at.isoformat() if edition.updated_at else "",
        hashlib.sha256(cat_bytes).digest(),
        hashlib.sha256(mat_bytes).digest(),
    )
    with _STORED_BUNDLE_LOCK:
        cached = _STORED_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            _STORED_BUNDLE_CACHE.move_to_end(cache_key)
            return cached
    try:
        catalog_raw = gzip.decompress(cat_bytes)
        matrix_raw = gzip.decompress(mat_bytes)
        if hashlib.sha256(catalog_raw).hexdigest() != edition.catalog_hash:
            raise ValueError("SCF stored catalog hash mismatch")
        if hashlib.sha256(matrix_raw).hexdigest() != edition.matrix_hash:
            raise ValueError("SCF stored matrix hash mismatch")
        catalog = json.loads(catalog_raw)
        matrix = json.loads(matrix_raw)
    except (OSError, ValueError, KeyError) as exc:
        raise ImproperlyConfigured(f"SCF {edition.version} stored reference assets are invalid") from exc
    manifest = {
        "version": edition.version,
        "files": {
            "source.xlsx": edition.source_hash,
            "catalog.json": edition.catalog_hash,
            "matrix.json": edition.matrix_hash,
        },
    }
    result = (manifest, catalog, matrix, _build_inverse(matrix))
    with _STORED_BUNDLE_LOCK:
        _STORED_BUNDLE_CACHE[cache_key] = result
        _STORED_BUNDLE_CACHE.move_to_end(cache_key)
        while len(_STORED_BUNDLE_CACHE) > _STORED_BUNDLE_MAXSIZE:
            _STORED_BUNDLE_CACHE.popitem(last=False)
    return result


def _stored_bundle(version, source_hash, catalog_hash, matrix_hash, catalog_payload, matrix_payload):
    """Backwards-compatible entry point (with .cache_clear()) for tests and callers."""
    from types import SimpleNamespace

    return _stored_bundle_cached(
        SimpleNamespace(
            pk="",
            version=version,
            source_hash=source_hash,
            catalog_hash=catalog_hash,
            matrix_hash=matrix_hash,
            updated_at=None,
            catalog_payload=catalog_payload,
            matrix_payload=matrix_payload,
        )
    )


_stored_bundle.cache_clear = _clear_stored_bundle_cache
_stored_bundle_cached.cache_clear = _clear_stored_bundle_cache


def edition_bundle(edition):
    if edition.catalog_payload and edition.matrix_payload:
        return _stored_bundle_cached(edition)
    result = bundle(edition.version)
    files = result[0]["files"]
    if (edition.source_hash, edition.catalog_hash, edition.matrix_hash) != (
        files["source.xlsx"],
        files["catalog.json"],
        files["matrix.json"],
    ):
        raise ImproperlyConfigured(f"SCF {edition.version} edition does not match bundled assets")
    return result


def default_edition():
    return SCFReferenceEdition.objects.order_by("-version_year", "-version_minor", "-created_at").first()


def entries(kind, params, *, default_to_latest=False):
    query = KINDS[kind].objects.select_related("edition")
    version = (params.get("edition") or "").strip()
    if version == "all":
        pass
    elif version == "latest" or (not version and default_to_latest):
        latest = default_edition()
        if latest is not None:
            query = query.filter(edition=latest)
    elif version:
        query = query.filter(edition__version=version)
    if grouping := (params.get("grouping") or "").strip():
        query = query.filter(grouping=grouping)
    if text := (params.get("q") or "").strip():
        entity_kind = SCFCatalogTranslationKind.RISK if kind == "risks" else SCFCatalogTranslationKind.THREAT
        matched_hashes = matching_translated_hashes(entity_kind, text)
        q_filter = Q(code__icontains=text) | Q(title__icontains=text) | Q(description__icontains=text)
        if matched_hashes:
            q_filter |= Q(translation_hash__in=matched_hashes)
        query = query.filter(q_filter)
    return query


def entry_controls(entry, likelihood=""):
    _, catalog, matrix, _ = edition_bundle(entry.edition)
    return [
        {
            "code": code,
            "title": catalog["controls"][code],
            "likelihood": rating,
            "control_id": None,
            "url": "",
        }
        for rating in RATINGS
        if not likelihood or rating == likelihood
        for code in matrix[entry.code][rating]
    ]


def link_controls(rows, edition, request):
    """Decorate only the displayed page; never expose a local URL through a disabled module."""
    if not can_access_compliance(request.user) or not availability_for_request(request).route_enabled(
        "compliance:control-detail"
    ):
        return rows
    controls = list(
        SCFControl.objects.filter(
            release__version=edition.version, code__in=[r["code"] for r in rows]
        ).order_by("release__is_builtin", "release__created_at", "pk")
    )
    attach_translations(controls, SCFCatalogTranslationKind.CONTROL)
    by_code = {c.code: c for c in controls}
    return [
        {
            **row,
            "title": resolve_field(by_code[row["code"]], "title") if row["code"] in by_code else row["title"],
            "lang": resolve_lang(by_code[row["code"]]) if row["code"] in by_code else "en",
            "control_id": by_code[row["code"]].pk if row["code"] in by_code else None,
            "url": reverse("compliance:control-detail", args=[by_code[row["code"]].pk])
            if row["code"] in by_code
            else "",
        }
        for row in rows
    ]


def control_references(control, likelihood=""):
    edition = SCFReferenceEdition.objects.filter(version=control.release.version).first()
    if edition is None:
        return []
    ratings = edition_bundle(edition)[3].get(control.code, {})
    result = []
    for kind, model in KINDS.items():
        for entry in model.objects.filter(edition=edition, code__in=ratings).select_related("edition"):
            rating = ratings[entry.code]
            if likelihood and rating != likelihood:
                continue
            result.append(
                {
                    "entry": entry,
                    "kind": kind,
                    "likelihood": rating,
                    "url": reverse("management:scf-reference-detail", args=[kind, entry.pk]),
                }
            )
    return sorted(
        result, key=lambda row: (RATINGS.index(row["likelihood"]), row["kind"], row["entry"].source_order)
    )
