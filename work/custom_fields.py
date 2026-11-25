"""Custom task fields: defined by the task's project and its template, values in Task.custom_values."""

from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

MAX_TEXT = 500
MAX_NUMBER = Decimal("1e15")


def definitions(project, template=None, *, active=True):
    """The project's fields followed by the template's; a key both define is an error."""
    every = [
        item
        for owner in (project, template)
        if owner is not None and owner.pk is not None
        for item in owner.task_fields.all()
    ]
    # TaskFieldDefinition.clean keeps existing tasks clash-free; this guards new pairings.
    if clashes := sorted(key for key, count in Counter(item.key for item in every).items() if count > 1):
        raise ValidationError(
            gettext("The project and the task template both define the fields: %(fields)s.")
            % {"fields": ", ".join(clashes)}
        )
    return [item for item in every if item.active] if active else every


def _value(definition, raw):
    """The stored JSON value of one field, or None when empty."""
    if raw in (None, "", []):
        return None
    kind = definition.field_type
    if kind == "TEXT":
        text = str(raw).strip()
        if len(text) > MAX_TEXT:
            raise ValidationError(gettext("%(field)s is too long.") % {"field": definition.label})
        return text or None
    if kind == "NUMBER":
        try:
            number = Decimal(str(raw))
        except InvalidOperation as exc:
            raise ValidationError(
                gettext("%(field)s must be a number.") % {"field": definition.label}
            ) from exc
        if not number.is_finite() or abs(number) > MAX_NUMBER:
            raise ValidationError(gettext("%(field)s must be a number.") % {"field": definition.label})
        return int(number) if number == number.to_integral_value() else float(number)
    if kind == "DATE":
        try:
            if isinstance(raw, datetime):
                return raw.date().isoformat()
            return (raw if isinstance(raw, date) else date.fromisoformat(str(raw))).isoformat()
        except ValueError as exc:
            raise ValidationError(gettext("%(field)s must be a date.") % {"field": definition.label}) from exc
    if kind == "CHOICE":
        if str(raw) not in definition.option_list:
            raise ValidationError(
                gettext("Select a valid option for %(field)s.") % {"field": definition.label}
            )
        return str(raw)
    # LABELS: a list of short tags, from a list or a comma-separated text.
    labels = raw if isinstance(raw, list) else str(raw).split(",")
    labels = sorted({str(label).strip()[:40] for label in labels if str(label).strip()})
    return labels or None


def clean_custom_values(project, values, *, template=None, current=None, enforce_required=True):
    """Validate submitted values against the project's and template's definitions; return what to store.

    Values of deactivated fields already stored are kept; unknown keys are rejected."""
    if values is None:
        values = {}
    if not isinstance(values, Mapping):
        raise ValidationError(gettext("Custom fields must be an object."))
    values = dict(values)
    if project is None and template is None:
        if values:
            raise ValidationError(gettext("Custom fields require a project or a task template."))
        return {}
    every = {item.key: item for item in definitions(project, template, active=False)}
    unknown = set(values) - set(every)
    if unknown:
        raise ValidationError(
            gettext("Unknown custom fields: %(fields)s.") % {"fields": ", ".join(sorted(unknown))}
        )
    result = {key: value for key, value in (current or {}).items() if key in every and not every[key].active}
    for key, definition in every.items():
        if not definition.active:
            continue
        value = _value(definition, values.get(key))
        if value is None:
            if definition.required and enforce_required:
                raise ValidationError(gettext("%(field)s is required.") % {"field": definition.label})
            continue
        result[key] = value
    return result


def clean_presets(values, template):
    """Preset values of a routine or flow step: checked against its template, required ones left to
    the executor of each generated task."""
    if template is None and values in (None, {}):
        return values
    return clean_custom_values(None, values, template=template, enforce_required=False)


def missing_required(task):
    """Labels of the active required fields the task still lacks (they block its completion).

    A clash between the project's and the template's fields raises: it blocks completion too."""
    every = definitions(task.project, task.template)
    values = task.custom_values or {}
    return [item.label for item in every if item.required and values.get(item.key) in (None, "", [])]
