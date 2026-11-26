"""Template filters for rendering per-instance local SCF catalog translations safely."""

from __future__ import annotations

from django import template

from compliance.models import SCFCatalogTranslationKind
from compliance.services.scf_translations import is_translated, resolve_field, resolve_lang

register = template.Library()


@register.filter
def scf_text(obj, field_name: str):
    """Return the translated field value attached to ``obj``, falling back to English."""
    return resolve_field(obj, field_name)


@register.filter
def scf_lang(obj) -> str:
    """Return the effective BCP-47 language tag for ``obj`` ('pt-br', 'es', or 'en')."""
    return resolve_lang(obj)


@register.filter
def scf_is_translated(obj) -> bool:
    """Return True if a local translation is active on ``obj``."""
    return is_translated(obj)


@register.filter
def scf_dict_items(obj, field_name: str):
    """Return ``(key, value)`` pairs for a dict catalog field (maturity_criteria/solutions) with translations."""
    value = resolve_field(obj, field_name)
    if isinstance(value, dict):
        return value.items()
    return ()


@register.filter
def scf_control_title(program_control) -> str:
    """Resolve title with precedence: ProgramControl.local_title -> translated SCF title -> English SCF title."""
    if program_control is None:
        return ""
    local = getattr(program_control, "local_title", "")
    if local:
        return local
    control = getattr(program_control, "control", None)
    return resolve_field(control, "title") if control is not None else ""


@register.filter
def scf_preview(entry) -> str:
    """Return a concise single-line preview of a SCFCatalogTranslation entry."""
    if entry is None:
        return ""
    fields = getattr(entry, "translated_fields", None) or getattr(entry, "source_fields", None) or {}
    kind = getattr(entry, "entity_kind", "")
    if kind == SCFCatalogTranslationKind.DOMAIN:
        return fields.get("name", "")
    if kind == SCFCatalogTranslationKind.OBJECTIVE:
        return fields.get("statement", "")
    return fields.get("title", "")
