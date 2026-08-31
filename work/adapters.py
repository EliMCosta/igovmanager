from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from django.core.exceptions import ImproperlyConfigured, ValidationError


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

    def apply_assignment(self, *, task, assignee, actor) -> None: ...

    def synchronize(self, *, object_id: str | None = None) -> list[SourceTaskSpec]: ...


_REGISTRY: dict[str, SourceAdapter] = {}


def register_adapter(adapter: SourceAdapter) -> SourceAdapter:
    source_type = adapter.source_type.strip().casefold()
    if not source_type:
        raise ImproperlyConfigured("Um adaptador de tarefas precisa declarar source_type.")
    if source_type in _REGISTRY:
        raise ImproperlyConfigured(f"Já existe adaptador de tarefas para {source_type}.")
    _REGISTRY[source_type] = adapter
    return adapter


def get_adapter(source_type: str) -> SourceAdapter | None:
    return _REGISTRY.get(source_type.strip().casefold())


def registered_adapters() -> tuple[SourceAdapter, ...]:
    return tuple(_REGISTRY.values())


def source_can_view(*, user, task) -> bool:
    if not task.source_managed:
        return True
    adapter = get_adapter(task.source_type)
    if adapter is not None:
        return adapter.can_view(user=user, task=task)
    participant_ids = {
        int(value)
        for value in task.source_snapshot.get("participant_ids", [])
        if str(value).isdigit()
    }
    if task.assignee_id:
        participant_ids.add(task.assignee_id)
    return user.pk in participant_ids


def apply_source_assignment(*, task, assignee, actor) -> None:
    if not task.source_managed:
        return
    adapter = get_adapter(task.source_type)
    if adapter is None:
        raise ValidationError(
            "A origem desta tarefa não permite alterar o responsável pela lista central."
        )
    adapter.apply_assignment(task=task, assignee=assignee, actor=actor)

