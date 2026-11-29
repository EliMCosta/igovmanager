"""Web UI workspace for browsing, initializing, and editing local SCF catalog translations."""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, TextField
from django.db.models.functions import Cast
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.models import (
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
    SCFCatalogTranslationStatus,
    SCFControl,
    SCFDomain,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.permissions import (
    can_manage_catalog_translations,
    can_read_catalog_translations,
)
from compliance.services.scf_loader import active_scf_release
from compliance.services.scf_translations import (
    active_translation_language,
    ensure_translation_entry_for_object,
    filter_translations_for_edition,
    initialize_language_translations,
    json_text_search_q,
    normalize_language_code,
    previous_translation_hint,
    reset_translation,
    translatable_languages,
    translation_summary,
    update_translation,
)
from core.list_filters import PAGE_SIZE

from .view_helpers import login_required

_JUMP_MODELS = {
    "domain": SCFDomain,
    "control": SCFControl,
    "objective": SCFAssessmentObjective,
    "risk": SCFRiskCatalogEntry,
    "threat": SCFThreatCatalogEntry,
}

_FIELD_LABELS = {
    "name": gettext_lazy("Domain name"),
    "title": gettext_lazy("Title"),
    "description": gettext_lazy("Description"),
    "question": gettext_lazy("Assessment question"),
    "statement": gettext_lazy("Assessment objective statement"),
    "grouping": gettext_lazy("Grouping"),
}

_MULTILINE_FIELDS = {"description", "question", "statement"}


def _default_target_language(request: HttpRequest) -> str:
    languages = translatable_languages()
    valid = {code for code, _ in languages}
    requested = normalize_language_code(request.GET.get("language") or request.POST.get("language"))
    if requested in valid:
        return requested
    active = active_translation_language()
    if active and active in valid:
        return active
    return languages[0][0] if languages else ""


@login_required
def catalog_translations_list(request: HttpRequest) -> HttpResponse:
    if not can_read_catalog_translations(request.user):
        raise PermissionDenied

    languages = translatable_languages()
    selected_language = _default_target_language(request)
    editions = list(
        dict.fromkeys(
            SCFCatalogRelease.objects.order_by("-version_year", "-version_minor", "-created_at").values_list(
                "version", flat=True
            )
        )
    )
    active_release = active_scf_release()
    active_version = active_release.version if active_release else (editions[0] if editions else "")
    raw_edition = (request.GET.get("edition") or "").strip()
    if raw_edition == "all":
        selected_edition = "all"
    elif raw_edition:
        selected_edition = raw_edition
    else:
        selected_edition = active_version

    entity_kind = (request.GET.get("entity_kind") or "").strip().upper()
    if entity_kind not in SCFCatalogTranslationKind.values:
        entity_kind = ""
    status_filter = (request.GET.get("status") or "").strip().upper()
    if status_filter not in SCFCatalogTranslationStatus.values:
        status_filter = ""
    domain_filter = (request.GET.get("domain") or "").strip().upper()
    query = (request.GET.get("q") or "").strip()

    queryset = SCFCatalogTranslation.objects.select_related("updated_by")
    if selected_language:
        queryset = queryset.filter(language=selected_language)
    if selected_edition and selected_edition != "all":
        queryset = filter_translations_for_edition(queryset, selected_edition)
    if entity_kind:
        queryset = queryset.filter(entity_kind=entity_kind)
    if status_filter:
        queryset = queryset.filter(status=status_filter)
    if domain_filter:
        queryset = queryset.filter(domain_code=domain_filter)
    if query:
        queryset = queryset.annotate(
            _source_text=Cast("source_fields", output_field=TextField()),
            _translated_text=Cast("translated_fields", output_field=TextField()),
        ).filter(
            Q(reference_code__icontains=query)
            | Q(domain_code__icontains=query)
            | json_text_search_q("_source_text", query)
            | json_text_search_q("_translated_text", query)
        )

    summary_rows = translation_summary(
        language=selected_language or None,
        edition=None if selected_edition == "all" else (selected_edition or None),
    )
    summary = summary_rows[0] if summary_rows else None
    domain_choices = list(
        SCFCatalogTranslation.objects.filter(language=selected_language)
        .exclude(domain_code="")
        .order_by("domain_code")
        .values_list("domain_code", flat=True)
        .distinct()
    )
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))

    kind_rows = []
    for kind_code, kind_label in SCFCatalogTranslationKind.choices:
        counts = (summary["by_kind"].get(kind_code) if summary else None) or {
            "total": 0,
            "translated": 0,
            "original": 0,
        }
        kind_rows.append({"code": kind_code, "label": kind_label, **counts})

    return render(
        request,
        "compliance/catalog_translations_list.html",
        {
            "languages": languages,
            "selected_language": selected_language,
            "editions": editions,
            "selected_edition": selected_edition,
            "active_version": active_version,
            "entity_kind": entity_kind,
            "entity_kind_choices": SCFCatalogTranslationKind.choices,
            "status_filter": status_filter,
            "status_choices": SCFCatalogTranslationStatus.choices,
            "domain_filter": domain_filter,
            "domain_choices": domain_choices,
            "query": query,
            "summary": summary,
            "kind_rows": kind_rows,
            "page": page,
            "can_manage": can_manage_catalog_translations(request.user),
        },
    )


@login_required
@require_POST
def catalog_translations_initialize(request: HttpRequest) -> HttpResponse:
    if not can_manage_catalog_translations(request.user):
        raise PermissionDenied

    language = normalize_language_code(request.POST.get("language"))
    edition = (request.POST.get("edition") or "").strip()
    if edition == "all":
        edition = ""
    try:
        result = initialize_language_translations(
            language,
            edition=edition or None,
            actor=request.user,
            source="WEB",
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request,
            gettext(
                "Language {lang} synchronized for SCF {edition}: {created} new item(s) initialized with original English text, "
                "{preserved} existing translation(s) preserved."
            ).format(
                lang=result["language"],
                edition=result["edition"],
                created=result["created"],
                preserved=result["preserved_translated"],
            ),
        )
    params = urlencode(
        {
            "language": language,
            **({"edition": edition} if edition else {}),
        }
    )
    return redirect(f"{reverse('compliance:catalog-translation-list')}?{params}")


def _build_edit_fields(entry: SCFCatalogTranslation, posted: dict | None = None):
    source = entry.source_fields or {}
    current = entry.translated_fields or source
    scalar_fields = []
    dict_sections = []

    for key, orig_val in source.items():
        if isinstance(orig_val, dict):
            current_map = current.get(key) if isinstance(current.get(key), dict) else {}
            rows = []
            for subkey, sub_orig in orig_val.items():
                field_name = f"map__{key}__{subkey}"
                sub_cur = posted.get(field_name) if posted is not None else current_map.get(subkey, sub_orig)
                rows.append(
                    {
                        "subkey": subkey,
                        "input_name": field_name,
                        "original": sub_orig,
                        "value": sub_cur,
                    }
                )
            section_label = (
                gettext("SCR-CMM 0–5 maturity criteria")
                if key == "maturity_criteria"
                else gettext("Possible solutions")
                if key == "solutions"
                else key
            )
            dict_sections.append({"key": key, "label": section_label, "rows": rows})
        else:
            field_name = f"field__{key}"
            cur_val = posted.get(field_name) if posted is not None else current.get(key, orig_val)
            scalar_fields.append(
                {
                    "key": key,
                    "label": _FIELD_LABELS.get(key, key),
                    "input_name": field_name,
                    "original": orig_val,
                    "value": cur_val,
                    "multiline": key in _MULTILINE_FIELDS,
                }
            )
    return scalar_fields, dict_sections


@login_required
def catalog_translation_edit(request: HttpRequest, pk) -> HttpResponse:
    if not can_read_catalog_translations(request.user):
        raise PermissionDenied
    entry = get_object_or_404(SCFCatalogTranslation.objects.select_related("updated_by"), pk=pk)
    can_manage = can_manage_catalog_translations(request.user)
    next_url = (request.GET.get("next") or request.POST.get("next") or "").strip()
    if next_url and not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = ""

    error = ""
    posted = None
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied
        action_name = (request.POST.get("action") or "save").strip()
        if action_name == "reset":
            reset_translation(entry, actor=request.user, source="WEB")
            messages.success(request, gettext("Translation restored to the original English text."))
            return redirect(request.get_full_path())

        posted = request.POST
        patch: dict = {}
        for key, orig_val in (entry.source_fields or {}).items():
            if isinstance(orig_val, dict):
                patch[key] = {
                    subkey: request.POST.get(f"map__{key}__{subkey}", "") for subkey in orig_val.keys()
                }
            else:
                patch[key] = request.POST.get(f"field__{key}", "")
        mark_translated = request.POST.get("mark_translated") == "1"
        explicit_status = SCFCatalogTranslationStatus.TRANSLATED if mark_translated else None
        try:
            update_translation(
                entry,
                translated_fields=patch,
                status=explicit_status,
                actor=request.user,
                source="WEB",
            )
        except ValidationError as exc:
            error = "; ".join(exc.messages)
        else:
            messages.success(request, gettext("Local translation saved."))
            if action_name == "save_next":
                next_pending = (
                    SCFCatalogTranslation.objects.filter(
                        language=entry.language,
                        entity_kind=entry.entity_kind,
                        status=SCFCatalogTranslationStatus.ORIGINAL,
                    )
                    .exclude(pk=entry.pk)
                    .order_by("reference_code")
                    .first()
                )
                if next_pending is not None:
                    return redirect("compliance:catalog-translation-edit", pk=next_pending.pk)
                messages.info(
                    request,
                    gettext("All items of this type are now translated for {lang}.").format(
                        lang=entry.language
                    ),
                )
            if next_url and action_name == "save":
                return redirect(next_url)
            return redirect("compliance:catalog-translation-edit", pk=entry.pk)

    scalar_fields, dict_sections = _build_edit_fields(entry, posted=posted)
    hint = previous_translation_hint(entry)
    hint_rows = []
    if hint is not None:
        for key, val in (hint.translated_fields or {}).items():
            if isinstance(val, dict):
                section_label = (
                    gettext("SCR-CMM 0–5 maturity criteria")
                    if key == "maturity_criteria"
                    else gettext("Possible solutions")
                    if key == "solutions"
                    else _FIELD_LABELS.get(key, key)
                )
                for subkey, subval in val.items():
                    if str(subval or "").strip():
                        hint_rows.append({"label": f"{section_label} — {subkey}", "value": str(subval)})
            elif str(val or "").strip():
                hint_rows.append({"label": _FIELD_LABELS.get(key, key), "value": str(val)})
    return render(
        request,
        "compliance/catalog_translation_edit.html",
        {
            "entry": entry,
            "scalar_fields": scalar_fields,
            "dict_sections": dict_sections,
            "hint": hint,
            "hint_rows": hint_rows,
            "can_manage": can_manage,
            "error": error,
            "next_url": next_url,
            "list_url": f"{reverse('compliance:catalog-translation-list')}?{urlencode({'language': entry.language, 'entity_kind': entry.entity_kind})}",
        },
    )


@login_required
def catalog_translation_jump(request: HttpRequest, kind: str, object_pk) -> HttpResponse:
    if not can_manage_catalog_translations(request.user):
        raise PermissionDenied
    model = _JUMP_MODELS.get(kind.lower())
    if model is None:
        raise Http404
    obj = get_object_or_404(model, pk=object_pk)
    language = _default_target_language(request)
    if not language:
        raise Http404
    entry = ensure_translation_entry_for_object(obj, language)
    next_url = (request.GET.get("next") or "").strip()
    target = reverse("compliance:catalog-translation-edit", args=[entry.pk])
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = f"{target}?{urlencode({'next': next_url})}"
    return redirect(target)
