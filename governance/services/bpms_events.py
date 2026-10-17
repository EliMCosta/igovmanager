"""The application events executable processes start on: one declarative catalog of record types.

An event is a plain text (a "moment"): ``created``; ``received`` (the type's person field takes a new
person); ``state:<field>:<value>`` (a state field takes that value, a new record its first one); and
``date:<field>:<days>`` (days before, at or after a date). Each type also lists the fields a process may
read of its records: the ``record`` variable and the conditions see those and nothing else.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from django.apps import apps
from django.db import models
from django.utils.functional import Promise
from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from core.audit import serialize_instance
from work.models import TaskFieldDefinition


@dataclass(frozen=True)
class Source:
    label: Promise  # the record type in the panel
    # What ``record`` and conditions see, the security whitelist: ids, codes, states, dates, amounts, the unit
    # and people's ids; free text only as a title, code or object. Never descriptions, notes or contact data.
    fields: tuple
    states: tuple = ()  # choice fields whose new value is an event
    dates: tuple = ()  # date (or date-time) fields of "N days before/after" events
    person: str = ""  # its new non-null value is "received"
    # Date events skip a record in these states, e.g. {"status": ("DONE", "CANCELLED")}.
    ended: dict = field(default_factory=dict)
    label_of: Callable = str  # the record's label; a GLPI ticket's title is free text from its requester
    related: tuple = ()  # the relations ``label_of`` reads, for lists of labels (select_related)
    example: str = ""  # a condition on its fields, which the modeler shows as an example


CATALOG = {
    "work.task": Source(
        gettext_lazy("Task"),
        ("title", "status", "priority", "kind", "unit", "project", "template", "assignee")
        + ("start_date", "due_date", "deadline"),
        states=("status", "priority"),
        dates=("due_date", "deadline"),
        person="assignee",
        ended={"status": ("DONE", "CANCELLED")},
        example='record.priority == "HIGH"',
    ),
    "work.project": Source(
        gettext_lazy("Project"),
        ("code", "title", "status", "priority", "unit", "manager", "planned_start", "planned_end")
        + ("completed_at",),
        states=("status",),
        dates=("planned_start", "planned_end"),
        ended={"status": ("COMPLETED", "CANCELLED")},
        example='record.priority == "URGENT"',
    ),
    "governance.contract": Source(
        gettext_lazy("Contract"),
        ("number", "year", "object", "status", "phase", "renewal_decision", "unit", "supplier")
        + ("current_value", "current_end_date", "active"),
        states=("status", "phase", "renewal_decision"),
        dates=("current_end_date",),
        ended={"status": ("CLOSED",)},
        related=("supplier",),
        example="record.current_value > 100000",
    ),
    "governance.changeassessment": Source(
        gettext_lazy("Change"),
        ("title", "status", "unit", "change_type", "owner", "requester", "likelihood", "impact_score")
        + ("planned_start", "planned_end"),
        states=("status",),
        dates=("planned_start",),  # a date-time: date events compare its date
        ended={"status": ("IMPLEMENTED", "FAILED", "CANCELLED", "REJECTED")},
        example="record.impact_score >= 4",
    ),
    "governance.governancerisk": Source(
        gettext_lazy("Risk"),
        ("code", "title", "status", "unit", "owner", "response", "next_review", "due_date"),
        states=("status",),
        dates=("next_review", "due_date"),
        ended={"status": ("CLOSED",)},
        example='record.response == "MITIGATE"',
    ),
    "governance.planningdemand": Source(
        gettext_lazy("Demand"),
        ("title", "state", "unit", "category"),
        states=("state",),
        example='record.category == "INFRASTRUCTURE"',
    ),
    "integrations.operationalrecord": Source(
        gettext_lazy("GLPI ticket"),
        ("kind", "status", "priority", "unit", "service", "external_id", "opened_at", "resolved_at"),
        states=("kind",),
        label_of=lambda ticket: f"{ticket.get_external_type_display()} {ticket.external_id}",
        example="record.priority >= 4",
    ),
}
OFFSETS = (-360, -180, -120, -90, -60, -30, -15, -7, -3, -1, 0, 1, 3, 7, 15, 30)


def moments(object_type):
    """What may happen to a record of ``object_type``, the single source of ``triggers``, ``choices`` and
    ``describe``: its plain moments, its state fields as {field: (label, {value: label})} and its date
    fields as {field: label}."""
    source, meta = CATALOG[object_type], apps.get_model(object_type)._meta

    def label(name):
        return capfirst(meta.get_field(name).verbose_name)

    return {
        "plain": ["created", *(["received"] if source.person else [])],
        "states": {name: (label(name), dict(meta.get_field(name).flatchoices)) for name in source.states},
        "dates": {name: label(name) for name in source.dates},
    }


def triggers(object_type, *, start):
    """The event texts a start (else a wait) may name for ``object_type``; a wait takes no creation nor date."""
    if object_type not in CATALOG:
        return set()
    found = moments(object_type)
    texts = {
        f"state:{name}:{value}" for name, (_label, values) in found["states"].items() for value in values
    }
    texts |= {"received"} & set(found["plain"])
    if start:
        texts |= {"created"} | {f"date:{name}:{days}" for name in found["dates"] for days in OFFSETS}
    return texts


def choices():
    """The modeler's record events: each type with its label, plain moments, state fields (with the label of
    each value), date fields and example condition, and the day offsets of date events."""
    types = {}
    for object_type, source in CATALOG.items():
        found = moments(object_type)
        types[object_type] = {
            "label": str(source.label),
            "moments": found["plain"],
            "states": {
                name: {"label": str(label), "values": [[value, str(text)] for value, text in values.items()]}
                for name, (label, values) in found["states"].items()
            },
            "dates": {name: str(label) for name, label in found["dates"].items()},
            "example": source.example,
        }
    return {"types": types, "offsets": list(OFFSETS)}


def describe(object_type, trigger):
    """The event in plain words, such as "Contract · Renewal decision becomes · Renew"; the text as it is when
    it is not (or no longer) an event of the catalog."""
    if trigger not in triggers(object_type, start=True):
        return trigger
    found, words = moments(object_type), {"type": CATALOG[object_type].label}
    kind, _sep, rest = trigger.partition(":")
    name, _sep, value = rest.partition(":")
    if kind == "created":
        return _("%(type)s · created") % words
    if kind == "received":
        return _("%(type)s · received") % words
    if kind == "state":
        label, values = found["states"][name]
        return _("%(type)s · %(field)s becomes · %(value)s") % {
            **words,
            "field": label,
            "value": values[value],
        }
    days, field = int(value), str(found["dates"][name])
    if days == 0:
        return _("%(type)s · %(field)s is today") % {**words, "field": field}
    # Mid-sentence the label reads in lower case, an acronym ("SLA date") as written.
    words |= {"field": field if field[1:2].isupper() else field[:1].lower() + field[1:], "days": abs(days)}
    if days < 0:
        text = ngettext(
            "%(type)s · %(days)s day before %(field)s", "%(type)s · %(days)s days before %(field)s", -days
        )
    else:
        text = ngettext(
            "%(type)s · %(days)s day after %(field)s", "%(type)s · %(days)s days after %(field)s", days
        )
    return text % words


def raised(object_type, before, after, *, created):
    """The event texts an audited write raises (``before`` and ``after`` are its audited values): its creation,
    a new person receiving it, each state field taking a new value (a new record takes its first ones). Pure:
    the audit observer calls it on every write of a catalog type."""
    source = CATALOG.get(object_type)
    if source is None:
        return set()
    keys = {"created"} if created else set()
    for name in (source.person, *source.states):
        value = after.get(name)
        if value not in (None, "") and value != before.get(name):
            keys.add("received" if name == source.person else f"state:{name}:{value}")
    return keys


def holds(object_type, trigger, values):
    """Whether a record with ``values`` already has its person (``received``) or the state ``trigger`` names."""
    kind, _sep, rest = trigger.partition(":")
    if kind == "received":
        return values.get(CATALOG[object_type].person) is not None
    name, _sep, value = rest.partition(":")
    return kind == "state" and values.get(name) == value


def _number(value):
    """An amount as the number it is: an int when whole, else a float (as task number fields store it)."""
    if value is None:
        return None
    number = Decimal(str(value))
    return int(number) if number == number.to_integral_value() else float(number)


def record(object_type, values):
    """The whitelisted fields of a record's audited ``values``; an amount (a decimal field) becomes a number."""
    meta = apps.get_model(object_type)._meta
    return {
        name: _number(values.get(name))
        if isinstance(meta.get_field(name), models.DecimalField)
        else values.get(name)
        for name in CATALOG[object_type].fields
    }


def label_of(object_type, obj):
    """What a record is called in a process: an instance's title, a wait's or a picker's record."""
    return str(CATALOG[object_type].label_of(obj))[:240]


def payload(object_type, obj, template=None):
    """The ``record`` variable of a record as saved: its whitelisted fields and its label, and for a task of
    ``template`` that template's fields. A start hands it to the instance it starts (the template its trigger
    is limited to); a wait reads it again at each event (the task's own template)."""
    data = {
        **record(object_type, serialize_instance(obj)),
        "label": label_of(object_type, obj),
    }
    if template and object_type == "work.task":
        keys = set(TaskFieldDefinition.objects.filter(template_id=template).values_list("key", flat=True))
        data["fields"] = {key: value for key, value in obj.custom_values.items() if key in keys}
    return data
