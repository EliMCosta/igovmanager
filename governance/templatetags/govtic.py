from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def nav_attrs(context, *route_names: str, base_class: str = ""):
    """Mark the navigation entry that owns the current route."""
    request = context.get("request")
    resolver_match = getattr(request, "resolver_match", None)
    is_current = bool(resolver_match and resolver_match.url_name in route_names)
    classes = " ".join(item for item in (base_class, "active" if is_current else "") if item)
    if is_current:
        return format_html('class="{}" aria-current="{}"', classes, "page")
    if classes:
        return format_html('class="{}"', classes)
    return ""


@register.filter
def brl(value) -> str:
    try:
        number = Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return "—"
    formatted = f"{number:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {formatted}"


@register.filter
def pretty_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


@register.filter
def status_class(value: str) -> str:
    value = str(value or "").upper()
    if value in {"VALIDATING", "PROCESSING", "RUNNING"}:
        return "info"
    if any(
        word in value
        for word in [
            "URGENT",
            "EXPIRED",
            "VENCIDO",
            "DEAD",
            "INVALID",
            "ERROR",
            "CRITICAL",
            "CRÍTICO",
            "MISSED",
            "FAILED",
            "REJECTED",
            "NONCOMPLIANT",
            "NAO_CONFORME",
            "NÃO CONFORME",
        ]
    ):
        return "danger"
    if any(
        word in value
        for word in [
            "START",
            "REVIEW",
            "WARNING",
            "PENDING",
            "RETRY",
            "SEM DATA",
            "AT_RISK",
            "ALTO",
            "MÉDIO",
            "ASSESSED",
            "PARTIAL",
            "PARCIAL",
            "EM_REMEDIACAO",
            "AGUARDANDO_VERIFICACAO",
            "DEVOLVIDA",
        ]
    ):
        return "warning"
    if any(
        word in value
        for word in [
            "PUBLISHED",
            "SYNCED",
            "SUCCEEDED",
            "VALID",
            "ON_TRACK",
            "EM DIA",
            "APPROVED",
            "ACHIEVED",
            "IMPLEMENTED",
            "COMPLIANT",
            "MET",
            "SUCCESS",
            "BAIXO",
            "CONFORME",
            "APROVADA",
            "ENCERRADO",
        ]
    ):
        return "success"
    return "secondary"
