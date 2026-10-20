"""Registry of the business records a flow (a process run for a record) can run for.

A module registers one ``FlowType`` per kind of subject (a procurement, a
contract renewal...). The engine in ``work.flows`` never imports business
modules; everything it needs about a subject goes through this contract.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Model, QuerySet


class FlowType(Protocol):
    code: str
    label: str
    model: type[Model]
    # Capability that starts and cancels runs, checked in the subject's unit.
    operate_capability: str
    # ORM path to the subject's unit, for bulk permission filtering.
    unit_field: str
    reference_process_key: str

    def target_date(self, subject) -> date | None: ...

    def unit_id(self, subject) -> str | None: ...

    def url(self, subject) -> str: ...

    def visible_subjects(self, user) -> QuerySet:
        """Subjects the user may read: runs, steps and starts follow them."""
        ...

    def can_view(self, *, user, subject) -> bool: ...

    def is_open(self, subject) -> bool: ...

    def on_start(self, run, *, actor) -> None: ...

    def on_cancel(self, run, *, actor) -> None:
        """Undo what ``on_start`` marked on the subject."""
        ...

    def on_complete(self, run, *, actor) -> None:
        """Clear what ``on_start`` marked once the flow finishes."""
        ...

    def recipients(self, subject) -> set:
        """People warned about the subject's flow besides the run owner."""
        ...

    def pending_start(self, until: date) -> QuerySet | None:
        """Subjects with a target date up to ``until`` that need a run; None disables start alerts."""
        ...


_REGISTRY: dict[str, FlowType] = {}


def register_flow_type(flow_type: FlowType) -> FlowType:
    if flow_type.code in _REGISTRY:
        raise ImproperlyConfigured(f"Flow type {flow_type.code} is already registered.")
    _REGISTRY[flow_type.code] = flow_type
    return flow_type


def get_flow_type(code: str) -> FlowType | None:
    return _REGISTRY.get(code)


def flow_types() -> dict[str, FlowType]:
    return dict(_REGISTRY)


def flow_type_choices() -> list[tuple[str, str]]:
    return [(code, str(item.label)) for code, item in sorted(_REGISTRY.items())]
