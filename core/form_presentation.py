"""Presentation of bound Django fields, independent of their validation and data."""

import json
import re

from django import forms
from django.utils.translation import gettext_lazy as _

FIELD_SIZES = {"compact", "medium", "standard", "wide", "full"}


def field_presentation(field):
    """How a bound field is shown; ``required_when`` lists what makes it mandatory (tokens as in app.js).

    Tokens, space separated and any one enough: ``name=value``, ``name`` (set) and ``name~`` (changed).
    """
    widget = field.field.widget
    input_type = getattr(widget, "input_type", "")
    if isinstance(widget, (forms.Textarea, forms.FileInput, forms.URLInput, forms.SelectMultiple)) or getattr(
        widget, "use_fieldset", False
    ):
        size = "full"
    elif isinstance(field.field, forms.DateTimeField) or input_type == "datetime-local":
        size = "medium"
    elif isinstance(
        field.field, (forms.DateField, forms.TimeField, forms.IntegerField, forms.DecimalField)
    ) or input_type in {"date", "time", "month", "number"}:
        size = "compact"
    elif isinstance(widget, forms.TextInput) and getattr(field.field, "max_length", None):
        size = "medium" if field.field.max_length <= 64 else "full"
    else:
        size = "standard"
    options = getattr(field.form, "field_presentation", {}).get(field.name, {})
    size = options.get("size", size)
    guidance = options.get("guidance", "inline")
    if size not in FIELD_SIZES or guidance not in {"inline", "disclosure", "none"}:
        raise ValueError(f"Invalid field presentation: {type(field.form).__name__}.{field.name}")
    description = getattr(field.field, "description", "")
    if guidance == "none" or description == field.help_text:
        description = ""
    # Prefixed like the rendered controls, so the page script finds them by name.
    rule = options.get("required_when", "")
    required_when = re.sub(r"(^|\s)([^\s=~]+)", lambda m: m[1] + field.form.add_prefix(m[2]), rule)
    # A refused form reloads with the posted values; "changed" still means changed from the record.
    required_initial = (
        json.dumps(
            {
                field.form.add_prefix(name): _initial_value(field.form[name])
                for name in re.findall(r"(?:^|\s)([^\s=~]+)~", rule)
                if name in field.form.fields
            }
        )
        if field.form.is_bound and "~" in rule
        else ""
    )
    return {
        "size": size,
        "guidance": guidance,
        "description": description,
        "required_when": required_when,
        "required_initial": required_initial,
    }


def _initial_value(field):
    """The value app.js reads from ``field`` rendered unbound: the baseline of a "changed" rule."""
    value = field.field.prepare_value(field.initial)
    if isinstance(field.field.widget, forms.CheckboxInput):
        return "on" if value else ""
    value = field.field.widget.format_value(value)
    if isinstance(value, list):
        value = value[0] if value else ""
    return "" if value is None else str(value).replace("\r\n", "\n")


def field_describedby(field):
    references = field.field.widget.attrs.get("aria-describedby", field.aria_describedby or "").split()
    if field_presentation(field)["description"]:
        references.append(f"{field.auto_id}_description")
    if getattr(field.field.widget, "input_type", "") == "file" and field.data and field.form.errors:
        references.append(f"{field.auto_id}_reattach")
    return " ".join(dict.fromkeys(references))


def _has_value(field):
    value = field.value()
    if isinstance(field.field.widget, forms.CheckboxInput):
        return bool(value)
    return value not in field.field.empty_values


def form_layout(form, supplied_sections=None):
    """Resolve explicit sections, retaining conditional and newly added fields exactly once."""
    definitions = getattr(form, "layout_sections", ()) or supplied_sections or ()
    sections, used = [], set()
    for definition in definitions:
        fields = []
        for entry in definition["fields"]:
            name = entry if isinstance(entry, str) else entry.name
            # Actor, instance and workflow dependent forms legitimately remove fields.
            if name not in form.fields or form[name].is_hidden:
                continue
            if name in used:
                raise ValueError(f"Field occurs in multiple form sections: {name}")
            used.add(name)
            fields.append(form[name])
        if fields:
            required = any(f.field.required for f in fields)
            # Mandatory only in some cases: the section mark lights up with its fields (app.js).
            conditional = not required and any(field_presentation(f)["required_when"] for f in fields)
            secondary = definition.get("secondary", False) and not required
            sections.append(
                {
                    "title": definition["title"],
                    "fields": fields,
                    # The section menu points at what is mandatory and what failed, hidden or not.
                    "required": required,
                    "required_when": conditional,
                    "errors": any(f.errors for f in fields),
                    "secondary": secondary,
                    "include": definition.get("include"),
                    "summary_fields": [f for f in fields if f.name in definition.get("summary_fields", ())],
                    "open": not secondary
                    or any(f.errors for f in fields)
                    or definition.get("open", any(_has_value(f) for f in fields)),
                }
            )
    remaining = [field for field in form.visible_fields() if field.name not in used]
    if remaining:
        sections.append(
            {
                "title": _("Additional information") if sections else _("Main data"),
                "fields": remaining,
                "required": any(f.field.required for f in remaining),
                "errors": any(f.errors for f in remaining),
                "secondary": False,
            }
        )
    return {"sections": sections, "hidden_fields": form.hidden_fields()}
