from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.utils.translation import gettext


@dataclass(frozen=True)
class SourceTaskSpec:
    """Canonical responsibility produced by a business-module adapter."""

    source_type: str
    source_object_id: str
    responsibility_key: str
    title: str
    unit_id: str | None
    assignee_id: int | None = None
    required_role_id: str | None = None
    required_capability_id: str | None = None
    description: str = ""
    domain: str = ""
    source_url: str = ""
    due_date: date | None = None
    priority: str = "NORMAL"
    kind: str = "EXECUTE"
    origin: str = "MODULE"
    snapshot: dict = field(default_factory=dict)

    @property
    def source_key(self) -> str:
        return f"{self.source_type}:{self.source_object_id}:{self.responsibility_key}"


class SourceAdapter(Protocol):
    source_type: str

    def can_view(self, *, user, task) -> bool: ...

    def apply_assignment(self, *, task, assignee, actor, reason="") -> None: ...


_REGISTRY: dict[str, SourceAdapter] = {}


def register_adapter(adapter: SourceAdapter) -> SourceAdapter:
    source_type = adapter.source_type.strip().casefold()
    if not source_type:
        raise ImproperlyConfigured(gettext("A task adapter needs to declare source_type."))
    if source_type in _REGISTRY:
        raise ImproperlyConfigured(
            gettext("There is already a task adaptor for {value0}.").format(value0=f"{source_type}")
        )
    _REGISTRY[source_type] = adapter
    return adapter


def get_adapter(source_type: str) -> SourceAdapter | None:
    return _REGISTRY.get(source_type.strip().casefold())


def source_can_view(*, user, task) -> bool:
    if not task.source_managed:
        return True
    adapter = get_adapter(task.source_type)
    if adapter is not None:
        return adapter.can_view(user=user, task=task)
    participant_ids = {
        int(value) for value in task.source_snapshot.get("participant_ids", []) if str(value).isdigit()
    }
    if task.assignee_id:
        participant_ids.add(task.assignee_id)
    return user.pk in participant_ids


def apply_source_assignment(*, task, assignee, actor, reason="") -> None:
    if not task.source_managed:
        return
    adapter = get_adapter(task.source_type)
    if adapter is None:
        raise ValidationError(
            gettext(
                "The origin of this task does not allow changing the person responsible for the central list."
            )
        )
    adapter.apply_assignment(task=task, assignee=assignee, actor=actor, reason=reason)
