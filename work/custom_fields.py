"""Project-defined task fields: definitions live per project, values in Task.custom_values."""

from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

MAX_TEXT = 500


def definitions(project, *, active=True):
    if project is None or project.pk is None:
        return []
    queryset = project.task_fields.all()
    return [item for item in queryset if item.active] if active else list(queryset)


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
        if not number.is_finite():
            raise ValidationError(gettext("%(field)s must be a number.") % {"field": definition.label})
        return int(number) if number == number.to_integral_value() else float(number)
    if kind == "DATE":
        try:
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


def clean_custom_values(project, values, *, current=None, enforce_required=True):
    """Validate submitted values against the project's definitions and return what to store.

    Values of deactivated fields already stored are kept; unknown keys are rejected."""
    values = dict(values or {})
    if project is None:
        if values:
            raise ValidationError(gettext("Custom fields require a project."))
        return {}
    every = {item.key: item for item in definitions(project, active=False)}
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
