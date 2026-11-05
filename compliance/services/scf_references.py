"""Read-only, version-exact resolution of bundled SCF catalogs and matrices."""

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from compliance.models import SCFControl, SCFReferenceEdition, SCFRiskCatalogEntry, SCFThreatCatalogEntry
from compliance.permissions import can_access_compliance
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
        inverse = {}
        for code, buckets in content["matrix.json"].items():
            for rating in RATINGS:
                for control in buckets[rating]:
                    inverse.setdefault(control, {})[code] = rating
        return manifest, content["catalog.json"], content["matrix.json"], inverse
    except (OSError, ValueError, KeyError) as exc:
        raise ImproperlyConfigured(f"SCF {version} reference assets are missing or invalid") from exc


def edition_bundle(edition):
    result = bundle(edition.version)
    files = result[0]["files"]
    if (edition.source_hash, edition.catalog_hash, edition.matrix_hash) != (
        files["source.xlsx"],
        files["catalog.json"],
        files["matrix.json"],
    ):
        raise ImproperlyConfigured(f"SCF {edition.version} edition does not match bundled assets")
    return result


def entries(kind, params):
    query = KINDS[kind].objects.select_related("edition")
    if version := params.get("edition", "").strip():
        query = query.filter(edition__version=version)
    if grouping := params.get("grouping", "").strip():
        query = query.filter(grouping=grouping)
    if text := params.get("q", "").strip():
        query = query.filter(
            Q(code__icontains=text) | Q(title__icontains=text) | Q(description__icontains=text)
        )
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
    controls = SCFControl.objects.filter(
        release__version=edition.version, code__in=[r["code"] for r in rows]
    ).order_by("release__is_builtin", "release__created_at", "pk")
    ids = {c.code: c.pk for c in controls}
    return [
        {
            **row,
            "control_id": ids.get(row["code"]),
            "url": reverse("compliance:control-detail", args=[ids[row["code"]]])
            if row["code"] in ids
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
