"""Server-rendered context propagation for navigation, including no-JS clients."""

from html import unescape

from django import template
from django.utils.html import conditional_escape, format_html_join
from django.utils.translation import gettext

from core.unit_scope import INSTITUTIONAL_MODELS, coverage_filter_shown, scope_label, scope_url

register = template.Library()


class ScopeLinkNode(template.Node):
    def __init__(self, nodelist):
        self.nodelist = nodelist

    def render(self, context):
        from governance.services.grc_journey import journey_url

        value = unescape(self.nodelist.render(context))
        request = context.get("request")
        return conditional_escape(journey_url(request, scope_url(request, value)))


@register.tag
def scope_link(parser, token):
    nodelist = parser.parse(("endscope_link",))
    parser.delete_first_token()
    return ScopeLinkNode(nodelist)


@register.simple_tag(takes_context=True)
def scope_fields(context):
    from governance.services.grc_journey import PARAMETER

    request = context.get("request")
    scope = getattr(request, "analysis_scope", None)
    parameters = scope.parameters() if scope else {}
    if coverage_filter_shown(request):
        # The form's own coverage select (management/_coverage_filter.html) carries it.
        parameters.pop("scope_content", None)
    if journey := getattr(request, "grc_journey", None):
        parameters[PARAMETER] = journey["pk"]
    return format_html_join("", '<input type="hidden" name="{}" value="{}">', parameters.items())


@register.simple_tag(takes_context=True)
def analysis_notice_state(context):
    """Whether the analysis scope applies to this page: its policy and, for a record, if it lies outside."""
    request = context.get("request")
    if not request or not getattr(request, "analysis_scope", None):
        return {}
    policy = request.analysis_policy
    result = {"policy": policy, "label": scope_label(request), "request": request}
    if policy != "object":
        return result
    # Only inspect already-authorized objects supplied by the view; never fetch
    # a URL identifier merely to decide whether to display an informational notice.
    obj = None
    for key in (
        "service",
        "project",
        "task",
        "record",
        "indicator",
        "contract",
        "program",
        "document",
        "body",
        "objective",
        "risk",
        "item",
        "process",
        "cycle",
        "execution",
        "decision",
        "change",
        "plan",
        "evaluation",
        "appropriation",
        "routine",
    ):
        candidate = context.get(key)
        if candidate is not None and hasattr(candidate, "unit_id"):
            obj = candidate
            break
    if obj is None:
        indirect = (
            ("instance", ("process",)),
            ("campaign", ("program",)),
            ("engagement", ("program",)),
            ("report", ("program",)),
            ("finding", ("program",)),
            ("evidence", ("program",)),
            ("assessment", ("campaign", "program")),
            ("entry", ("contract",)),
            ("entry", ("appropriation",)),
        )
        for key, attrs in indirect:
            candidate = context.get(key)
            for attr in attrs:
                candidate = getattr(candidate, attr, None) if candidate is not None else None
            if candidate is not None and hasattr(candidate, "unit_id"):
                obj = candidate
                break
    if obj is not None:
        unit_id = obj.unit_id
        model_label = getattr(getattr(obj, "_meta", None), "label_lower", "")
        is_institutional = unit_id is None and model_label in INSTITUTIONAL_MODELS
        result["outside"] = False if is_institutional else not request.analysis_scope.contains(unit_id)
        from core.unit_scope import available_management_units

        if (
            result["outside"]
            and unit_id
            and available_management_units(request.user).filter(pk=unit_id).exists()
        ):
            from dataclasses import replace

            target = scope_url(
                request,
                request.path,
                scope=replace(request.analysis_scope, unit_id=str(unit_id), content="local"),
                reset=True,
            )
            result["unit_url"] = target
    return result


@register.simple_tag(takes_context=True)
def export_filter_fields(context):
    request = context.get("request")
    if request is None:
        return ""
    params = request.GET.copy()
    # Include implicit page defaults so a new export captures the displayed population.
    if "board_view" in context:
        params.setdefault("tab", context.get("selected_tab", "mine"))
        params.setdefault("view", "kanban" if context["board_view"] else "list")
    for control in context.get("filter_controls", ()):
        if control.get("name") == "program_archived" and "program_archived" not in params:
            params["program_archived"] = control.get("value", "false")
    return format_html_join(
        "",
        '<input type="hidden" name="{}" value="{}">',
        (
            (key, value)
            for key in (
                "q",
                "state",
                "horizon",
                "focus",
                "status",
                "priority",
                "probability",
                "severity",
                "origin",
                "impact",
                "management_scope",
                "year",
                "type",
                "scope",
                "item",
                "supplier",
                "process_reference",
                "appropriation",
                "entry",
                "project",
                "domain",
                "kind",
                "due",
                "deadline",
                "assignee",
                "query",
                "tab",
                "view",
                "group",
                "program_archived",
                "personal_unit",
                "personal_mode",
            )
            for value in params.getlist(key)
        ),
    )


@register.simple_tag
def record_coverage(record):
    unit = getattr(record, "unit", None)
    if unit is not None:
        return unit.code
    label = getattr(getattr(record, "_meta", None), "label_lower", "")
    return gettext("Organization-wide") if label in INSTITUTIONAL_MODELS else gettext("No unit")
