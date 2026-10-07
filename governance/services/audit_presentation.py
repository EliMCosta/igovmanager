"""Readable labels and before/after differences for audit events."""

from __future__ import annotations

import json
import re

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import NoReverseMatch, reverse
from django.utils.translation import pgettext_lazy

# Whole codes whose last word alone would mislead.
ACTION_LABELS = {
    "AUTH_LOGIN": pgettext_lazy("audit action", "Signed in"),
    "LOGIN": pgettext_lazy("audit action", "Signed in"),
    "AUTH_LOGOUT": pgettext_lazy("audit action", "Signed out"),
    "LOGOUT": pgettext_lazy("audit action", "Signed out"),
    "AUTH_LOGIN_FAILED": pgettext_lazy("audit action", "Sign-in failed"),
    "ARTIFACT_INTEGRITY_FAILED": pgettext_lazy("audit action", "Integrity check failed"),
    "COMPLIANCE_CAMPAIGN_CLOSED_WITH_OPEN_ITEMS": pgettext_lazy("audit action", "Closed with open items"),
    "EXTERNAL_EXECUTION_WITHOUT_PLANNING": pgettext_lazy("audit action", "Executed without planning"),
}

# The last word of a code (PLANNING_NEEDS_CLOSE, settings.user.created...) names what happened;
# the event's object type says to what.
_CREATED = pgettext_lazy("audit action", "Created")
_UPDATED = pgettext_lazy("audit action", "Updated")
_SAVED = pgettext_lazy("audit action", "Saved")
_REMOVED = pgettext_lazy("audit action", "Removed")
_APPROVED = pgettext_lazy("audit action", "Approved")
_CLOSED = pgettext_lazy("audit action", "Closed")
_ACTIVATED = pgettext_lazy("audit action", "Activated")
_DEACTIVATED = pgettext_lazy("audit action", "Deactivated")
_REVISED = pgettext_lazy("audit action", "Revised")
VERB_LABELS = {
    "CREATE": _CREATED,
    "CREATED": _CREATED,
    "INITIALIZE": _CREATED,
    "REGISTER": _CREATED,
    "UPDATE": _UPDATED,
    "UPDATED": _UPDATED,
    "SAVE": _SAVED,
    "SAVED": _SAVED,
    "DELETE": _REMOVED,
    "DELETED": _REMOVED,
    "REMOVED": _REMOVED,
    "APPROVE": _APPROVED,
    "APPROVED": _APPROVED,
    "SUBMIT": pgettext_lazy("audit action", "Submitted"),
    "VALIDATE": pgettext_lazy("audit action", "Validated"),
    "VERIFIED": pgettext_lazy("audit action", "Verified"),
    "CONFIRMED": pgettext_lazy("audit action", "Confirmed"),
    "ACCEPTED": pgettext_lazy("audit action", "Accepted"),
    "OPEN": pgettext_lazy("audit action", "Opened"),
    "CLOSE": _CLOSED,
    "CLOSED": _CLOSED,
    "COMPLETED": pgettext_lazy("audit action", "Completed"),
    "CANCELLED": pgettext_lazy("audit action", "Cancelled"),
    "REVISE": _REVISED,
    "REPLANNED": _REVISED,
    "CONSOLIDATE": pgettext_lazy("audit action", "Consolidated"),
    "CARRY": pgettext_lazy("audit action", "Carried over"),
    "SCORE": pgettext_lazy("audit action", "Scored"),
    "ASSESSED": pgettext_lazy("audit action", "Assessed"),
    "STARTED": pgettext_lazy("audit action", "Started"),
    "SCHEDULED": pgettext_lazy("audit action", "Scheduled"),
    "PUBLISH": pgettext_lazy("audit action", "Published"),
    "ARCHIVED": pgettext_lazy("audit action", "Archived"),
    "RETIRED": pgettext_lazy("audit action", "Retired"),
    "SUPERSEDED": pgettext_lazy("audit action", "Superseded"),
    "ACTIVATE": _ACTIVATED,
    "ACTIVATED": _ACTIVATED,
    "DEACTIVATE": _DEACTIVATED,
    "DEACTIVATED": _DEACTIVATED,
    "VACATED": pgettext_lazy("audit action", "Vacated"),
    "CLONED": pgettext_lazy("audit action", "Duplicated"),
    "LINKED": pgettext_lazy("audit action", "Linked"),
    "RECONCILED": pgettext_lazy("audit action", "Reconciled"),
    "APPLIED": pgettext_lazy("audit action", "Applied"),
    "CONFIGURED": pgettext_lazy("audit action", "Configured"),
    "ENROLLED": pgettext_lazy("audit action", "Enrolled"),
    "RESET": pgettext_lazy("audit action", "Reset"),
    "IMPORTED": pgettext_lazy("audit action", "Imported"),
    "UPLOAD": pgettext_lazy("audit action", "File attached"),
    "DOWNLOAD": pgettext_lazy("audit action", "Downloaded"),
    "EXPORT": pgettext_lazy("audit action", "Exported"),
    "DEPLOY": pgettext_lazy("audit action", "Deployed"),
    "ROLLBACK": pgettext_lazy("audit action", "Rolled back"),
    "RETRY": pgettext_lazy("audit action", "Retried"),
    "CONTRACTED": pgettext_lazy("audit action", "Contracted"),
}


def action_label(action: str) -> str:
    """Turn a stored action code (e.g. WORKFLOW_APPROVE) into words for people."""
    if not action:
        return ""
    code = action.upper()
    if code in ACTION_LABELS:
        return str(ACTION_LABELS[code])
    verb = re.split(r"[_.]", code)[-1]
    if verb in VERB_LABELS:
        return str(VERB_LABELS[verb])
    words = code.removeprefix("WORKFLOW_").replace("_", " ").replace(".", " ").strip().lower()
    return words[:1].upper() + words[1:]


def object_model(object_type: str):
    try:
        return apps.get_model(object_type)
    except (LookupError, ValueError):
        return None


def object_label(object_type: str) -> str:
    model = object_model(object_type)
    return str(model._meta.verbose_name).capitalize() if model else object_type


# Detail pages of the records people usually trace from an audit event.
RECORD_ROUTES = {
    "auth.user": "management:user-detail",
    "compliance.compliancefinding": "compliance:finding-detail",
    "compliance.complianceprogram": "compliance:program-detail",
    "governance.contract": "management:contract-detail",
    "governance.governancerisk": "management:risk-detail",
    "governance.planningcycle": "management:planning-cycle-detail",
    "governance.service": "management:service-detail",
    "governance.supplier": "management:supplier-detail",
    "work.project": "management:project-detail",
    "work.task": "management:task-detail",
}


def record_url(event) -> str:
    """The audited record's page while it exists; its own page still decides who may open it."""
    route, model = RECORD_ROUTES.get(event.object_type), object_model(event.object_type)
    if not route or not event.object_id or model is None:
        return ""
    try:
        if not model._default_manager.filter(pk=event.object_id).exists():
            return ""
        return reverse(route, args=[event.object_id])
    except (ValueError, ValidationError, NoReverseMatch):
        return ""


def _display(value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def metadata_rows(metadata) -> list[tuple[str, str]]:
    """Event metadata as sorted ``(key, display value)`` rows; nested values render as JSON."""
    if not isinstance(metadata, dict):
        return []
    return [
        (str(key), _display(value)) for key, value in sorted(metadata.items(), key=lambda item: str(item[0]))
    ]


def _field(model, name: str):
    if model is not None:
        for field in model._meta.get_fields():
            if name in {field.name, getattr(field, "attname", None)} and hasattr(field, "verbose_name"):
                return field
    return None


def field_label(model, name: str) -> str:
    field = _field(model, name)
    return str(field.verbose_name).capitalize() if field else name.replace("_", " ").capitalize()


def _record_label(record) -> str:
    from core.forms import person_label

    return person_label(record) if isinstance(record, get_user_model()) else str(record)


def _field_display(field, value) -> str:
    """A stored audit value as the record's page shows it: linked record, choice label, local date."""
    from core.localization import display_value, format_date

    if field is None or value is None or value == "":
        return _display(value)
    try:
        if field.is_relation and field.related_model is not None:
            ids = value if isinstance(value, list) else [value]
            records = {
                str(record.pk): _record_label(record)
                for record in field.related_model._default_manager.filter(pk__in=ids)
            }
            # A record deleted since keeps its stored identifier.
            return ", ".join(records.get(str(item), str(item)) for item in ids)
        if isinstance(field, models.DateTimeField):
            return format_date(value)
        return _display(display_value(field, field.to_python(value)))
    except (ValueError, TypeError, ValidationError):
        return _display(value)


def event_changes(event) -> list[dict]:
    """One row per field that appears in the event's before or after state."""
    before, after = event.before or {}, event.after or {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    model = object_model(event.object_type)
    rows = []
    for name in sorted(set(before) | set(after)):
        field = _field(model, name)
        rows.append(
            {
                "field": field_label(model, name),
                "before": _field_display(field, before.get(name)),
                "after": _field_display(field, after.get(name)),
                "changed": before.get(name) != after.get(name),
            }
        )
    return rows


# Portfolio records have their own authorized reference (audit_portfolio_reference).
_PORTFOLIO_TYPES = {
    "governance.service",
    "governance.product",
    "governance.application",
    "governance.configurationitem",
}


def object_names(events) -> dict[tuple[str, str], str]:
    """The name of each event's record that still exists, one query per record type."""
    ids: dict[str, set[str]] = {}
    for event in events:
        if event.object_id and event.object_type not in _PORTFOLIO_TYPES:
            ids.setdefault(event.object_type, set()).add(event.object_id)
    names = {}
    for object_type, pks in ids.items():
        model = object_model(object_type)
        if model is None:
            continue
        try:
            # ponytail: str() may read a related row per record; fine for one page of events.
            for record in model._default_manager.filter(pk__in=pks):
                names[(object_type, str(record.pk))] = _record_label(record)
        except (ValueError, TypeError, ValidationError):
            continue
    return names
