from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django import forms, template
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html

register = template.Library()


@register.filter
def form_field_anchor(bound_field) -> str:
    picker = getattr(bound_field.form, "control_picker", None)
    if picker and picker["field_name"] == bound_field.name:
        return bound_field.auto_id
    if bound_field.field.widget.use_fieldset:
        return f"{bound_field.auto_id}_group"
    return bound_field.id_for_label


@register.filter
def form_field_classes(bound_field) -> str:
    """Return layout classes based on the actual widget, not only its input type."""
    widget = bound_field.field.widget
    input_type = getattr(widget, "input_type", None) or "control"
    widget_type = "textarea" if isinstance(widget, forms.Textarea) else input_type
    classes = ["form-field", f"form-field-{widget_type}"]
    if getattr(widget, "allow_multiple_selected", False):
        classes.append("form-field-multiple")
    if getattr(widget, "use_fieldset", False):
        classes.append("form-field-choice")
    if isinstance(widget, forms.CheckboxInput):
        classes.append("form-check")
    return " ".join(classes)


@register.simple_tag(takes_context=True)
def page_url(context, parameter: str, page_number: int) -> str:
    request = context.get("request")
    if request is None:
        return ""
    query = request.GET.copy()
    query[parameter or "page"] = page_number
    return f"?{query.urlencode()}"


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


@register.simple_tag(takes_context=True)
def management_nav_attrs(context, item: str, base_class: str = ""):
    """Mark the management destination that owns the current route."""
    navigation = context.get("management_navigation") or {}
    is_current = navigation.get("item") == item
    classes = " ".join(value for value in (base_class, "active" if is_current else "") if value)
    if is_current:
        return format_html('class="{}" aria-current="{}"', classes, "page")
    if classes:
        return format_html('class="{}"', classes)
    return ""


def _context_value(context, path: str):
    value = context
    for part in path.split("."):
        if hasattr(value, "get"):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
        if value is None:
            return None
        if callable(value):
            value = value()
    return value


@register.inclusion_tag("management/_breadcrumbs.html", takes_context=True)
def management_breadcrumbs(context):
    navigation = context.get("management_navigation") or {}
    breadcrumbs = []
    for source in navigation.get("breadcrumbs", []):
        item = dict(source)
        label_source = item.pop("label_source", "")
        label_prefix = item.pop("label_prefix", "")
        skip_if_missing = item.pop("skip_if_missing", False)
        dynamic_label = None
        if label_source:
            dynamic_label = _context_value(context, label_source)
            if dynamic_label not in (None, ""):
                item["label"] = f"{label_prefix}{dynamic_label}"
            elif skip_if_missing:
                continue
        url_name = item.pop("url_name", "")
        url_arg_sources = item.pop("url_arg_sources", ())
        url_query = item.pop("url_query", "")
        if url_name:
            args = [_context_value(context, path) for path in url_arg_sources]
            if any(value in (None, "") for value in args):
                if skip_if_missing:
                    continue
            else:
                try:
                    item["url"] = f"{reverse(url_name, args=args)}{url_query}"
                except NoReverseMatch:
                    if skip_if_missing:
                        continue
        breadcrumbs.append(item)
    return {"breadcrumbs": breadcrumbs}


@register.filter
def brl(value) -> str:
    try:
        number = Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return "—"
    formatted = f"{number:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {formatted}"


@register.filter
def ptbr_number(value) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return "—"
    places = max(0, min(4, -number.as_tuple().exponent))
    formatted = f"{number:,.{places}f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return formatted


@register.filter
def ptbr_date(value) -> str:
    if value in (None, ""):
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed_date = date.fromisoformat(str(value))
        except ValueError:
            return str(value)
        return parsed_date.strftime("%d/%m/%Y")
    return parsed.strftime("%d/%m/%Y" if "T" not in str(value) else "%d/%m/%Y %H:%M")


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
            "RETURNED",
        ]
    ):
        return "warning"
    if any(
        word in value
        for word in [
            "PUBLISHED",
            "SYNCED",
            "SUCCEEDED",
            "READY",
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


@register.simple_tag
def planning_relations(item, user):
    from django.db.models import Q

    from governance.models import PlanningAction, PlanningNeed, PlanningRisk
    from governance.services.planning import scoped_planning_cycles
    from governance.services.planning_workspace import cycle_url, visible
    from work.models import Project

    if item is None:
        return []
    label = item._meta.model_name
    relations = {"service": "services", "itprocess": "processes", "contract": "contracts", "governancerisk": "governance_risks"}
    cycles = scoped_planning_cycles(user)
    actions = PlanningAction.objects.filter(plan_revision__plan__cycle__in=cycles).select_related("plan_revision__plan__cycle")
    if isinstance(item, Project):
        actions = actions.filter(project_links__project=item)
    elif label in relations:
        condition = Q(**{relations[label]: item})
        if label == "governancerisk":
            condition |= Q(plan_risks__linked_risk=item)
        actions = actions.filter(condition)
    else:
        return []
    result = []
    for action in actions.distinct():
        if visible(PlanningAction.objects.filter(pk=action.pk), user, action.plan_revision.plan.cycle).exists():
            result.append({"title": str(action), "context": f"{action.plan_revision.plan.code} · revisão {action.plan_revision.revision}", "url": cycle_url(action.plan_revision.plan.cycle, "plan", revision=action.plan_revision, section="actions") + "#item-" + str(action.pk)})
    if label in {"service", "itprocess", "contract"}:
        needs = PlanningNeed.objects.filter(campaign__foundation__cycle__in=cycles, **{relations[label]: item}).select_related("campaign__foundation__cycle")
        for need in needs.distinct():
            if visible(PlanningNeed.objects.filter(pk=need.pk), user, need.campaign.foundation.cycle).exists():
                result.append({"title": str(need), "context": "Necessidade · " + need.campaign.foundation.cycle.code, "url": cycle_url(need.campaign.foundation.cycle, "needs", foundation=need.campaign.foundation) + "#need-" + str(need.pk)})
    if label == "governancerisk":
        for risk in PlanningRisk.objects.filter(linked_risk=item, plan_revision__plan__cycle__in=cycles).select_related("plan_revision__plan__cycle"):
            if visible(PlanningRisk.objects.filter(pk=risk.pk), user, risk.plan_revision.plan.cycle).exists():
                result.append({"title": risk.title, "context": "Risco do plano · " + risk.plan_revision.plan.code, "url": cycle_url(risk.plan_revision.plan.cycle, "plan", revision=risk.plan_revision, section="resources") + "#item-" + str(risk.pk)})
    return result
