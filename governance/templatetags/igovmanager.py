from __future__ import annotations

import json
from datetime import date, datetime
from urllib.parse import urlencode, urlsplit

from django import forms, template
from django.db import DatabaseError
from django.db.models import Q
from django.templatetags.static import static
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

from core.form_presentation import field_describedby, field_presentation, form_layout
from core.forms import person_label as _person_label
from core.forms import picker_label as _picker_label
from core.translation_catalog import javascript_catalog_url
from core.unit_scope import scope_url

register = template.Library()
register.filter("field_presentation", field_presentation)
register.filter("field_describedby", field_describedby)
register.simple_tag(form_layout)
register.simple_tag(javascript_catalog_url)


@register.inclusion_tag("management/_help_navigation.html", takes_context=True)
def help_navigation(context, key):
    from core.navigation import help_navigation_destination

    return {
        "destination": help_navigation_destination(context["request"].user, key),
        "request": context["request"],
    }


@register.inclusion_tag("management/_feature_workflows.html", takes_context=True)
def feature_workflows(context):
    from core.module_access import current_availability
    from governance import process_reference as reference
    from governance.process_links import workflow_entries
    from governance.services.process_execution import readable_processes

    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    route = match.view_name if match else ""
    # Match the documented destinations rather than guessing from URL prefixes.
    workflows = [
        reference.localized(row)
        for row in workflow_entries()
        if any(
            destination["route"] == route
            and tuple(str(value) for value in destination.get("args", []))
            == tuple(str(value) for value in match.captured_kwargs.values())
            for destination in row.get("destinations", [])
        )
    ]
    if workflows and request.user.is_authenticated:
        availability = getattr(request, "module_availability", None) or current_availability()
        if availability.route_enabled("management:process-monitoring-detail"):
            readable = readable_processes(request.user)
            for workflow in workflows:
                workflow["monitor"] = workflow["key"] in readable
    return {"feature_workflows": workflows, "request": request}


@register.filter
def person_label(user):
    """Return the user's full name (or login when unnamed), or an empty string for None."""
    return _person_label(user)


@register.filter
def assignee(record, field):
    """Who answers for ``record.field``: "Unit head — TIC (Ana)", "Risk manager in TIC", or the person."""
    from core.holders import holder_label

    return holder_label(record, field) if record is not None else ""


@register.filter
def picker_label(user):
    """Return "Full name (login)" for a person picker option, or an empty string for None."""
    return _picker_label(user) if user else ""


ACTION_ICON_PATHS = {
    "next": "M5 12h14m-6-6 6 6-6 6",
    "external": "M14 3h7v7M21 3 10 14M10 3H3v18h18v-7",
    "open": "M3 5h7l2 3h9v13H3zM7 14h10m-4-4 4 4-4 4",
    "read": "m3 9 9-6 9 6v12H3zM3 9l9 7 9-7",
    "help": "M9 8a3 3 0 0 1 6 0c0 2-3 2-3 5m0 3v1M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
    "more": "M5 11v2M12 11v2M19 11v2",
    "follow": "M18 9a6 6 0 0 0-12 0c0 6-3 6-3 9h18c0-3-3-3-3-9M10 21h4",
    "unfollow": "m3 3 18 18M6 6v3c0 6-3 6-3 9h12M9 3a6 6 0 0 1 9 6v3M10 21h4",
    "fullscreen": "M8 3H3v5m13-5h5v5M3 16v5h5m8 0h5v-5M3 3l6 6m12-6-6 6M3 21l6-6m12 6-6-6",
    "exit_fullscreen": "M3 8h5V3m8 0v5h5M8 21v-5H3m18 0h-5v5",
    "edit": "M16 3l5 5M3 21l5-1L21 7a2 2 0 0 0-4-4L4 16z",
    "search": "M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0",
    "filter": "M3 4h18l-7 8v7l-4 2v-9z",
    "download": "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
    "back": "M19 12H5m6-6-6 6 6 6",
    "clear": "M6 6l12 12M6 18 18 6",
    "add": "M12 5v14M5 12h14",
    "undo": "M9 4 4 9l5 5M4 9h10a6 6 0 0 1 0 12",
    "redo": "m15 4 5 5-5 5M20 9H10a6 6 0 0 0 0 12",
    "start": "M5 4v16M19 5l-9 7 9 7z",
    "calendar": "M4 5h16v16H4zM8 3v4m8-4v4M4 10h16M11 14h2v2h-2z",
    "keyboard": "M2 5h20v14H2zM6 9h1m4 0h1m4 0h1M6 12h1m4 0h1m4 0h1M7 16h10",
    "expand": "M9 3H3v6m12-6h6v6M3 15v6h6m6 0h6v-6",
    "collapse": "M3 9h6V3m6 0v6h6M9 21v-6H3m18 0h-6v6",
    "expand_all": "m7 8 5-5 5 5M7 16l5 5 5-5",
    "collapse_all": "m7 3 5 5 5-5M7 21l5-5 5 5",
    "process": "M3 5h6v5H3zM15 14h6v5h-6zM6 10v6.5h9M9 7.5h9V14",
    "save": "M5 3h12l4 4v14H3V3zM7 3v6h10V3M7 21v-8h10v8",
    "delete": "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7",
    "copy": "M9 9h12v12H9zM5 15H3V3h12v2",
    "refresh": "M20 7v5h-5M4 17v-5h5M6 6a8 8 0 0 1 14 6M4 12a8 8 0 0 0 14 6",
    "upload": "M12 16V3m-5 5 5-5 5 5M4 16v5h16v-5",
    "send": "m3 3 18 9-18 9 4-9-4-9Zm4 9h14",
    "check": "m5 12 4 4L19 6",
    "reject": "M6 6l12 12M6 18 18 6M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
    "archive": "M3 3h18v5H3zM5 8v13h14V8M9 12h6",
    "publish": "M4 10v4h4l9 5V5l-9 5H4ZM8 14l2 7h3M20 9v6",
    "pause": "M7 4h3v16H7zM14 4h3v16h-3z",
    "play": "m7 3 14 9-14 9V3Z",
    "warning": "m12 3 10 18H2L12 3ZM12 9v5m0 3v1",
    "assign": "M15 21v-3a5 5 0 0 0-10 0v3M14 6a4 4 0 1 1-8 0 4 4 0 0 1 8 0M17 11h6m-3-3v6",
    "link": "m10 14 4-4M8 16l-1 1a4 4 0 0 1-6-6l5-5a4 4 0 0 1 6 0m0 12a4 4 0 0 0 6 0l5-5a4 4 0 0 0-6-6l-1 1",
    "unlink": "m4 4 16 16M8 16l-1 1a4 4 0 0 1-6-6l3-3m8 10a4 4 0 0 0 6 0l5-5a4 4 0 0 0-6-6l-1 1",
    "up": "M12 20V4m-6 6 6-6 6 6",
    "down": "M12 4v16m-6-6 6 6 6-6",
    "zoom_in": "M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0M6 10h8m-4-4v8",
    "zoom_out": "M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0M6 10h8",
    "settings": "M4 7h16M4 17h16M8 4v6m8 4v6",
    "comment": "M3 3h18v14H9l-6 4V3Zm4 5h10M7 12h7",
    "lock": "M5 10h14v11H5zM8 10V6a4 4 0 0 1 8 0v4M12 14v3",
    "history": "M3 3v6h6M3 9a9 9 0 1 1 0 6M12 7v5l3 2",
}


_SECOND_LINE_CONCEPT = gettext_lazy(
    "Second-line review: someone other than the assessor checks tests, evidence and conclusion before validating."
)

# Plain labels for GRC jargon. The technical term and its meaning stay one hover, focus or tap away.
GLOSSARY = {
    "baseline": (
        gettext_lazy("Control list"),
        gettext_lazy(
            "Baseline: the controls the program commits to assess. Each revision is frozen when activated."
        ),
    ),
    "draft_revision": (
        gettext_lazy("Draft list"),
        gettext_lazy(
            "Revision in preparation: the next version of the control list. "
            "The list in effect keeps applying until this one is activated."
        ),
    ),
    "active_revision": (
        gettext_lazy("List in effect"),
        gettext_lazy("Active revision: the version of the control list used by current assessments."),
    ),
    "obligation": (
        pgettext_lazy("control classification", "Obligation"),
        gettext_lazy(
            "MCR (minimum compliance requirement): required by a law, regulation or contract. "
            "DSR (discretionary security requirement): adopted by organizational decision."
        ),
    ),
    "MCR": (
        pgettext_lazy("control classification", "Mandatory"),
        gettext_lazy("MCR — minimum compliance requirement: required by a law, regulation or contract."),
    ),
    "DSR": (
        pgettext_lazy("control classification", "Adopted"),
        gettext_lazy("DSR — discretionary security requirement: adopted by organizational decision."),
    ),
    "rasci": (
        gettext_lazy("Responsibilities"),
        gettext_lazy(
            "RASCI matrix: R executes; A answers for the result; S supports; C is consulted; I is informed."
        ),
    ),
    "maturity": (
        gettext_lazy("Maturity"),
        gettext_lazy(
            "Level from 0 to 5 showing how established the control is; the current level is compared with the target."
        ),
    ),
    "first_line": (
        gettext_lazy("Assessor"),
        gettext_lazy(
            "First line: the person who runs the tests, gathers the evidence and concludes the assessment."
        ),
    ),
    "second_line": (
        gettext_lazy("Independent review"),
        _SECOND_LINE_CONCEPT,
    ),
    "second_line_reviewer": (
        gettext_lazy("Reviewer"),
        _SECOND_LINE_CONCEPT,
    ),
    "scf_objectives": (
        gettext_lazy("Assessment objectives"),
        gettext_lazy(
            "SCF (Secure Controls Framework) assessment objectives: specific criteria that demonstrate "
            "the control. Each one is met, not met or not applicable."
        ),
    ),
    "risk_triage": (
        gettext_lazy("Related institutional risks"),
        gettext_lazy(
            "Link this finding to an institutional risk scenario. SCF catalog references are associated in the risk record; probability, impact and treatment are assessed in risk management."
        ),
    ),
    "disposition": (
        gettext_lazy("What will be done"),
        gettext_lazy(
            "Corrective measures decision (disposition): correct, replan or keep the current planning. "
            "Keeping it neither accepts the risk nor makes the control compliant."
        ),
    ),
    "actions": (
        gettext_lazy("Actions"),
        gettext_lazy("Corrective actions: each one has an owner, a deadline and proof of completion."),
    ),
    "verification": (
        gettext_lazy("Correction check"),
        gettext_lazy(
            "Correction verification: an independent reviewer checks the completed action evidence and "
            "confirms or returns the correction. No new assessment is required."
        ),
    ),
    "external_response": (
        gettext_lazy("Reply to the auditor"),
        gettext_lazy(
            "External response: the formal reply to the audit body. It has its own deadline and does not "
            "settle the correction."
        ),
    ),
    "finding_owner": (
        gettext_lazy("Owner"),
        gettext_lazy("First-line owner: the person who answers for the finding and its corrective actions."),
    ),
    "finding_priority": (
        gettext_lazy("Severity"),
        gettext_lazy(
            "Classify the exposure in the corrective measures decision; this does not require risk triage."
        ),
    ),
    "pdtic": (
        gettext_lazy("IT Tactical Plan (PDTIC)"),
        gettext_lazy(
            "Information and Communication Technology Master Plan (PDTIC / SISP): tactical instrument that translates strategic IT objectives into prioritized actions, budget, and delivery targets."
        ),
    ),
    "pei": (
        gettext_lazy("Strategic Plan (PEI)"),
        gettext_lazy(
            "Institutional Strategic Plan (PEI): multi-year guiding instrument establishing organizational mission, vision, and strategic objectives."
        ),
    ),
    "pca": (
        gettext_lazy("Annual Procurement Plan (PCA)"),
        gettext_lazy(
            "Annual Procurement Plan (PCA — Law 14.133/2021): consolidated annual schedule of planned acquisitions and contracts."
        ),
    ),
    "dfd": (
        gettext_lazy("Demand Formalization Document (DFD)"),
        gettext_lazy(
            "Document formalizing the organizational need, justification, expected volume, and strategic alignment before procurement planning."
        ),
    ),
    "etp": (
        gettext_lazy("Preliminary Technical Study (ETP)"),
        gettext_lazy(
            "Feasibility study comparing needs, market alternatives, lifecycle costs, and technical requirements before contracting."
        ),
    ),
    "tr": (
        gettext_lazy("Terms of Reference (TR)"),
        gettext_lazy(
            "Document specifying object definition, acceptance criteria, service levels, and supplier obligations for hiring goods or services."
        ),
    ),
    "srp": (
        gettext_lazy("Price Registration System (SRP)"),
        gettext_lazy(
            "Special procurement procedure (Law 14.133/2021) that registers binding supplier prices for future demand-based contracting."
        ),
    ),
    "loa": (
        gettext_lazy("Annual Budget Law (LOA)"),
        gettext_lazy(
            "Annual Budget Law (LOA): statutory budget authorization defining appropriations and expenditure ceilings."
        ),
    ),
    "pdca": (
        gettext_lazy("PDCA cycle"),
        gettext_lazy(
            "Plan–Do–Check–Act continuous improvement cycle (ISO/IEC 20000-1 & COBIT MEA01): establish commitments, run with controls, check results, and act on deviations."
        ),
    ),
    "tco": (
        gettext_lazy("Total Cost of Ownership (TCO)"),
        gettext_lazy(
            "Total lifecycle cost of an alternative across the comparison horizon, combining initial acquisition, annual operation, and migration or retirement costs."
        ),
    ),
    "gut": (
        gettext_lazy("Prioritization matrix (GUT)"),
        gettext_lazy(
            "GUT matrix (Gravity, Urgency, Tendency — weighted 34/33/33): structured scoring criteria for prioritizing accepted planning needs."
        ),
    ),
    "key_result": (
        gettext_lazy("Key result"),
        gettext_lazy(
            "Measurable indicator commitment (OKR / COBIT MEA01) tracking progress toward an IT objective against target value and deadline."
        ),
    ),
    "value_stream": (
        gettext_lazy("Value stream"),
        gettext_lazy(
            "End-to-end sequence of activities, processes, and services (COBIT 2019 / ITIL 4) that turns demand into stakeholder value."
        ),
    ),
    "operational_handover": (
        gettext_lazy("Operational handover"),
        gettext_lazy(
            "Formal transition gate (COBIT BAI07) verifying runbooks, monitoring, service ownership, and support readiness before accepting delivery into operations."
        ),
    ),
    "urgent_authorization": (
        gettext_lazy("Urgent start authorization"),
        gettext_lazy(
            "Time-bound governance exception requiring a regularization deadline and separation of duties so urgent work can begin before plan approval."
        ),
    ),
    "bac": (
        gettext_lazy("Budget at completion (BAC)"),
        gettext_lazy("Total planned budget authorized for executing the project baseline (PMBOK 7)."),
    ),
    "planned_value": (
        gettext_lazy("Planned value (PV)"),
        gettext_lazy(
            "Authorized baseline budget assigned to scheduled work up to the status date (PMBOK 7)."
        ),
    ),
    "earned_value": (
        gettext_lazy("Earned value (EV)"),
        gettext_lazy("Value of work actually completed expressed in terms of its approved budget (PMBOK 7)."),
    ),
    "actual_cost": (
        gettext_lazy("Actual cost (AC)"),
        gettext_lazy("Realized cost incurred for work performed up to the status date (PMBOK 7)."),
    ),
    "spi": (
        gettext_lazy("Schedule performance index (SPI)"),
        gettext_lazy(
            "Ratio EV ÷ PV measuring schedule efficiency; values below 1.0 indicate delay (PMBOK 7)."
        ),
    ),
    "cpi": (
        gettext_lazy("Cost performance index (CPI)"),
        gettext_lazy(
            "Ratio EV ÷ AC measuring cost efficiency; values below 1.0 indicate cost overrun (PMBOK 7)."
        ),
    ),
    "eac": (
        gettext_lazy("Estimate at completion (EAC)"),
        gettext_lazy(
            "Projected total cost when work finishes, calculated as BAC ÷ CPI at current efficiency (PMBOK 7)."
        ),
    ),
    "vac": (
        gettext_lazy("Variance at completion (VAC)"),
        gettext_lazy(
            "Projected budget surplus or deficit at project finish, calculated as BAC − EAC (PMBOK 7)."
        ),
    ),
    "rto": (
        gettext_lazy("Recovery Time Objective (RTO)"),
        gettext_lazy(
            "Maximum acceptable downtime to restore a service, process, or product after disruption (ISO 22301)."
        ),
    ),
    "rpo": (
        gettext_lazy("Recovery Point Objective (RPO)"),
        gettext_lazy(
            "Maximum acceptable age of recovered data measured backward from a disruption event (ISO 22301)."
        ),
    ),
    "pir": (
        gettext_lazy("Post-implementation review (PIR)"),
        gettext_lazy(
            "Structured evaluation after deploying a change or release to confirm outcomes, incidents, and lessons learned (ITIL 4)."
        ),
    ),
}


@register.simple_tag
def term(key, label=None, plain_text=False):
    """A plain label whose technical concept appears on hover, focus or tap.

    ``plain_text`` gives the label alone, for badges, links and summaries that cannot hold a button."""
    plain, concept = GLOSSARY.get(key, (key, ""))
    if not concept or plain_text:
        return label or plain
    return format_html(
        '<button type="button" class="ui-term" data-ui-tooltip="help" title="{}">{}</button>',
        concept,
        label or plain,
    )


@register.simple_tag
def term_concept(key):
    """The concept alone, for elements that cannot hold a button (links, summaries)."""
    return GLOSSARY.get(key, ("", ""))[1]


@register.filter
def same_page(url, path):
    """True for a link that only jumps within the current page (``#section`` or ``path#section``)."""
    url = str(url or "")
    return "#" in url and url.split("#", 1)[0] in ("", path)


@register.simple_tag
def action_icon_names():
    return ACTION_ICON_PATHS


@register.simple_tag
def action_icon(name):
    if name not in ACTION_ICON_PATHS:
        raise KeyError(name)
    return format_html(
        '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="{}#action-{}"/></svg>',
        static("img/icons.svg"),
        name,
    )


@register.filter
def is_searchable_select(bound_field) -> bool:
    return bool(bound_field.field.widget.attrs.get("data-searchable"))


@register.filter
def form_field_anchor(bound_field) -> str:
    picker = getattr(bound_field.form, "control_picker", None)
    if picker and picker["field_name"] == bound_field.name:
        return bound_field.auto_id
    if bound_field.field.widget.use_fieldset:
        return f"{bound_field.auto_id}_group"
    return bound_field.id_for_label


@register.filter
def render_field(bound_field):
    """Apply shared controls to every Django widget, including plain forms."""
    widget = bound_field.field.widget
    if isinstance(widget, (forms.CheckboxSelectMultiple, forms.RadioSelect)):
        control_class = ""
    elif isinstance(widget, forms.CheckboxInput):
        control_class = "ui-choice"
    elif isinstance(widget, forms.Select):
        control_class = "ui-select"
    else:
        control_class = "ui-input"
    classes = widget.attrs.get("class", "").split()
    if control_class and control_class not in classes:
        classes.append(control_class)
    attrs = {"class": " ".join(classes)}
    described_by = field_describedby(bound_field)
    if described_by:
        attrs["aria-describedby"] = described_by
    if isinstance(widget, forms.Textarea) and str(widget.attrs.get("rows", 10)) == "10":
        attrs["rows"] = 4
    return bound_field.as_widget(attrs=attrs)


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
        classes.append("ui-check")
    classes.append(f"form-size-{field_presentation(bound_field)['size']}")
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
def selected_filter_controls(context, controls):
    from core.list_filters import filter_values

    request = context.get("request")
    resolved = []
    for source in controls:
        control = {"value": "", "multiple": True, **source}
        if control["type"] == "select":
            control["values"] = filter_values(
                request.GET if request else {},
                control["name"],
                control["value"],
                allowed=[value for value, _ in control["choices"]],
            )
            control["value"] = control["values"]
        resolved.append(control)
    # Scalar legacy view labels describe only the last value. For a combination,
    # derive the visible summary from the same selections used by the controls.
    status_values = context.get("status_filter_values", [])
    if len(status_values) > 1 or any(len(control.get("values", [])) > 1 for control in resolved):
        labels = []
        for control in resolved:
            if control["type"] == "select":
                choices = dict(control["choices"])
                value = ", ".join(str(choices[item]) for item in control["values"])
            else:
                value = control["value"]
            if value:
                labels.append(f"{control['label']}: {value}")
        status_choices = dict(context.get("status_filter_choices", []))
        statuses = [str(status_choices[item]) for item in status_values if item in status_choices]
        if statuses:
            labels.append(f"{gettext('Status')}: {', '.join(statuses)}")
        context["active_filter"] = " · ".join(labels)
    return resolved


@register.simple_tag
def filter_controls_active(controls):
    return any(control["value"] for control in controls)


@register.simple_tag(takes_context=True)
def filter_option_selected(context, name, value, fallback=False):
    from core.list_filters import filter_values

    request = context.get("request")
    if request is None or name not in request.GET:
        return fallback
    return str(value) in filter_values(request.GET, name)


@register.simple_tag(takes_context=True)
def querystring_without_value(context, parameter, value):
    """Remove one selected alternative, preserving the rest and resetting paging."""
    request = context.get("request")
    if request is None:
        return ""
    query = request.GET.copy()
    from core.list_filters import filter_values

    query.setlist(parameter, [v for v in filter_values(query, parameter) if v != str(value)] or [""])
    for key in list(query):
        if key.startswith("page") or key.endswith("_page") or key == "groups":
            query.pop(key, None)
    return f"?{query.urlencode()}"


@register.simple_tag(takes_context=True)
def querystring_without(context, *parameters: str) -> str:
    """Current query string without the given parameters, resetting pagination."""
    request = context.get("request")
    if request is None:
        return ""
    query = request.GET.copy()
    stale = [key for key in query if key in parameters or key.startswith("page")]
    for key in stale:
        query.pop(key, None)
    encoded = query.urlencode()
    return f"?{encoded}" if encoded else request.path


@register.simple_tag(takes_context=True)
def sort_header(context, key: str, label, css_class: str = ""):
    """Render a sortable `<th>`: toggles `sort=key`/`sort=-key`, drops `page`, keeps other params."""
    request = context.get("request")
    if request is None:
        return format_html('<th scope="col">{}</th>', label)
    current = request.GET.get("sort", "")
    if current == key:
        next_sort, direction = f"-{key}", "ascending"
    elif current == f"-{key}":
        next_sort, direction = key, "descending"
    else:
        next_sort, direction = key, None
    query = request.GET.copy()
    query["sort"] = next_sort
    for stale in [name for name in query if name.startswith("page")]:
        query.pop(stale, None)
    link = format_html('<a class="ui-sort-link" href="?{}">{}</a>', query.urlencode(), label)
    if css_class and direction:
        return format_html('<th scope="col" class="{}" aria-sort="{}">{}</th>', css_class, direction, link)
    if css_class:
        return format_html('<th scope="col" class="{}">{}</th>', css_class, link)
    if direction:
        return format_html('<th scope="col" aria-sort="{}">{}</th>', direction, link)
    return format_html('<th scope="col">{}</th>', link)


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
                item["label"] = f"{str(label_prefix).strip()} {dynamic_label}".lstrip()
            elif skip_if_missing:
                continue
        url_name = item.pop("url_name", "")
        url_arg_sources = item.pop("url_arg_sources", ())
        url_query = item.pop("url_query", "")
        url_query_sources = item.pop("url_query_sources", ())
        if url_name:
            args = [_context_value(context, path) for path in url_arg_sources]
            if any(value in (None, "") for value in args):
                if skip_if_missing:
                    continue
            else:
                query = url_query
                extra_params = []
                for param, path in url_query_sources:
                    value = _context_value(context, path)
                    if value not in (None, ""):
                        extra_params.append((param, str(value)))
                if extra_params:
                    sep = "&" if "?" in query else "?"
                    query = f"{query}{sep}{urlencode(extra_params)}"
                try:
                    item["url"] = f"{reverse(url_name, args=args)}{query}"
                except NoReverseMatch:
                    if skip_if_missing:
                        continue
        request = context.get("request")
        availability = getattr(request, "module_availability", None)
        if availability is not None and item.get("url") and not availability.url_enabled(item["url"]):
            item.pop("url")
        # A context parent named like the crumb after it (a plan sharing its cycle's code) only repeats it
        # when it links nowhere else: unlinked, or to the same page.
        if (
            breadcrumbs
            and breadcrumbs[-1].pop("_context", False)
            and str(breadcrumbs[-1]["label"]) == str(item["label"])
            and (
                "url" not in breadcrumbs[-1]
                or urlsplit(breadcrumbs[-1]["url"]).path
                == urlsplit(item.get("url") or (request.path if item.get("current") and request else "")).path
            )
        ):
            breadcrumbs.pop()
        if skip_if_missing:
            item["_context"] = True
        breadcrumbs.append(item)
    if breadcrumbs:
        breadcrumbs[-1].pop("_context", None)
    request = context.get("request")
    if (ancestors := context.get("breadcrumb_ancestors")) and breadcrumbs:
        availability = getattr(request, "module_availability", None)
        injected = []
        for source in ancestors:
            item = dict(source)
            if item.get("url"):
                item["url"] = scope_url(request, item["url"])
                if availability is not None and not availability.url_enabled(item["url"]):
                    item.pop("url")
            injected.append(item)
        breadcrumbs[-1:-1] = injected
    return {"breadcrumbs": breadcrumbs, "request": request}


@register.filter
def money(value) -> str:
    from core.localization import format_money

    return format_money(value)


@register.filter
def breakable_money(value) -> str:
    """Allow the currency symbol to wrap without breaking the monetary number."""
    parts = money(value).split("\u00a0", 1)
    if len(parts) == 1:
        return parts[0]
    return format_html("{}\u00a0<wbr>{}", *parts)


@register.filter
def money_in(value, currency) -> str:
    from core.localization import format_money

    return format_money(value, currency)


@register.filter
def entry_amount(entry) -> str:
    """A ledger amount as it moves the balance: a reversal reads as the negative it is."""
    from core.localization import format_money
    from governance.models import FinancialEntryType

    return format_money(-entry.amount if entry.entry_type == FinancialEntryType.REVERSAL else entry.amount)


@register.filter
def break_after_slash(value) -> str:
    """Let reference numbers such as process codes wrap only after their "/" separators."""
    if not value:
        return ""
    return format_html_join(format_html("{}/<wbr>", ""), "{}", ((part,) for part in str(value).split("/")))


@register.filter
def lowerfirst(value) -> str:
    """A title used mid-sentence ("Add …"): lowercase its first letter, unless it opens an acronym (SWOT)."""
    text = str(value)
    return text if text[1:2].isupper() else text[:1].lower() + text[1:]


@register.filter
def localized_number(value) -> str:
    from core.localization import format_number

    return format_number(value)


@register.filter
def quantity_in(value, unit) -> str:
    from core.localization import format_quantity

    return format_quantity(value, unit)


@register.filter
def localized_date(value) -> str:
    if value in (None, ""):
        return "—"
    if isinstance(value, str):
        value = (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            if "T" in value or " " in value
            else date.fromisoformat(value)
        )
    if isinstance(value, datetime) and timezone.is_aware(value):
        value = timezone.localtime(value)
    return date_format(value, "SHORT_DATETIME_FORMAT" if isinstance(value, datetime) else "SHORT_DATE_FORMAT")


@register.filter
def day_heading(value) -> str:
    """The day a moment belongs to, as a list heading: Today, Yesterday or its date."""
    if not isinstance(value, datetime):
        return ""
    day = timezone.localtime(value).date()
    today = timezone.localdate()
    if day == today:
        return gettext("Today")
    if (today - day).days == 1:
        return gettext("Yesterday")
    return date_format(day, "DATE_FORMAT")


@register.filter
def ago(value, older: str = "date") -> str:
    """Within a day, how long ago ("5 minutes ago"); before that its date, or its time under a day heading."""
    from django.utils.timesince import timesince

    if not isinstance(value, datetime):
        return ""
    moment = timezone.localtime(value)
    elapsed = timezone.now() - value
    if elapsed.total_seconds() < 60:
        return gettext("Just now")
    if elapsed.days < 1:
        return gettext("{time} ago").format(time=timesince(value, depth=1))
    return date_format(moment, "TIME_FORMAT" if older == "time" else "SHORT_DATE_FORMAT")


@register.filter
def record_code(value) -> str:
    """A record's code in the monospaced face; page translators leave it untouched. Empty stays empty."""
    if value in (None, ""):
        return ""
    return format_html('<span class="record-code" translate="no">{}</span>', value)


@register.filter
def due_hint(value) -> str:
    """How far an open deadline is from today, beside its date: overdue, due within a week, or nothing."""
    from django.utils.translation import ngettext

    if isinstance(value, datetime):
        value = timezone.localtime(value).date()
    if not isinstance(value, date):
        return ""
    days = (value - timezone.localdate()).days
    if days < 0:
        text, tone = (
            ngettext("%(count)s day overdue", "%(count)s days overdue", -days) % {"count": -days},
            "overdue",
        )
    elif days == 0:
        text, tone = gettext("Due today"), "soon"
    elif days == 1:
        text, tone = gettext("Due tomorrow"), "soon"
    elif days <= 7:
        text, tone = (
            ngettext("Due in %(count)s day", "Due in %(count)s days", days) % {"count": days},
            "upcoming",
        )
    else:
        return ""
    return format_html('<span class="due-hint is-{}">{}</span>', tone, text)


@register.filter
def pretty_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


@register.filter
def initials(value) -> str:
    return "".join(word[0] for word in str(value or "").split()[:2]).upper()


_STATUS_CLASS_EXACT = {
    "CRITICAL": "danger",
    "HIGH": "warning",
    "MEDIUM": "info",
    "LOW": "success",
    "OFF_TRACK": "danger",
    # A notification asking for action stands out from the informative ones.
    "ACTION": "info",
    "SUBMITTED": "warning",
    "REQUESTED": "warning",
    "SENT": "success",
}


@register.filter
def status_class(value: str) -> str:
    value = str(value or "").upper()
    if value in _STATUS_CLASS_EXACT:
        return _STATUS_CLASS_EXACT[value]
    if value in {"VALIDATING", "PROCESSING", "RUNNING", "IN_PROGRESS"}:
        return "info"
    if any(
        word in value
        for word in [
            "URGENT",
            "EXPIRED",
            "BLOCKED",
            "DEAD",
            "INVALID",
            "ERROR",
            "CRITICAL",
            "MISSED",
            "FAILED",
            "REJECTED",
            "REVOKED",
            "NONCOMPLIANT",
            "NONCONFORMING",
        ]
    ):
        return "danger"
    if any(
        word in value
        for word in [
            "START",
            "REVIEW",
            "SUSPENDED",
            "WARNING",
            "PENDING",
            "RETRY",
            "AT_RISK",
            "ASSESSED",
            "PARTIAL",
            "RETURNED",
        ]
    ):
        return "warning"
    if any(
        word in value
        for word in [
            "PUBLISHED",
            "SYNCED",
            "COMPLETED",
            "SUCCEEDED",
            "READY",
            "VALID",
            "ON_TRACK",
            "APPROVED",
            "ACHIEVED",
            "IMPLEMENTED",
            "COMPLIANT",
            "MET",
            "SUCCESS",
            "CONFORMS",
        ]
    ):
        return "success"
    return "secondary"


@register.simple_tag
def can_view_ppm(user, project=None):
    from work.permissions import can_view_ppm as _can_view_ppm

    return _can_view_ppm(user, project)


@register.simple_tag
def planning_relations(item, user):
    from governance.models import PlanningAction, PlanningAnnex, PlanningNeed, PlanningRisk
    from governance.services.planning_access import scoped_planning_cycles
    from governance.services.planning_workspace import cycle_url, visible
    from work.models import Project

    if item is None:
        return []
    label = item._meta.model_name
    relations = {
        "service": "services",
        "product": "products",
        "application": "applications",
        "configurationitem": "configuration_items",
        "itprocess": "processes",
        "contract": "contracts",
        "governancerisk": "governance_risks",
    }
    cycles = scoped_planning_cycles(user)
    actions = PlanningAction.objects.filter(plan_revision__plan__cycle__in=cycles).select_related(
        "plan_revision__plan__cycle"
    )
    if isinstance(item, Project):
        actions = actions.filter(project_links__project=item)
    elif label in relations:
        condition = Q(**{relations[label]: item})
        if label == "governancerisk":
            condition |= Q(plan_risks__linked_risk=item)
            condition |= Q(plan_risks__updates__linked_risk=item)
        actions = actions.filter(condition)
    else:
        return []
    result = []
    for action in actions.distinct():
        cycle = action.plan_revision.plan.cycle
        # A restricted annex must not be exposed through its action.
        if visible(PlanningAction.objects.filter(pk=action.pk), user, cycle).exists() and (
            not action.annex_id
            or visible(PlanningAnnex.objects.filter(pk=action.annex_id), user, cycle).exists()
        ):
            result.append(
                {
                    "title": str(action),
                    "context": gettext("{value0} · revision {value1}").format(
                        value0=f"{action.plan_revision.plan.code}", value1=f"{action.plan_revision.revision}"
                    ),
                    "url": cycle_url(
                        action.plan_revision.plan.cycle,
                        "plan",
                        revision=action.plan_revision,
                        section="actions",
                    )
                    + "#item-"
                    + str(action.pk),
                }
            )
    if label in {"service", "product", "application", "configurationitem", "itprocess", "contract"}:
        needs = PlanningNeed.objects.filter(
            campaign__foundation__cycle__in=cycles, **{relations[label]: item}
        ).select_related("campaign__foundation__cycle")
        for need in needs.distinct():
            if visible(
                PlanningNeed.objects.filter(pk=need.pk), user, need.campaign.foundation.cycle
            ).exists():
                result.append(
                    {
                        "title": str(need),
                        "context": gettext("Need") + " · " + need.campaign.foundation.cycle.code,
                        "url": cycle_url(
                            need.campaign.foundation.cycle, "needs", foundation=need.campaign.foundation
                        )
                        + "#need-"
                        + str(need.pk),
                    }
                )
    if label == "governancerisk":
        for risk in PlanningRisk.objects.filter(
            linked_risk=item, plan_revision__plan__cycle__in=cycles
        ).select_related("plan_revision__plan__cycle"):
            if visible(PlanningRisk.objects.filter(pk=risk.pk), user, risk.plan_revision.plan.cycle).exists():
                result.append(
                    {
                        "title": risk.title,
                        "context": " · ".join(
                            (
                                gettext("Risk of plan ·").rstrip(" ·"),
                                gettext("{value0} · revision {value1}").format(
                                    value0=risk.plan_revision.plan.code,
                                    value1=risk.plan_revision.revision,
                                ),
                                risk.plan_revision.get_state_display(),
                            )
                        ),
                        "url": cycle_url(
                            risk.plan_revision.plan.cycle,
                            "plan",
                            revision=risk.plan_revision,
                            section="resources",
                        )
                        + "#item-"
                        + str(risk.pk),
                    }
                )
    return result


def _portfolio_reference_payload(record):
    kind = {
        "product": "product",
        "application": "application",
        "configurationitem": "configuration-item",
        "service": "service",
        "itprocess": "process",
        "contract": "contract",
    }.get(record._meta.model_name)
    if kind is None:
        return None
    return {"label": str(record), "url": reverse(f"management:{kind}-detail", args=[record.pk])}


@register.simple_tag(takes_context=True)
def portfolio_reference(context, record):
    from core.permissions import authorized_queryset

    if record is None:
        return None
    request = context.get("request")
    if request is None:
        return None
    cache = getattr(request, "_portfolio_ref_cache", None)
    if cache is None:
        cache = {}
        request._portfolio_ref_cache = cache
    key = (record._meta.model_name, record.pk)
    if key in cache:
        return cache[key]
    if not authorized_queryset(type(record).objects.filter(pk=record.pk), request.user).exists():
        cache[key] = None
        return None
    payload = _portfolio_reference_payload(record)
    cache[key] = payload
    return payload


@register.simple_tag(takes_context=True)
def audit_portfolio_reference(context, event):
    from governance.services.portfolio import resolve_portfolio_record

    return portfolio_reference(context, resolve_portfolio_record(event.object_type, event.object_id))


@register.simple_tag(takes_context=True)
def portfolio_relations(context, record):
    from core.permissions import authorized_queryset

    request = context.get("request")
    if record is None or request is None:
        return []
    groups = []
    for name, label in (
        ("products", gettext("Products")),
        ("applications", gettext("Applications")),
        ("configuration_items", gettext("Configuration items")),
    ):
        if hasattr(record, name):
            records = authorized_queryset(getattr(record, name).all(), request.user)
            references = [reference for item in records if (reference := _portfolio_reference_payload(item))]
            # An empty group would be a card saying only that nothing is linked.
            if references:
                groups.append({"label": label, "records": references})
    return groups


@register.filter
def snapshot_label(value, kind):
    from governance.snapshot_choices import snapshot_choice_label

    return snapshot_choice_label(value, kind)


@register.filter
def payload_label(value, key):
    """A published payload value (a code, or an older label) in the reader's language."""
    from governance.snapshot_choices import payload_label as label

    return label(key, value)


@register.filter
def snapshot_status(value, resource_type):
    return snapshot_label(value, "SupplierStatus" if resource_type == "SUPPLIER" else "ContractStatus")


@register.filter
def audit_action(value):
    """Words for an audit event's action; given the event, its metadata adds an outcome."""
    from governance.services.audit_presentation import action_label, event_action_label

    if hasattr(value, "action"):
        return event_action_label(value)
    return action_label(value)


@register.filter
def audit_source(code):
    from governance.services.audit_presentation import source_label

    return source_label(code)


@register.filter
def audit_object(object_type):
    from governance.services.audit_presentation import object_label

    return object_label(object_type)


@register.inclusion_tag("management/_audit_history_link.html", takes_context=True)
def audit_history_link(context, record, *related):
    """A link to the audit trail of ``record``, and of the records in each ``related`` list (its
    responses, documents...), for users who may read the audit trail."""
    from core.navigation import can_read_navigation

    request = context.get("request")
    if not (request and record is not None and can_read_navigation(request.user, "audit")):
        return {"request": request, "url": ""}
    ids = [str(record.pk), *(str(item.pk) for items in related for item in items)]
    query = [("object", value) for value in ids]
    query.append(("type", record._meta.label_lower))
    return {"request": request, "url": f"{reverse('management:audit-list')}?{urlencode(query)}"}


@register.inclusion_tag("management/_record_discussion.html", takes_context=True)
def record_discussion(context, kind, record):
    """Comments and the follow toggle of a risk, contract, decision or finding (work.discussion)."""
    from work.discussion import can_comment, can_follow, route
    from work.forms import CommentForm
    from work.models import RecordComment, RecordFollower

    request = context["request"]
    return {
        "request": request,
        "csrf_token": context.get("csrf_token"),
        "comments": RecordComment.objects.filter(kind=kind, record_id=record.pk).select_related("author"),
        "following": RecordFollower.objects.filter(
            kind=kind, record_id=record.pk, user=request.user
        ).exists(),
        "can_follow": can_follow(request.user, kind, record),
        "can_comment": can_comment(request.user, kind, record),
        "comment_form": CommentForm(),
        "comment_url": reverse(route(kind, "comment"), args=[record.pk]),
        "follow_url": reverse(route(kind, "follow"), args=[record.pk]),
    }


@register.simple_tag
def organization_profile():
    """The organization settings for the public header and footer; None when unavailable."""
    from core.localization import organization_settings

    try:
        return organization_settings()
    except DatabaseError:
        return None
