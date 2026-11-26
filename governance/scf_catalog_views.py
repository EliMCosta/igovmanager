"""Built-in SCF risk/threat references in the risk workspace."""

from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_safe

from compliance.models import SCFCatalogTranslationKind, SCFReferenceEdition
from compliance.permissions import can_manage_catalog_translations
from compliance.services.scf_references import (
    KINDS,
    MATERIALITY_LABELS,
    RATINGS,
    default_edition,
    entries,
    entry_controls,
    link_controls,
)
from compliance.services.scf_translations import active_translation_language, attach_translations
from core.list_filters import PAGE_SIZE
from core.navigation import navigation_read_required


@navigation_read_required("risks")
@require_safe
def catalog_list(request, kind="risks"):
    if kind not in KINDS:
        raise Http404
    editions = list(SCFReferenceEdition.objects.all())
    active_edition = editions[0] if editions else default_edition()
    raw_edition = request.GET.get("edition", "").strip()
    if raw_edition == "all":
        selected_edition = "all"
    elif raw_edition == "latest" or not raw_edition:
        selected_edition = active_edition.version if active_edition else ""
    else:
        selected_edition = raw_edition
    page = Paginator(entries(kind, request.GET, default_to_latest=True), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    entity_kind = SCFCatalogTranslationKind.RISK if kind == "risks" else SCFCatalogTranslationKind.THREAT
    attach_translations(page.object_list, entity_kind)
    grouping_qs = KINDS[kind].objects.all()
    if selected_edition and selected_edition != "all":
        grouping_qs = grouping_qs.filter(edition__version=selected_edition)
    return render(
        request,
        "management/scf_reference_list.html",
        {
            "kind": kind,
            "page": page,
            "editions": editions,
            "active_edition": active_edition,
            "selected_edition": selected_edition,
            "groupings": grouping_qs.order_by("grouping").values_list("grouping", flat=True).distinct(),
        },
    )


@navigation_read_required("risks")
@require_safe
def catalog_detail(request, kind, pk):
    if kind not in KINDS:
        raise Http404
    entry = get_object_or_404(KINDS[kind].objects.select_related("edition"), pk=pk)
    entity_kind = SCFCatalogTranslationKind.RISK if kind == "risks" else SCFCatalogTranslationKind.THREAT
    attach_translations([entry], entity_kind)
    likelihood = request.GET.get("likelihood", "")
    if likelihood and likelihood not in RATINGS:
        raise Http404
    page = Paginator(entry_controls(entry, likelihood), PAGE_SIZE).get_page(request.GET.get("page"))
    page.object_list = link_controls(page.object_list, entry.edition, request)
    return render(
        request,
        "management/scf_reference_detail.html",
        {
            "entry": entry,
            "kind": kind,
            "translation_jump_kind": "risk" if kind == "risks" else "threat",
            "page": page,
            "ratings": RATINGS,
            "likelihood": likelihood,
            "can_manage_translations": can_manage_catalog_translations(request.user),
            "active_translation_lang": active_translation_language(),
            "materiality": [
                (label, entry.materiality.get(key, _("Unknown"))) for key, label in MATERIALITY_LABELS.items()
            ],
        },
    )
