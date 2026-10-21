"""What an instrumentation says about an audited operation.

An instrumentation reads one audit row and returns a ``Fact``: which execution it moves and the event
code whose ``Step`` describes the effect. It never writes; ``process_execution.ingest`` records the fact.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property

from django.apps import apps
from django.utils.translation import gettext_lazy as _

from governance.models import ExecutionState

DONE = frozenset()


@dataclass(frozen=True)
class Step:
    """Effect of one event on the projection."""

    label: str
    to: str = ""  # activity entered
    end: str = ""  # outcome that ends the execution
    path: str = ""
    starts: bool = False
    rework: bool = False
    withdrawal: bool = False
    reassign: bool = False
    after_end: bool = False  # recorded on a finished execution without changing it


START = Step(_("Draft started"), to="prepare", starts=True)
CANCEL = Step(_("Draft discarded"), end="CANCELLED")
REASSIGN = Step(_("Responsible reassigned"), reassign=True)


@dataclass(frozen=True)
class Fact:
    code: str
    responsible_id: int | None = None
    attributes: dict = field(default_factory=dict)


def matches(snapshot: dict, where: dict) -> bool:
    """``where`` uses ORM equality (or membership for sets) so the same mapping filters querysets."""
    return all(
        snapshot.get(name) in value if isinstance(value, frozenset) else snapshot.get(name) == value
        for name, value in where.items()
    )


@dataclass(frozen=True, kw_only=True)
class StateFlow:
    """A record whose stored state says which activity its execution waits in.

    Every audited save writes before/after snapshots, so a transition is a change of ``state_field``. A new
    record starts an execution when created in one of the ``start`` states; leaving an end state for an
    activity starts the next execution of the same record, linked to the previous one. A record that moves
    from an ``ignored`` state into a ``start`` state enters the process then (one record can serve several
    processes in turn).
    """

    process_key: str
    model: type
    activities: dict[str, str]  # stored state -> activity it waits in
    # stored state -> (outcome, path); outcome CANCELLED cancels. The path may depend on the state left:
    # {previous state: path, None: default}.
    ends: dict[str, tuple[str, str | dict]]
    start: frozenset[str]
    roles: tuple[str, ...]
    rework_definition: str
    state_field: str = "state"
    rework: frozenset[str] = frozenset()  # entering these states counts as a return
    ignored: frozenset[str] = frozenset()  # states that never belong to an execution of this process
    # States a record reaches only after its execution completed; reaching one from an activity completes it.
    beyond: frozenset[str] = frozenset()
    discard: frozenset[str] = frozenset()  # deleting the record in these states cancels the execution
    responsible: dict[str, str] = field(default_factory=dict)  # activity -> snapshot field of its responsible
    unit_field: str = "unit_id"  # ORM path; "" when the record has no unit
    predecessor_field: str = ""
    where: dict = field(default_factory=dict)  # records that are executions of this process
    # actor -> queryset of the records the domain lets them read, or None when unit scope suffices.
    visible: Callable | None = None
    mapping_version: int = 1
    # stored state code before a rename -> current code: old audit snapshots and recorded events keep it.
    legacy: dict[str, str] = field(default_factory=dict)

    @property
    def subject_type(self) -> str:
        return self.model._meta.label_lower

    @property
    def subject_types(self) -> set[str]:
        return {self.subject_type}

    @property
    def process_keys(self) -> tuple[str, ...]:
        return (self.process_key,)

    @property
    def observed(self) -> set[tuple[str, str]]:
        return {(self.subject_type, action) for action in ("CREATE", "UPDATE", "DELETE")}

    def state_labels(self) -> dict:
        return dict(self.model._meta.get_field(self.state_field).flatchoices)

    @cached_property
    def steps(self) -> dict[str, Step]:
        labels = self.state_labels()
        steps = {
            "REASSIGNED": REASSIGN,
            "DISCARDED": Step(_("Record deleted"), end="CANCELLED", path="discard"),
        }
        for state, activity in self.activities.items():
            steps[state] = Step(labels.get(state, state), to=activity, rework=state in self.rework)
            steps[f"REOPEN_{state}"] = Step(_("Reopened"), to=activity, starts=True)
        for state in self.start:
            steps[f"START_{state}"] = Step(_("Started"), to=self.activities[state], starts=True)
        for state, (outcome, path) in self.ends.items():
            steps[state] = Step(
                labels.get(state, state),
                end=outcome,
                path=path.get(None, "") if isinstance(path, dict) else path,
            )
        for old, new in self.legacy.items():
            for prefix in ("", "REOPEN_", "START_"):
                if f"{prefix}{new}" in steps:
                    steps[f"{prefix}{old}"] = steps[f"{prefix}{new}"]
        return steps

    @cached_property
    def expected(self) -> dict[str, tuple[str, frozenset[str]]]:
        expected = {state: (ExecutionState.RUNNING, frozenset({a})) for state, a in self.activities.items()}
        for state, (outcome, _path) in self.ends.items():
            expected[state] = (
                ExecutionState.CANCELLED if outcome == "CANCELLED" else ExecutionState.COMPLETED,
                DONE,
            )
        for state in self.beyond:
            expected[state] = (ExecutionState.COMPLETED, DONE)
        return expected

    def _responsible(self, snapshot: dict, state) -> int | None:
        name = self.responsible.get(self.activities.get(state, ""))
        value = snapshot.get(name) if name else None
        return int(value) if value else None

    def _current(self, snapshot: dict) -> dict:
        state = snapshot.get(self.state_field)
        return {**snapshot, self.state_field: self.legacy[state]} if state in self.legacy else snapshot

    def classify(self, event) -> Fact | None:
        before, after = self._current(event.before or {}), self._current(event.after or {})
        if event.action == "CREATE":
            state = after.get(self.state_field)
            if state in self.start and matches(after, self.where):
                return Fact(f"START_{state}", self._responsible(after, state))
            return None
        if event.action == "DELETE":
            return (
                Fact("DISCARDED")
                if before.get(self.state_field) in self.discard and matches(before, self.where)
                else None
            )
        if not matches(after, self.where):
            return None
        old, new = before.get(self.state_field), after.get(self.state_field)
        if new in self.start and old in self.ignored:
            return Fact(f"START_{new}", self._responsible(after, new))  # the record enters this process
        moved = old != new and not (
            old in self.activities and self.activities[old] == self.activities.get(new)
        )
        if moved:
            if new in self.activities:
                code = f"REOPEN_{new}" if old in self.ends or old in self.beyond else new
                return Fact(code, self._responsible(after, new))
            if new in self.beyond and old in self.activities:
                new = next(state for state, (outcome, _) in self.ends.items() if outcome != "CANCELLED")
            if new not in self.ends:
                return None  # after the end, or unmapped (reconciliation flags those)
            path = self.ends[new][1]
            if isinstance(path, dict) and old in path:
                return Fact(new, attributes={"path": path[old]})
            return Fact(new)
        name = self.responsible.get(self.activities.get(new, ""))
        if name and before.get(name) != after.get(name):
            return Fact("REASSIGNED", self._responsible(after, new))
        return None

    def subject(self, event) -> dict | None:
        record = self.model._base_manager.filter(pk=event.object_id).first()
        if record is None:
            return None  # deleted before its first observed event; nothing to attach the fact to
        snapshot = event.after or event.before or {}
        unit_id = (
            self.model._base_manager.filter(pk=record.pk).values_list(self.unit_field, flat=True).first()
            if self.unit_field
            else None  # no unit of its own: only readers with global scope see these executions
        )
        predecessor = snapshot.get(self.predecessor_field) if self.predecessor_field else None
        return {
            "process_key": self.process_key,
            "unit_id": unit_id,
            "label": str(record),
            "predecessor": predecessor,
        }

    def current_states(self, ids) -> dict[str, str]:
        rows = self.model._base_manager.filter(pk__in=ids).values_list("pk", self.state_field)
        return {str(pk): state for pk, state in rows}

    def open_records(self, process_key: str):
        lookups = {
            f"{name}__in" if isinstance(value, frozenset) else name: value
            for name, value in self.where.items()
        }
        return self.model.objects.filter(**{f"{self.state_field}__in": list(self.activities)}, **lookups)


@dataclass(frozen=True, kw_only=True)
class Tally:
    """One kind of audited operation, counted under a catalog task."""

    task: str  # catalog TASK key
    object_type: str
    actions: tuple[str, ...]
    where: dict = field(default_factory=dict)  # on the after snapshot (before, for deletions)
    changed: str = ""  # count updates only when this field changes
    when: Callable | None = None  # further conditions on the audit event (metadata, origin)
    unit_field: str = "unit_id"  # ORM path from the audited record; "" when it has no unit

    def matches(self, event) -> bool:
        snapshot = (event.before if event.action == "DELETE" else event.after) or {}
        if not matches(snapshot, self.where):
            return False
        if self.changed and (event.before or {}).get(self.changed) == (event.after or {}).get(self.changed):
            return False
        return self.when is None or self.when(event)

    def unit_id(self, event):
        """The unit of the audited record, also after its deletion when the snapshot names its parent."""
        if not self.unit_field:
            return None
        model = apps.get_model(self.object_type)
        found = model._base_manager.filter(pk=event.object_id).values_list(self.unit_field, flat=True)
        # As exists() then first(), in one query: this runs on every counted audit event.
        if rows := list((found if found.ordered else found.order_by("pk"))[:1]):
            return rows[0]
        snapshot = event.before or event.after or {}
        head, _, rest = self.unit_field.partition("__")
        if not rest:
            return snapshot.get(head.removesuffix("_id"))
        parent = model._meta.get_field(head).related_model
        return parent._base_manager.filter(pk=snapshot.get(head)).values_list(rest, flat=True).first()


@dataclass(frozen=True, kw_only=True)
class VolumeFlow:
    """A workflow without cases: its audited operations are counted per catalog task and period."""

    process_key: str
    tallies: tuple[Tally, ...]
    roles: tuple[str, ...]
    mapping_version: int = 1
    volume = True

    @property
    def process_keys(self) -> tuple[str, ...]:
        return (self.process_key,)

    @property
    def subject_types(self) -> set[str]:
        return {tally.object_type for tally in self.tallies}

    @property
    def observed(self) -> set[tuple[str, str]]:
        return {(tally.object_type, action) for tally in self.tallies for action in tally.actions}

    def tally(self, event) -> Tally | None:
        return next(
            (
                tally
                for tally in self.tallies
                if tally.object_type == event.object_type
                and event.action in tally.actions
                and tally.matches(event)
            ),
            None,
        )
