"""Built-in SCF risk/threat references in the risk workspace."""

from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_safe

from compliance.models import SCFReferenceEdition
from compliance.services.scf_references import (
    KINDS,
    MATERIALITY_LABELS,
    RATINGS,
    entries,
    entry_controls,
    link_controls,
)
from core.list_filters import PAGE_SIZE
from core.navigation import navigation_read_required


@navigation_read_required("risks")
@require_safe
def catalog_list(request, kind="risks"):
    if kind not in KINDS:
        raise Http404
    page = Paginator(entries(kind, request.GET), PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "management/scf_reference_list.html",
        {
            "kind": kind,
            "page": page,
            "editions": SCFReferenceEdition.objects.all(),
            "groupings": KINDS[kind]
            .objects.order_by("grouping")
            .values_list("grouping", flat=True)
            .distinct(),
        },
    )


@navigation_read_required("risks")
@require_safe
def catalog_detail(request, kind, pk):
    if kind not in KINDS:
        raise Http404
    entry = get_object_or_404(KINDS[kind].objects.select_related("edition"), pk=pk)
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
            "page": page,
            "ratings": RATINGS,
            "likelihood": likelihood,
            "materiality": [
                (label, entry.materiality.get(key, _("Unknown"))) for key, label in MATERIALITY_LABELS.items()
            ],
        },
    )
