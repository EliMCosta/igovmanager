from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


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
        ]
    ):
        return "success"
    return "secondary"
