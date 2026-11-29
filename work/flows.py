"""Flows of records: a kind of record (``work.flow_types``) runs its default process (``bpms_engine``) for each
record, and these are its planning, its views in the flows' terms and its start alerts.

Scheduling rule (finish-to-start, working days of the institutional calendar):
a step starts on the working day after its latest predecessor ends and never
before today; it lasts ``duration_days`` unless it is already closed. The run's
projected end is the latest step end and is compared with the subject's target
date.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cached_property

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.db.models import CharField, Q, Value
from django.db.models.functions import Cast, Replace
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import localized_date
from core.models import Notification, NotificationSeverity
from core.permissions import authorized_queryset, has_action_capability

from .flow_models import FlowRunState, ScheduleStatus
from .flow_types import flow_types, get_flow_type
from .models import TERMINAL_TASK_STATUSES, Task
from .project_services import WorkCalendar

PROCESS_SOURCE = "governance.processtoken"  # the tasks of a process run for a record (``bpms_engine.SOURCE``)
BATCH_SIZE = 200
# Days before the latest start at which the subject's responsible people are warned (ascending:
# the closest milestone wins).
START_ALERT_DAYS = (0, 7, 30)


@dataclass(frozen=True)
class StepDefinition:
    code: str
    duration_days: int
    predecessors: tuple[str, ...]


@dataclass(frozen=True)
class StepActual:
    started_on: date | None = None
    closed_on: date | None = None


# --- pure planning -----------------------------------------------------------------------------


def topological_order(steps: list[StepDefinition]) -> list[StepDefinition]:
    """Kahn's order; rejects duplicate codes, unknown predecessors and cycles."""
    by_code = {}
    for step in steps:
        if step.code in by_code:
            raise ValidationError(gettext("Step code {code} is repeated.").format(code=step.code))
        by_code[step.code] = step
    if not by_code:
        raise ValidationError(gettext("A flow needs at least one step."))
    pending = {code: 0 for code in by_code}
    successors = {code: [] for code in by_code}
    for step in steps:
        for predecessor in step.predecessors:
            if predecessor not in by_code:
                raise ValidationError(
                    gettext("Step {code} depends on unknown step {predecessor}.").format(
                        code=step.code, predecessor=predecessor
                    )
                )
            if predecessor == step.code:
                raise ValidationError(gettext("Step {code} cannot depend on itself.").format(code=step.code))
            pending[step.code] += 1
            successors[predecessor].append(step.code)
    queue = deque(step.code for step in steps if not pending[step.code])
    order = []
    while queue:
        code = queue.popleft()
        order.append(by_code[code])
        for successor in successors[code]:
            pending[successor] -= 1
            if not pending[successor]:
                queue.append(successor)
    if len(order) != len(by_code):
        cycle = sorted(code for code, count in pending.items() if count)
        raise ValidationError(
            gettext("The steps {codes} form a dependency cycle.").format(codes=", ".join(cycle))
        )
    return order


def plan(
    steps: list[StepDefinition],
    *,
    start: date,
    today: date,
    calendar: WorkCalendar,
    actuals: dict[str, StepActual] | None = None,
    fixed: dict[str, tuple[date, date]] | None = None,
) -> dict[str, tuple[date, date]]:
    """Start and end of every step; O(steps + dependencies). A step not started in ``fixed`` keeps those dates
    (someone else planned them), and the steps after it follow."""
    actuals, fixed = actuals or {}, fixed or {}
    floor = calendar.next_working(max(start, today))
    dates: dict[str, tuple[date, date]] = {}
    for step in topological_order(steps):
        actual = actuals.get(step.code, StepActual())
        if step.predecessors:
            ready = calendar.add(max(dates[code][1] for code in step.predecessors), 1)
        else:
            ready = calendar.next_working(start)
        if actual.closed_on:
            began = min(actual.started_on or actual.closed_on, actual.closed_on)
            dates[step.code] = (began, actual.closed_on)
            continue
        if step.code in fixed and not actual.started_on:
            dates[step.code] = fixed[step.code]
            continue
        if actual.started_on:
            began = actual.started_on
            finish = max(calendar.add(calendar.next_working(began), step.duration_days - 1), floor)
        else:
            began = max(ready, floor)
            finish = calendar.add(began, step.duration_days - 1)
        dates[step.code] = (began, finish)
    return dates


def longest_path_days(steps: list[StepDefinition]) -> int:
    """Working days of the critical path when every step lasts its estimate."""
    finish: dict[str, int] = {}
    for step in topological_order(steps):
        finish[step.code] = max((finish[code] for code in step.predecessors), default=0) + step.duration_days
    return max(finish.values())


def latest_start(target: date, days: int, margin: int, calendar: WorkCalendar) -> date:
    """Last working day to start a ``days`` long flow and still keep ``margin`` days of slack."""
    last = target if calendar.working(target) else calendar.add(target, -1)
    return calendar.add(last, -(days - 1 + margin))


def schedule_status(projected_end: date | None, target: date | None, margin: int, calendar) -> str:
    if not projected_end or not target:
        return ScheduleStatus.ON_TRACK
    if projected_end > target:
        return ScheduleStatus.LATE
    slack = calendar.duration(projected_end + timedelta(days=1), target)
    return ScheduleStatus.AT_RISK if slack < margin else ScheduleStatus.ON_TRACK


# --- runs for records --------------------------------------------------------------------------


def next_flow_steps(task: Task) -> list[StepView]:
    """Open steps the closed ``task`` made ready: every step they wait for is closed (of a process run for a
    record)."""
    if task.status not in TERMINAL_TASK_STATUSES or task.source_type != PROCESS_SOURCE:
        return []
    run = _context_run(task)
    step = run and next((item for item in run.steps if item.task == task), None)
    if step is None:
        return []
    steps = [item for item in run.steps if item.task is not None]
    closed = {item.code for item in steps if item.task.status in TERMINAL_TASK_STATUSES}
    return [
        item
        for item in steps
        if item.code not in closed
        and step.code in item.predecessor_codes
        and set(item.predecessor_codes) <= closed
    ]


def completed_flow_next(task: Task, user) -> dict | None:
    """Once the flow of this closed step completed: what its record needs next, for a reader who sees it."""
    if task.status not in TERMINAL_TASK_STATUSES or task.source_type != PROCESS_SOURCE:
        return None
    run = _context_run(task)
    return completed_run_next(run, user) if run else None


def _context_run(task) -> RunView | None:
    """The run for a record a process task belongs to, or None (a process not run for a record)."""
    if not task.source_snapshot.get("context"):
        return None
    instance_id = task.source_snapshot.get("instance")
    if not instance_id:
        return None
    from governance.bpms_models import ProcessInstance

    try:
        instance = (
            ProcessInstance.objects.select_related("process", "deployment").filter(pk=instance_id).first()
        )
    except (ValueError, ValidationError):
        return None
    return RunView(instance) if instance else None


def completed_run_next(run, user) -> dict | None:
    """What the record of a completed flow needs next, for a reader who sees it.

    A flow type may say it (``next_action(subject, user)``: an action with pending items carrying urls);
    otherwise the record itself is the next stop.
    """
    flow_type = run.flow if run.state == FlowRunState.COMPLETED else None
    if flow_type is None or not run.subject_id:
        return None
    try:
        subject = flow_type.model.objects.filter(pk=run.subject_id).first()
    except (ValueError, ValidationError):
        return None
    if subject is None or not flow_type.can_view(user=user, subject=subject):
        return None
    action = getattr(flow_type, "next_action", lambda *_args: None)(subject, user) or {}
    item = next((item for item in action.get("pending", ()) if getattr(item, "url", None)), None)
    if action.get("can_act") is False:
        item = None  # someone else's step: name it, but link to the record rather than a refused form
    return {
        "subject": run.subject_label,
        "action": item or action.get("action", ""),
        "url": item.url if item else flow_type.url(subject),
    }


def can_operate(actor, flow_type, subject) -> bool:
    unit_id = flow_type.unit_id(subject) or ""
    return has_action_capability(
        actor, flow_type.operate_capability, "update", unit_id=str(unit_id)
    ) and flow_type.can_view(user=actor, subject=subject)


def require_operate(actor, flow_type, subject):
    if not can_operate(actor, flow_type, subject):
        raise PermissionDenied(gettext("You cannot operate flows for this record."))


@dataclass
class StepView:
    """A step of a run for a record, as its pages read it (a ``FlowRunStep`` reads the same)."""

    code: str
    title: str
    task: Task | None
    projected_start: date | None
    projected_end: date | None
    predecessor_codes: tuple = ()

    @property
    def task_id(self):
        return self.task.pk if self.task else None


_INSTANCE_STATES = {"RUNNING": FlowRunState.RUNNING, "SUSPENDED": FlowRunState.RUNNING}


class RunView:
    """A process instance run for a record (``ProcessInstance.context``), as pages and the records' services read
    it, in the flows' terms. ``url`` is where the run is followed: the record's page (its flow panel shows it to
    whoever reads the record); ``instance_url`` is the instance's page, for who reads the process."""

    def __init__(self, source):
        self.source, self.pk = source, source.pk
        self.subject_id, self.target_date = source.subject_id, source.target_date
        self.projected_end = source.projected_end
        self.schedule_status = source.schedule_status or ScheduleStatus.ON_TRACK
        self.flow_type_code = source.context
        self.state = _INSTANCE_STATES.get(source.state, source.state)
        if self.state not in FlowRunState.values:  # terminated or failed
            self.state = FlowRunState.CANCELLED
        self.subject_label, self.started_on = source.business_key, source.started_on
        self.safety_margin_days = source.deployment.graph.get("margin") or 0
        self.completed_on = None  # its projected end is its end once completed

    @property
    def unit(self):
        return self.source.unit

    @property
    def flow(self):
        return get_flow_type(self.flow_type_code)

    @cached_property
    def label(self) -> str:
        return self.source.process.name

    @cached_property
    def url(self) -> str:
        from governance.services.bpms_engine import context_subject

        subject = context_subject(self.source)
        return self.flow.url(subject) if subject is not None and self.flow is not None else ""

    @property
    def instance_url(self) -> str:
        return reverse("management:process-instance-detail", args=[self.pk])

    def get_state_display(self):
        return FlowRunState(self.state).label

    def get_schedule_status_display(self):
        return ScheduleStatus(self.schedule_status).label

    @cached_property
    def steps(self) -> list[StepView]:
        """Its steps by planned start, with their task dates."""
        from governance.services import bpms_plan
        from governance.services.bpm_steps import step_predecessors

        found = bpms_plan.tasks(self.source)
        before = step_predecessors(self.source.deployment.graph)
        steps = [
            StepView(
                ident,
                self.source.element_name(ident),
                found.get(ident),
                getattr(found.get(ident), "start_date", None),
                getattr(found.get(ident), "due_date", None),
                tuple(codes),
            )
            for ident, codes in before.items()
        ]
        order = {step.code: n for n, step in enumerate(steps)}
        return sorted(steps, key=lambda step: (step.projected_start or date.max, order[step.code]))


def _instances(flow_type_code, subject_id):
    from governance.bpms_models import ProcessInstance

    return ProcessInstance.objects.filter(context=flow_type_code, subject_id=str(subject_id)).select_related(
        "process", "deployment"
    )


def running_run(flow_type_code: str, subject_id) -> RunView | None:
    """The flow running for a record (one at most)."""
    from governance.bpms_models import OPEN_STATES

    instance = _instances(flow_type_code, subject_id).filter(state__in=OPEN_STATES).first()
    return RunView(instance) if instance else None


def latest_run(flow_type_code: str, subject_id) -> RunView | None:
    """The running flow of a record, else its latest one (one open flow per record: the latest is the open one)."""
    instance = _instances(flow_type_code, subject_id).order_by("-started_at", "-pk").first()
    return RunView(instance) if instance else None


def completed_for(flow_type_code: str, subject_id, target) -> bool:
    """Whether a flow completed for this record cycle, independently of its scheduling deadline.

    Older instances did not snapshot the record's date: retain their recorded target as the fallback.
    """
    from governance.bpms_models import ProcessInstance

    return (
        _instances(flow_type_code, subject_id)
        .filter(state=ProcessInstance.State.COMPLETED)
        .filter(
            Q(subject_target_date=target, subject_target_date__isnull=False)
            | Q(subject_target_date__isnull=True, target_date=target)
        )
        .exists()
    )


def has_run(flow_type_code: str, subject_id) -> bool:
    """Whether a flow ever ran for the record."""
    return _instances(flow_type_code, subject_id).exists()


def has_default(flow_type_code: str, subject=None) -> bool:
    """Whether new flows of this kind (for ``subject``) have a default process to start, one that serves the
    record's unit."""
    process = _serving_process(flow_type_code)
    return process is not None and (
        subject is None or _served(process, get_flow_type(flow_type_code), subject)
    )


def start_run(*, actor, flow_type_code, subject, target_date=None):
    """Starts the flow of a record on its kind's default process (``bpms_engine.start_in_context``, which
    returns its instance and starts today); refused while a flow runs for the record."""
    from governance.services.bpms_engine import default_process, start_in_context

    process = default_process(flow_type_code)
    if process is None:
        raise ValidationError(
            gettext("No process runs for this kind of record by default, so its flow cannot be started yet.")
        )
    return start_in_context(actor, process, flow_type_code, subject, target_date=target_date)


def cancel_for_subject(flow_type_code: str, subject_id, *, actor=None, reason="") -> bool:
    """Cancels the flow running for a record, as the record's own service decides (it closed, it was
    cancelled): no permission check of its own."""
    run = running_run(flow_type_code, subject_id)
    if run is None:
        return False
    from governance.services.bpms_engine import end_for_record

    return end_for_record(run.source, actor=actor, reason=reason)


def request_cancel_for_subject(actor, flow_type, subject, reason: str) -> bool:
    """Who operates the record's flows cancels the one running for it, from the record."""
    require_operate(actor, flow_type, subject)
    if not reason.strip():
        raise ValidationError(gettext("Explain why the flow is cancelled."))
    return cancel_for_subject(flow_type.code, subject.pk, actor=actor, reason=reason.strip())


# --- start alerts ------------------------------------------------------------------------------


def _start_plan(flow_type_code):
    """(working days of the longest path, safety margin) of the default process new flows of this kind start;
    None without one."""
    from governance.services import bpms_plan
    from governance.services.bpms_engine import live_deployment

    process = _serving_process(flow_type_code)
    if process is None:
        return None
    deployment = live_deployment(process)
    if deployment is None:
        return None
    graph = deployment.graph
    return longest_path_days(bpms_plan.definitions(graph)), graph.get("margin") or 0


def _running_subjects(flow_type_code) -> list:
    """The records a flow runs for."""
    from governance.bpms_models import OPEN_STATES, ProcessInstance

    return list(
        ProcessInstance.objects.filter(context=flow_type_code, state__in=OPEN_STATES).values_list(
            "subject_id", flat=True
        )
    )


def start_deadline(flow_type, subject, calendar) -> date | None:
    """The latest start of the record's flow, or None (no default process, no target date)."""
    target = flow_type.target_date(subject)
    found = _start_plan(flow_type.code) if target else None
    if found is None:
        return None
    days, margin = found
    return latest_start(target, days, margin, calendar)


def _serving_process(flow_type_code):
    """The default process new flows of a kind start, else None; none while the processes module is off (its
    engine does not run), so nothing asks for a start that cannot happen."""
    from core.module_access import current_availability
    from governance.services.bpms_engine import default_process

    if not current_availability().enabled("processes"):
        return None
    return default_process(flow_type_code)


def _served(process, flow_type, subject) -> bool:
    """A record outside the unit line of its kind's default process can't start it: no start alert either."""
    from governance.services.bpms_engine import serves

    return process is None or serves(process, flow_type, subject)


def start_alerts(*, today=None) -> dict:
    """Warn the people responsible for subjects that must start a flow soon (or already should have)."""
    from core.review import notify

    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    created = 0
    for code, flow_type in flow_types().items():
        found = _start_plan(code)
        if found is None:
            continue
        days, margin = found
        process = _serving_process(code)
        horizon = calendar.add(today, days + margin + max(START_ALERT_DAYS))
        subjects = flow_type.pending_start(horizon)
        if subjects is None:
            continue
        for subject in subjects.exclude(pk__in=_running_subjects(code)).iterator(chunk_size=BATCH_SIZE):
            target = flow_type.target_date(subject)
            if target is None or not _served(process, flow_type, subject):
                continue
            deadline = latest_start(target, days, margin, calendar)
            remaining = (deadline - today).days
            milestone = (
                "late" if remaining < 0 else next((m for m in START_ALERT_DAYS if remaining <= m), None)
            )
            if milestone is None:
                continue
            title = (
                format_lazy(gettext_lazy("Start the flow for {value0}: deadline passed"), value0=subject)
                if remaining < 0
                else format_lazy(
                    gettext_lazy("Start the flow for {value0} by {value1}"),
                    value0=subject,
                    value1=localized_date(deadline),
                )
            )
            for person in flow_type.recipients(subject):
                if person is None:
                    continue
                key = f"bpms:context-start:{code}:{subject.pk}:{deadline}:{milestone}:{person.pk}"
                existed = Notification.objects.filter(dedup_key=key).exists()
                notification = notify(
                    person,
                    key=key,
                    title=title,
                    message=format_lazy(
                        gettext_lazy(
                            "{value0} working days of steps and {value1} of margin before {value2}."
                        ),
                        value0=days,
                        value1=margin,
                        value2=localized_date(target),
                    ),
                    link=flow_type.url(subject),
                    severity=NotificationSeverity.CRITICAL
                    if remaining <= 0
                    else NotificationSeverity.WARNING,
                )
                created += int(notification is not None and not existed)
    return {"created": created}


def overdue_starts(user, *, today=None, limit=50) -> list[dict]:
    """Subjects the user can operate whose latest start passed without a running flow."""
    from core.unit_scope import active_unit_scope

    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    scope = active_unit_scope(user)
    rows = []
    for code, flow_type in flow_types().items():
        found = _start_plan(code)
        if found is None:
            continue
        days, margin = found
        process = _serving_process(code)
        horizon = calendar.add(today, days + margin)
        subjects = flow_type.pending_start(horizon)
        if subjects is None:
            continue
        for subject in subjects.exclude(pk__in=_running_subjects(code)).iterator(chunk_size=BATCH_SIZE):
            if scope is not None and not scope.contains(flow_type.unit_id(subject)):
                continue
            target = flow_type.target_date(subject)
            if target is None or not _served(process, flow_type, subject):
                continue
            deadline = latest_start(target, days, margin, calendar)
            if deadline >= today or not can_operate(user, flow_type, subject):
                continue
            rows.append(
                {
                    "flow_type": flow_type,
                    "subject": subject,
                    "url": flow_type.url(subject),
                    "deadline": deadline,
                    "target": target,
                }
            )
            if len(rows) >= limit:
                return rows
    return rows


def _visible_subjects(user, queryset, kind_field, *, operators=False):
    """``queryset`` (flow runs or process instances, by ``subject_id``) narrowed to the records the user may
    read (each kind's ``visible_subjects``)."""
    postgres = connection.vendor == "postgresql"
    condition = Q(pk__in=[])
    for code, flow_type in flow_types().items():
        subjects = flow_type.visible_subjects(user)
        if operators:
            subjects = authorized_queryset(
                subjects, user, field=flow_type.unit_field, capability=flow_type.operate_capability
            )
        if postgres:  # uuid::varchar is str(uuid), so the database compares them
            match = Q(subject_id__in=subjects.annotate(_subject=Cast("pk", CharField())).values("_subject"))
        else:  # SQLite stores UUIDs as their hex digits, without dashes
            match = Q(_subject_hex__in=subjects.values("pk"))
        condition |= Q(**{kind_field: code}) & match
    if not postgres:
        queryset = queryset.annotate(_subject_hex=Replace("subject_id", Value("-"), Value("")))
    return queryset.filter(condition)


def visible_instances(user):
    """Runs of readable records, started by the user or in the user's operate scope for the record's unit."""
    from governance.bpms_models import ProcessInstance

    instances = ProcessInstance.objects.exclude(context="")
    scoped = _visible_subjects(user, instances, "context", operators=True)
    condition = Q(started_by=user) | Q(pk__in=scoped.values("pk"))
    return _visible_subjects(user, instances, "context").filter(condition)


# A flow state filter in terms of process instance states.
INSTANCE_STATES = {
    FlowRunState.RUNNING: ("RUNNING", "SUSPENDED"),
    FlowRunState.COMPLETED: ("COMPLETED",),
    FlowRunState.CANCELLED: ("TERMINATED", "FAILED"),
}


def views(instances) -> list[RunView]:
    """The ``RunView`` of each process instance run for a record, in order, with their records loaded in one
    query per kind (``RunView.url``)."""
    instances = list(instances)
    by_kind = {}
    for instance in instances:
        by_kind.setdefault(instance.context, []).append(instance)
    for code, items in by_kind.items():
        flow_type = get_flow_type(code)
        subjects = (
            {
                str(pk): subject
                for pk, subject in flow_type.model.objects.in_bulk([i.subject_id for i in items]).items()
            }
            if flow_type
            else {}
        )
        for instance in items:
            instance._context_subject = subjects.get(instance.subject_id)
    return [RunView(instance) for instance in instances]


def renewal_task_context(task, actor):
    """The renewal's existing evidence and hand-offs, beside the step being performed.

    Reuses task visibility and the existing evidence-sharing command. Merely being a
    performer never grants access to the contract, another task, or its attachments.
    """
    if task.source_type != PROCESS_SOURCE or task.source_snapshot.get("context") != "contract-renewal":
        return None
    from work.models import TaskAttachment
    from work.permissions import can_manage_task, task_queryset_for_user

    run = _context_run(task)
    if run is None:
        return None
    contract = (
        run.flow.visible_subjects(actor)
        .select_related("renewal_evaluation")
        .filter(pk=run.subject_id)
        .first()
    )
    steps = run.steps
    visible = set(
        task_queryset_for_user(actor)
        .filter(pk__in=[step.task_id for step in steps if step.task_id])
        .values_list("pk", flat=True)
    )
    shown = [step for step in steps if step.task_id in visible]
    return {
        "contract": contract,
        "steps": shown,
        "evidence": TaskAttachment.objects.filter(task_id__in=visible, removed_at__isnull=True)
        .exclude(task=task)
        .exclude(file="")
        .select_related("task")
        .order_by("created_at"),
        "can_reuse": not task.is_terminal and can_manage_task(actor, task, action="create"),
    }
