"""Readable labels and before/after differences for audit events."""

from __future__ import annotations

import json

from django.apps import apps
from django.utils.translation import gettext, gettext_lazy

VERB_LABELS = {
    "CREATE": gettext_lazy("Created"),
    "CREATED": gettext_lazy("Created"),
    "UPDATE": gettext_lazy("Updated"),
    "UPDATED": gettext_lazy("Updated"),
    "DELETE": gettext_lazy("Deleted"),
    "DELETED": gettext_lazy("Deleted"),
    "LOGIN": gettext_lazy("Signed in"),
    "LOGOUT": gettext_lazy("Signed out"),
}


def action_label(action: str) -> str:
    """Turn a stored action code (e.g. WORKFLOW_APPROVE) into words for people."""
    if not action:
        return ""
    if action in VERB_LABELS:
        return str(VERB_LABELS[action])
    workflow = action.startswith("WORKFLOW_")
    words = action.removeprefix("WORKFLOW_").replace("_", " ").strip().lower()
    words = words[:1].upper() + words[1:]
    return gettext("Workflow: {value0}").format(value0=words) if workflow else words


def object_model(object_type: str):
    try:
        return apps.get_model(object_type)
    except (LookupError, ValueError):
        return None


def object_label(object_type: str) -> str:
    model = object_model(object_type)
    return str(model._meta.verbose_name).capitalize() if model else object_type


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


def field_label(model, name: str) -> str:
    if model is not None:
        for field in model._meta.get_fields():
            if name in {field.name, getattr(field, "attname", None)} and hasattr(field, "verbose_name"):
                return str(field.verbose_name).capitalize()
    return name.replace("_", " ").capitalize()


def event_changes(event) -> list[dict]:
    """One row per field that appears in the event's before or after state."""
    before, after = event.before or {}, event.after or {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    model = object_model(event.object_type)
    return [
        {
            "field": field_label(model, name),
            "before": _display(before.get(name)),
            "after": _display(after.get(name)),
            "changed": before.get(name) != after.get(name),
        }
        for name in sorted(set(before) | set(after))
    ]
