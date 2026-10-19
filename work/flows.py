"""Configurable step flows: planning, projection and life cycle of flow runs.

Scheduling rule (finish-to-start, working days of the institutional calendar):
a step starts on the working day after its latest predecessor ends and never
before today; it lasts ``duration_days`` unless it is already closed. The run's
projected end is the latest step end and is compared with the subject's target
date.
"""

from __future__ import annotations

import logging
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cached_property

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import CharField, F, Q, Value, prefetch_related_objects
from django.db.models.functions import Cast, Replace
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.forms import person_label
from core.localization import localized_date
from core.models import CapabilityCode, Notification, NotificationSeverity
from core.permissions import authorized_queryset, has_action_capability

from .adapters import SourceTaskSpec
from .flow_models import FlowRun, FlowRunState, FlowRunStep, FlowTemplate, ScheduleStatus
from .flow_types import flow_type_choices, flow_types, get_flow_type
from .models import TERMINAL_TASK_STATUSES, Task, TaskStatus
from .project_services import WorkCalendar, lock_graph

logger = logging.getLogger(__name__)

SOURCE_TYPE = "work.flowrun"
PROCESS_SOURCE = "governance.processtoken"  # the tasks of a process run for a record (``bpms_engine.SOURCE``)
LEGACY, BPMS = "legacy", "bpms"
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


def parse_predecessors(value: str, *, previous: str | None) -> tuple[str, ...]:
    """Blank means the previous step; "-" means the step starts with the flow."""
    value = (value or "").strip()
    if value == "-":
        return ()
    if not value:
        return (previous,) if previous else ()
    return tuple(dict.fromkeys(code.strip() for code in value.replace(";", ",").split(",") if code.strip()))


def template_definitions(template: FlowTemplate) -> list[StepDefinition]:
    """Definitions in ``template.steps.all()`` order; reuses the steps if already prefetched."""
    prefetch_related_objects([template], "steps__predecessors")
    return [
        StepDefinition(step.code, step.duration_days, tuple(sorted(p.code for p in step.predecessors.all())))
        for step in template.steps.all()
    ]


def run_definitions(steps) -> list[StepDefinition]:
    return [StepDefinition(s.code, s.duration_days, tuple(s.predecessor_codes)) for s in steps]


# --- templates ---------------------------------------------------------------------------------


def frozen_message(template: FlowTemplate) -> str:
    return gettext("Migrated to process {process}: edit it there.").format(process=template.migrated_to)


@transaction.atomic
def save_template(template: FlowTemplate, rows: list[dict], *, deleted=()) -> FlowTemplate:
    """Persist a template and its steps; ``rows`` carry ``instance`` and raw ``predecessors``. A template migrated
    to a process (``migrate_flow_templates``) is read-only."""
    if template.migrated_to_id:
        raise ValidationError(frozen_message(template))
    if template.is_default:
        FlowTemplate.objects.filter(flow_type=template.flow_type, is_default=True).exclude(
            pk=template.pk
        ).update(is_default=False)
    template.full_clean()
    template.save()
    for step in deleted:
        if not step._state.adding:
            step.delete()
    rows = sorted(rows, key=lambda row: row["instance"].position)
    # Free the unique (template, position) slots before renumbering rows in place.
    moving = [row["instance"].pk for row in rows if not row["instance"]._state.adding]
    if moving:
        template.steps.filter(pk__in=moving).update(position=F("position") + 1_000_000)
    previous = None
    definitions = []
    for row in rows:
        step = row["instance"]
        step.template = template
        step.code = (step.code or str(step.position)).strip()
        step.full_clean()
        step.save()
        row["codes"] = parse_predecessors(row.get("predecessors", ""), previous=previous)
        definitions.append(StepDefinition(step.code, step.duration_days, row["codes"]))
        previous = step.code
    topological_order(definitions)
    by_code = {row["instance"].code: row["instance"] for row in rows}
    for row in rows:
        row["instance"].predecessors.set([by_code[code] for code in row["codes"]])
    return template


@transaction.atomic
def duplicate_template(template: FlowTemplate) -> FlowTemplate:
    base = gettext("{name} (copy)").format(name=template.name)[:150]
    name, n = base, 1
    while FlowTemplate.objects.filter(flow_type=template.flow_type, name=name).exists():
        n += 1
        name = f"{base} {n}"
    copy = FlowTemplate.objects.create(
        flow_type=template.flow_type,
        name=name,
        description=template.description,
        safety_margin_days=template.safety_margin_days,
        process=template.process,
        active=False,
    )
    steps = list(template.steps.prefetch_related("predecessors"))
    clones = {}
    for step in steps:
        clone = type(step).objects.create(
            template=copy,
            code=step.code,
            position=step.position,
            title=step.title,
            description=step.description,
            unit=step.unit,
            assignee=step.assignee,
            required_role=step.required_role,
            required_capability=step.required_capability,
            duration_days=step.duration_days,
            task_template=step.task_template,
            custom_values=step.custom_values,
        )
        clones[step.code] = clone
    for step in steps:
        clones[step.code].predecessors.set([clones[p.code] for p in step.predecessors.all()])
    return copy


def pending_flow_steps(task: Task):
    """Open steps of the task's flow that must close before it starts or finishes."""
    step = FlowRunStep.objects.filter(task=task).only("run_id", "predecessor_codes").first()
    if step is None or not step.predecessor_codes:
        return FlowRunStep.objects.none()
    return (
        FlowRunStep.objects.filter(run_id=step.run_id, code__in=step.predecessor_codes)
        .exclude(task__status__in=TERMINAL_TASK_STATUSES)
        .order_by("position")
    )


def next_flow_steps(task: Task) -> list[FlowRunStep]:
    """Open steps the closed ``task`` made ready: every step they wait for is closed (of a flow, or of a process
    run for a record)."""
    if task.status not in TERMINAL_TASK_STATUSES:
        return []
    if task.source_type == PROCESS_SOURCE:
        run = _context_run(task)
        step = run and next((item for item in run.steps if item.task == task), None)
        steps = [item for item in run.steps if item.task is not None] if step else []
    elif task.source_type == SOURCE_TYPE:
        step = FlowRunStep.objects.filter(task=task).first()
        steps = list(step.run.steps.select_related("task").order_by("position")) if step else []
    else:
        return []
    if step is None:
        return []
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
    if task.status not in TERMINAL_TASK_STATUSES:
        return None
    if task.source_type == PROCESS_SOURCE:
        run = _context_run(task)
    elif task.source_type == SOURCE_TYPE:
        run = FlowRun.objects.filter(pk=task.source_object_id).first()
    else:
        return None
    return completed_run_next(run, user) if run else None


def _context_run(task) -> RunView | None:
    """The run for a record a process task belongs to, or None (a process not run for a record)."""
    if not task.source_snapshot.get("context"):
        return None
    from governance.bpms_models import ProcessInstance

    instance = (
        ProcessInstance.objects.select_related("process", "deployment")
        .filter(pk=task.source_snapshot.get("instance"))
        .first()
    )
    return RunView(instance) if instance else None


def completed_run_next(run, user) -> dict | None:
    """What the record of a completed flow needs next, for a reader who sees it.

    A flow type may say it (``next_action(subject, user)``: an action with pending items carrying urls);
    otherwise the record itself is the next stop.
    """
    flow_type = run.flow if run.state == FlowRunState.COMPLETED else None
    subject = flow_type.model.objects.filter(pk=run.subject_id).first() if flow_type else None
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


def default_template(flow_type: str) -> FlowTemplate | None:
    return FlowTemplate.objects.filter(flow_type=flow_type, is_default=True, active=True).first()


def step_statistics(template: FlowTemplate, *, limit: int = 2000) -> dict[str, dict]:
    """Median and 80th percentile of the actual working days of each step code in finished runs: the flows'
    steps and the tasks of finished processes run for the same kind of record whose step was migrated from that
    code (``govtic:legacyCode``)."""
    from governance.bpms_models import ProcessDeployment, ProcessInstance, ProcessToken

    calendar = WorkCalendar.institutional()
    rows = (
        FlowRunStep.objects.filter(
            run__flow_type=template.flow_type,
            run__state=FlowRunState.COMPLETED,
            task__status=TaskStatus.DONE,
        )
        .order_by("-run__completed_on")
        .values_list("code", "started_on", "baseline_start", "task__closed_at")[:limit]
    )
    samples: dict[str, list[int]] = {}
    for code, started, baseline, closed_at in rows:
        closed = timezone.localdate(closed_at)
        begin = min(started or baseline, closed)
        samples.setdefault(code, []).append(max(calendar.duration(begin, closed), 1))
    tokens = list(
        ProcessToken.objects.filter(
            instance__context=template.flow_type,
            instance__state=ProcessInstance.State.COMPLETED,
            state=ProcessToken.State.DONE,
            left_at__isnull=False,
        )
        # Only the tokens of user and manual tasks (their coded ids, ``bpmn_ids.PREFIXES``) count towards the limit.
        .filter(Q(element_id__startswith="UT-") | Q(element_id__startswith="MT-"))
        .order_by("-left_at")
        .values_list("element_id", "instance__deployment_id", "entered_at", "left_at")[:limit]
    )
    graphs = ProcessDeployment.objects.only("graph").in_bulk({row[1] for row in tokens})
    for element, deployment, entered_at, left_at in tokens:
        code = graphs[deployment].graph["nodes"].get(element, {}).get("legacy_code")
        if code:
            begin, closed = timezone.localdate(entered_at), timezone.localdate(left_at)
            samples.setdefault(code, []).append(max(calendar.duration(min(begin, closed), closed), 1))
    result = {}
    for code, values in samples.items():
        values.sort()
        p80 = statistics.quantiles(values, n=5, method="inclusive")[3] if len(values) > 1 else values[0]
        result[code] = {"count": len(values), "median": statistics.median(values), "p80": round(p80, 1)}
    return result


# --- runs --------------------------------------------------------------------------------------


def can_operate(actor, flow_type, subject) -> bool:
    unit_id = flow_type.unit_id(subject) or ""
    return has_action_capability(
        actor, flow_type.operate_capability, "update", unit_id=str(unit_id)
    ) and flow_type.can_view(user=actor, subject=subject)


def require_operate(actor, flow_type, subject):
    if not can_operate(actor, flow_type, subject):
        raise PermissionDenied(gettext("You cannot operate flows for this record."))


def engine(flow_type_code: str) -> str:
    """The engine new flows of this kind of record start on (``settings.FLOW_ENGINE``); a kind not listed is
    legacy. What already runs on the other engine keeps running there until it ends."""
    return BPMS if settings.FLOW_ENGINE.get(flow_type_code) == BPMS else LEGACY


def legacy_types() -> list[tuple[str, str]]:
    """(code, label) of the kinds of record whose new flows still start from a template: the only ones new
    templates are for."""
    return [(code, label) for code, label in flow_type_choices() if engine(code) == LEGACY]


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
    """A run for a record of either engine, as pages and the records' services read it: a ``FlowRun``, or a
    process instance run for the record (``ProcessInstance.context``), in the flows' terms. ``url`` is where the
    run is followed: the flow's page, or the record's for an instance (its flow panel shows it to whoever reads
    the record; ``instance_url`` is the instance's page, for who reads the process)."""

    def __init__(self, source):
        self.source, self.pk = source, source.pk
        self.subject_id, self.target_date = source.subject_id, source.target_date
        self.projected_end = source.projected_end
        self.schedule_status = source.schedule_status or ScheduleStatus.ON_TRACK
        if isinstance(source, FlowRun):
            self.engine, self.flow_type_code, self.state = LEGACY, source.flow_type, source.state
            self.subject_label, self.started_on = source.subject_label, source.started_on
            self.safety_margin_days = source.safety_margin_days
            self.completed_on = source.completed_on
        else:
            self.engine, self.flow_type_code = BPMS, source.context
            self.state = _INSTANCE_STATES.get(source.state, source.state)
            if self.state not in FlowRunState.values:  # terminated or failed
                self.state = FlowRunState.CANCELLED
            self.subject_label, self.started_on = source.business_key, source.started_on
            self.safety_margin_days = source.deployment.graph.get("margin") or 0
            self.completed_on = None  # its projected end is its end once completed

    @property
    def unit(self):
        """Where it runs: a flow's record unit, an instance's unit."""
        return self.source.unit

    @property
    def flow(self):
        return get_flow_type(self.flow_type_code)

    @cached_property
    def label(self) -> str:
        return str(self.source.template) if self.engine == LEGACY else self.source.process.name

    @cached_property
    def url(self) -> str:
        if self.engine == LEGACY:
            return reverse("management:flow-run-detail", args=[self.pk])
        from governance.services.bpms_engine import context_subject

        subject = context_subject(self.source)
        return self.flow.url(subject) if subject is not None else ""

    @property
    def instance_url(self) -> str:
        return reverse("management:process-instance-detail", args=[self.pk]) if self.engine == BPMS else ""

    def get_state_display(self):
        return FlowRunState(self.state).label

    def get_schedule_status_display(self):
        return ScheduleStatus(self.schedule_status).label

    @cached_property
    def steps(self) -> list:
        """Its steps by planned start: a flow's ``FlowRunStep``; an instance's ``StepView`` (task dates)."""
        if self.engine == LEGACY:
            return list(self.source.steps.select_related("task").order_by("projected_start", "position"))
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
    """The flow running for a record, of either engine (one at most)."""
    from governance.bpms_models import OPEN_STATES

    run = (
        FlowRun.objects.filter(
            flow_type=flow_type_code, subject_id=str(subject_id), state=FlowRunState.RUNNING
        )
        .select_related("template")
        .first()
        or _instances(flow_type_code, subject_id).filter(state__in=OPEN_STATES).first()
    )
    return RunView(run) if run else None


def latest_run(flow_type_code: str, subject_id) -> RunView | None:
    """The running flow of a record, else its latest one, of either engine (on the day a kind switches engine,
    the later started wins)."""
    from governance.bpms_models import OPEN_STATES

    runs = FlowRun.objects.filter(flow_type=flow_type_code, subject_id=str(subject_id)).select_related(
        "template"
    )
    if running := runs.filter(state=FlowRunState.RUNNING).first():
        return RunView(running)
    instance = _instances(flow_type_code, subject_id).order_by("-started_at", "-pk").first()
    if instance is not None and instance.state in OPEN_STATES:
        return RunView(instance)  # one open flow per record: the latest instance is the open one
    # Same-day runs: the latest created wins, so a completed run outranks the cancelled one before it.
    run = runs.order_by("-started_on", "-created_at").first()
    if instance is not None and (run is None or instance.started_at > run.created_at):
        return RunView(instance)
    return RunView(run) if run else None


def completed_for(flow_type_code: str, subject_id, target) -> bool:
    """Whether a flow of either engine completed for the record against this very target date."""
    from governance.bpms_models import ProcessInstance

    return (
        FlowRun.objects.filter(
            flow_type=flow_type_code,
            subject_id=str(subject_id),
            state=FlowRunState.COMPLETED,
            target_date=target,
        ).exists()
        or _instances(flow_type_code, subject_id)
        .filter(state=ProcessInstance.State.COMPLETED, target_date=target)
        .exists()
    )


def has_default(flow_type_code: str, subject=None) -> bool:
    """Whether new flows of this kind (for ``subject``) have what to start on their engine: a default template,
    or a default process (that serves the record's unit)."""
    if engine(flow_type_code) == BPMS:
        process = _serving_process(flow_type_code)
        return process is not None and (
            subject is None or _served(process, get_flow_type(flow_type_code), subject)
        )
    return default_template(flow_type_code) is not None


def _record(run, actor, action, **metadata):
    from core.review import record_transition

    record_transition(run, actor, action, metadata=metadata)


def template_administrators() -> list[str]:
    """Who can change flow templates (Settings → Configurable flows), by name."""
    from .permissions import eligible_users

    # ponytail: the first five; a long list helps nobody pick whom to ask.
    people = eligible_users(set(), capability=CapabilityCode.SETTINGS_FLOWS_MANAGE, action="update")[:5]
    return [person_label(user) for user in people]


def _require_executors(steps, unit_id) -> None:
    """A step assigned to someone who cannot carry it out would stall the flow without a message."""
    for step in steps:
        person, unit = step.assignee, step.unit_id or unit_id
        if person is None or not unit:
            continue
        if not person.is_active or not has_action_capability(
            person, CapabilityCode.TASKS_MANAGE, "execute", unit_id=str(unit)
        ):
            # The starter rarely edits templates: name who can (R3-PROC-02).
            names = ", ".join(template_administrators())
            message = (
                gettext(
                    'Step "{step}" is assigned to {person}, who is inactive or cannot carry out tasks in this unit. '
                    "Ask an administrator (Settings → Configurable flows): {names}."
                )
                if names
                else gettext(
                    'Step "{step}" is assigned to {person}, who is inactive or cannot carry out tasks in this unit. '
                    "Ask an administrator to change it in Settings → Configurable flows."
                )
            )
            raise ValidationError(message.format(step=step.title, person=person_label(person), names=names))


@transaction.atomic
def start_run(*, actor, flow_type_code, subject, template=None, target_date=None, today=None):
    """Starts the flow of a record on its kind's engine (``engine``): a ``FlowRun`` from ``template`` (else the
    default one), or the kind's default process (``bpms_engine.start_in_context``, which returns its instance and
    starts today). Either refuses while a flow of either engine runs for the record."""
    if engine(flow_type_code) == BPMS:
        return _start_process(actor, flow_type_code, subject, target_date)
    lock_graph()
    flow_type = get_flow_type(flow_type_code)
    if flow_type is None:
        raise ValidationError(gettext("Unknown flow type."))
    subject = flow_type.model.objects.select_for_update().get(pk=subject.pk)
    require_operate(actor, flow_type, subject)
    if not flow_type.is_open(subject):
        raise ValidationError(gettext("This record no longer accepts a flow."))
    if running_run(flow_type.code, subject.pk):
        raise ValidationError(gettext("A flow is already running for this record."))
    template = template or default_template(flow_type.code)
    if template is None or not template.active or template.flow_type != flow_type.code:
        raise ValidationError(gettext("Select an active template of this flow type."))
    definitions = template_definitions(template)
    steps = list(template.steps.select_related("assignee", "task_template"))
    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    dates = plan(definitions, start=today, today=today, calendar=calendar)
    target_date = target_date or flow_type.target_date(subject)
    projected_end = max(end for _start, end in dates.values())
    unit_id = flow_type.unit_id(subject)
    _require_executors(steps, unit_id)
    try:
        with transaction.atomic():
            run = FlowRun.objects.create(
                template=template,
                flow_type=flow_type.code,
                subject_id=str(subject.pk),
                subject_label=str(subject)[:240],
                unit_id=unit_id,
                owner=actor,
                started_on=today,
                target_date=target_date,
                safety_margin_days=template.safety_margin_days,
                baseline_end=projected_end,
                projected_end=projected_end,
                projected_on=today,
                schedule_status=schedule_status(
                    projected_end, target_date, template.safety_margin_days, calendar
                ),
            )
    except IntegrityError as exc:
        raise ValidationError(gettext("A flow is already running for this record.")) from exc
    from .services import upsert_source_task

    # Tasks open at the record (the flow run is reachable from its panel there).
    url = flow_type.url(subject)
    rows = []
    for number, (step, definition) in enumerate(zip(steps, definitions, strict=True), 1):
        begin, finish = dates[step.code]
        task, _ = upsert_source_task(
            SourceTaskSpec(
                source_type=SOURCE_TYPE,
                source_object_id=str(run.pk),
                responsibility_key=step.code,
                title=f"{step.title} · {run.subject_label}",
                description=step.description
                or (step.task_template.task_description if step.task_template_id else "")
                or format_lazy(
                    gettext_lazy("Step {value0} of {value1} of the flow {value2} for {value3}."),
                    value0=number,
                    value1=len(steps),
                    value2=template.name,
                    # The sentence ends with its own period: "… Ltd." must not read "Ltd.." (FIN-10).
                    value3=run.subject_label.rstrip("."),
                ),
                unit_id=str(step.unit_id or unit_id) if (step.unit_id or unit_id) else None,
                assignee_id=step.assignee_id,
                required_role_id=step.required_role_id,
                required_capability_id=step.required_capability_id,
                source_url=url,
                start_date=begin,
                due_date=finish,
                snapshot={"flow_type": flow_type.code, "template": str(template.pk), "step": step.code},
                **(
                    {
                        "template_id": str(step.task_template_id),
                        "custom_values": step.custom_values,
                        "priority": step.task_template.priority,
                        "kind": step.task_template.kind,
                    }
                    if step.task_template_id
                    else {}
                ),
            ),
            actor=actor,
        )
        rows.append(
            FlowRunStep(
                run=run,
                code=step.code,
                position=step.position,
                title=step.title,
                duration_days=step.duration_days,
                predecessor_codes=list(definition.predecessors),
                task=task,
                baseline_start=begin,
                baseline_end=finish,
                projected_start=begin,
                projected_end=finish,
            )
        )
    FlowRunStep.objects.bulk_create(rows)
    flow_type.on_start(run, actor=actor)
    _record(run, actor, "FLOW_STARTED", template=str(template.pk), subject=run.subject_id)
    return run


def _start_process(actor, flow_type_code, subject, target_date):
    from governance.services.bpms_engine import default_process, start_in_context

    process = default_process(flow_type_code)
    if process is None:
        raise ValidationError(
            gettext("No process runs for this kind of record by default, so its flow cannot be started yet.")
        )
    return start_in_context(actor, process, flow_type_code, subject, target_date=target_date)


def _actual(step: FlowRunStep, today: date) -> tuple[StepActual, date | None]:
    """The step's actual dates and the started_on value it should now persist."""
    task = step.task
    started = step.started_on
    if task.status == TaskStatus.TODO:
        started = None
    elif started is None:
        started = today if task.status not in TERMINAL_TASK_STATUSES else None
    closed = (
        timezone.localdate(task.closed_at)
        if task.status in TERMINAL_TASK_STATUSES and task.closed_at
        else None
    )
    return StepActual(started, closed), started


def reproject(run: FlowRun | str, *, today=None, calendar=None, notify_changes=True) -> FlowRun:
    """Recompute a running flow from its tasks; writes only rows whose dates changed."""
    today = today or timezone.localdate()
    calendar = calendar or WorkCalendar.institutional()
    with transaction.atomic():
        run = FlowRun.objects.select_for_update().get(pk=getattr(run, "pk", run))
        if run.state != FlowRunState.RUNNING:
            return run
        steps = list(run.steps.select_related("task").order_by("position"))
        if all(step.task.status == TaskStatus.CANCELLED for step in steps):
            _mark_cancelled(run, None, gettext("Every step was cancelled."))
            return run
        actuals, started = {}, {}
        for step in steps:
            actuals[step.code], started[step.code] = _actual(step, today)
        dates = plan(
            run_definitions(steps), start=run.started_on, today=today, calendar=calendar, actuals=actuals
        )
        changed_steps, changed_tasks = [], []
        for step in steps:
            begin, finish = dates[step.code]
            if (step.projected_start, step.projected_end, step.started_on) != (
                begin,
                finish,
                started[step.code],
            ):
                step.projected_start, step.projected_end, step.started_on = begin, finish, started[step.code]
                changed_steps.append(step)
            task = step.task
            if task.status not in TERMINAL_TASK_STATUSES and (task.start_date, task.due_date) != (
                begin,
                finish,
            ):
                task.start_date, task.due_date = begin, finish
                changed_tasks.append(task)
        if changed_steps:
            FlowRunStep.objects.bulk_update(changed_steps, ["projected_start", "projected_end", "started_on"])
        if changed_tasks:
            Task.objects.bulk_update(changed_tasks, ["start_date", "due_date"])
        previous = run.schedule_status
        run.projected_end = max(end for _start, end in dates.values())
        run.projected_on = today
        run.last_error = ""
        if all(step.task.status in TERMINAL_TASK_STATUSES for step in steps):
            run.state = FlowRunState.COMPLETED
            run.completed_on = max((a.closed_on for a in actuals.values() if a.closed_on), default=today)
            run.schedule_status = schedule_status(run.completed_on, run.target_date, 0, calendar)
        else:
            run.schedule_status = schedule_status(
                run.projected_end, run.target_date, run.safety_margin_days, calendar
            )
        run.save(
            update_fields=[
                "projected_end",
                "projected_on",
                "schedule_status",
                "state",
                "completed_on",
                "last_error",
                "updated_at",
            ]
        )
        if run.state == FlowRunState.COMPLETED:
            if run.flow is not None:
                run.flow.on_complete(run, actor=None)
            _record(run, None, "FLOW_COMPLETED", completed_on=run.completed_on.isoformat())
        elif notify_changes and _worse(run.schedule_status, previous):
            _notify_status(run)
    return run


_SEVERITY = {ScheduleStatus.ON_TRACK: 0, ScheduleStatus.AT_RISK: 1, ScheduleStatus.LATE: 2}


def _worse(current, previous) -> bool:
    return _SEVERITY[current] > _SEVERITY[previous]


def _recipients(run):
    flow_type = run.flow
    people = {run.owner}
    if flow_type is not None:
        subject = flow_type.model.objects.filter(pk=run.subject_id).first()
        if subject is not None:
            people.update(flow_type.recipients(subject))
    return people


def _notify_status(run):
    from core.review import notify

    late = run.schedule_status == ScheduleStatus.LATE
    title = format_lazy(
        gettext_lazy("Flow late: {value0}") if late else gettext_lazy("Flow at risk: {value0}"),
        value0=run.subject_label,
    )
    message = format_lazy(
        gettext_lazy("Projected end {value0}; target {value1}."),
        value0=localized_date(run.projected_end),
        value1=localized_date(run.target_date) if run.target_date else "—",
    )
    for person in _recipients(run):
        notify(
            person,
            key=f"work:flow:{run.pk}:{run.schedule_status}:{run.projected_end}:{person.pk}",
            title=title,
            message=message,
            link=reverse("management:flow-run-detail", args=[run.pk]),
            severity=NotificationSeverity.CRITICAL if late else NotificationSeverity.WARNING,
        )


@transaction.atomic
def cancel_run(run: FlowRun, *, actor=None, reason="") -> bool:
    from .services import close_source_task

    run = FlowRun.objects.select_for_update().get(pk=run.pk)
    if run.state != FlowRunState.RUNNING:
        return False
    for key in run.steps.values_list("task__source_key", flat=True):
        close_source_task(source_key=key, cancelled=True, actor=actor)
    _mark_cancelled(run, actor, reason)
    return True


def _mark_cancelled(run, actor, reason):
    run.state = FlowRunState.CANCELLED
    run.save(update_fields=["state", "updated_at"])
    if run.flow is not None:
        run.flow.on_cancel(run, actor=actor)
    _record(run, actor, "FLOW_CANCELLED", reason=reason)


def cancel_for_subject(flow_type_code: str, subject_id, *, actor=None, reason="") -> bool:
    """Cancels the flow running for a record, of either engine, as the record's own service decides (it closed,
    it was cancelled): no permission check of its own."""
    run = running_run(flow_type_code, subject_id)
    if run is None:
        return False
    if run.engine == BPMS:
        from governance.services.bpms_engine import end_for_record

        return end_for_record(run.source, actor=actor, reason=reason)
    return cancel_run(run.source, actor=actor, reason=reason)


def request_cancel_for_subject(actor, flow_type, subject, reason: str) -> bool:
    """Who operates the record's flows cancels the one running for it, of either engine, from the record."""
    require_operate(actor, flow_type, subject)
    if not reason.strip():
        raise ValidationError(gettext("Explain why the flow is cancelled."))
    return cancel_for_subject(flow_type.code, subject.pk, actor=actor, reason=reason.strip())


def request_cancel(actor, run: FlowRun, reason: str):
    flow_type = run.flow
    subject = flow_type.model.objects.filter(pk=run.subject_id).first() if flow_type else None
    if subject is None:
        raise PermissionDenied
    require_operate(actor, flow_type, subject)
    if not reason.strip():
        raise ValidationError(gettext("Explain why the flow is cancelled."))
    return cancel_run(run, actor=actor, reason=reason.strip())


# --- task hook ---------------------------------------------------------------------------------


def schedule_reprojection(task: Task) -> None:
    """Called after a flow task is saved; reprojects once, after the task's transaction commits."""
    run_id = task.source_object_id

    def run_now():
        try:
            reproject(run_id)
        except Exception:
            logger.exception("Flow reprojection failed: %s", run_id)
            FlowRun.objects.filter(pk=run_id).update(
                last_error=gettext("Reprojection failed. It will be retried by the daily job."),
                projected_on=None,
            )

    transaction.on_commit(run_now)


# --- daily job ---------------------------------------------------------------------------------


def _reconcile(runs: list[FlowRun]) -> set:
    """Cancel runs whose subject disappeared or closed; returns the cancelled ids."""
    cancelled = set()
    by_type: dict[str, list[FlowRun]] = {}
    for run in runs:
        by_type.setdefault(run.flow_type, []).append(run)
    for code, items in by_type.items():
        flow_type = get_flow_type(code)
        if flow_type is None:
            continue
        subjects = {
            str(s.pk): s for s in flow_type.model.objects.filter(pk__in=[r.subject_id for r in items])
        }
        for run in items:
            subject = subjects.get(run.subject_id)
            if subject is None or not flow_type.is_open(subject):
                cancel_run(run, reason=gettext("The record was closed."))
                cancelled.add(run.pk)
    return cancelled


def project_all(*, today=None) -> dict:
    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    result = {"projected": 0, "cancelled": 0, "failures": 0}
    pending = FlowRun.objects.filter(state=FlowRunState.RUNNING).exclude(projected_on=today).order_by("pk")
    last = None
    while True:
        batch = list((pending.filter(pk__gt=last) if last else pending)[:BATCH_SIZE])
        if not batch:
            break
        last = batch[-1].pk
        cancelled = _reconcile(batch)
        result["cancelled"] += len(cancelled)
        for run in batch:
            if run.pk in cancelled:
                continue
            try:
                reproject(run.pk, today=today, calendar=calendar)
                result["projected"] += 1
            except Exception as exc:
                logger.exception("Flow reprojection failed: %s", run.pk)
                message = (
                    " ".join(exc.messages)
                    if isinstance(exc, ValidationError)
                    else gettext("Reprojection failed. Review the processing log.")
                )
                FlowRun.objects.filter(pk=run.pk).update(last_error=message)
                result["failures"] += 1
    return result


def _start_plan(flow_type_code):
    """(working days of the longest path, safety margin, notice key prefix) of what new flows of this kind start
    on its engine: the default template, or the default process; None without one."""
    if engine(flow_type_code) == BPMS:
        from governance.services import bpms_plan
        from governance.services.bpms_engine import default_process, live_deployment

        process = default_process(flow_type_code)
        if process is None:
            return None
        graph = live_deployment(process).graph
        return longest_path_days(bpms_plan.definitions(graph)), graph.get("margin") or 0, "bpms:context-start"
    template = default_template(flow_type_code)
    if template is None:
        return None
    return longest_path_days(template_definitions(template)), template.safety_margin_days, "work:flow-start"


def _running_subjects(flow_type_code) -> list:
    """The records a flow of either engine runs for."""
    from governance.bpms_models import OPEN_STATES, ProcessInstance

    return [
        *FlowRun.objects.filter(flow_type=flow_type_code, state=FlowRunState.RUNNING).values_list(
            "subject_id", flat=True
        ),
        *ProcessInstance.objects.filter(context=flow_type_code, state__in=OPEN_STATES).values_list(
            "subject_id", flat=True
        ),
    ]


def start_deadline(flow_type, subject, calendar) -> date | None:
    """The latest start of the record's flow on its kind's engine, or None (no default, no target date)."""
    target = flow_type.target_date(subject)
    found = _start_plan(flow_type.code) if target else None
    if found is None:
        return None
    days, margin, _prefix = found
    return latest_start(target, days, margin, calendar)


def _serving_process(flow_type_code):
    """The default process new flows of a kind on the process engine start, else None (a template's serve all)."""
    if engine(flow_type_code) != BPMS:
        return None
    from governance.services.bpms_engine import default_process

    return default_process(flow_type_code)


def _served(process, flow_type, subject) -> bool:
    """A record outside the unit line of its kind's default process can't start it: no start alert either."""
    from governance.services.bpms_engine import serves

    return process is None or serves(process, flow_type, subject)


def start_alerts(*, today=None, engine_code=LEGACY) -> dict:
    """Warn the people responsible for subjects that must start a flow soon (or already should have), for the
    kinds whose flows start on ``engine_code``: each kind is warned by the daily job of one engine only."""
    from core.review import notify

    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    created = 0
    for code, flow_type in flow_types().items():
        found = _start_plan(code) if engine(code) == engine_code else None
        if found is None:
            continue
        days, margin, prefix = found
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
                key = f"{prefix}:{code}:{subject.pk}:{deadline}:{milestone}:{person.pk}"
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
    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    rows = []
    for code, flow_type in flow_types().items():
        found = _start_plan(code)
        if found is None:
            continue
        days, margin, _prefix = found
        process = _serving_process(code)
        horizon = calendar.add(today, days + margin)
        subjects = flow_type.pending_start(horizon)
        if subjects is None:
            continue
        for subject in subjects.exclude(pk__in=_running_subjects(code)).iterator(chunk_size=BATCH_SIZE):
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


def _visible_subjects(user, queryset, kind_field):
    """``queryset`` (flow runs or process instances, by ``subject_id``) narrowed to the records the user may
    read (each kind's ``visible_subjects``)."""
    postgres = connection.vendor == "postgresql"
    condition = Q(pk__in=[])
    for code, flow_type in flow_types().items():
        subjects = flow_type.visible_subjects(user)
        if postgres:  # uuid::varchar is str(uuid), so the database compares them
            match = Q(subject_id__in=subjects.annotate(_subject=Cast("pk", CharField())).values("_subject"))
        else:  # SQLite stores UUIDs as their hex digits, without dashes
            match = Q(_subject_hex__in=subjects.values("pk"))
        condition |= Q(**{kind_field: code}) & match
    if not postgres:
        queryset = queryset.annotate(_subject_hex=Replace("subject_id", Value("-"), Value("")))
    return queryset.filter(condition)


def subject_visible_runs(user):
    """Runs whose subject the user may read (the flow type's ``visible_subjects``)."""
    return _visible_subjects(user, FlowRun.objects.all(), "flow_type")


def visible_instances(user):
    """Process instances run for a record the Flows list shows the user, scoped as ``visible_runs``: those the
    user started or whose unit the user reads with the kind's operate capability, of records the user may read
    (switching a kind's engine changes no row's readers)."""
    from governance.bpms_models import ProcessInstance

    condition = Q(started_by=user)
    for code, flow_type in flow_types().items():
        scoped = authorized_queryset(
            ProcessInstance.objects.filter(context=code),
            user,
            field="unit_id",
            capability=flow_type.operate_capability,
        )
        condition |= Q(pk__in=scoped.values("pk"))
    return _visible_subjects(user, ProcessInstance.objects.exclude(context=""), "context").filter(condition)


# A flow state filter in terms of process instance states.
INSTANCE_STATES = {
    FlowRunState.RUNNING: ("RUNNING", "SUSPENDED"),
    FlowRunState.COMPLETED: ("COMPLETED",),
    FlowRunState.CANCELLED: ("TERMINATED", "FAILED"),
}


def listed(runs, instances):
    """Flow runs and process instances run for a record, as one list ordered by projected end: a lazy union
    of their keys, a page of which ``views`` turns into ``RunView``."""
    keys = ("projected_end", "pk")
    legacy = runs.order_by().values_list(*keys).annotate(engine=Value(LEGACY, output_field=CharField()))
    bpms = instances.order_by().values_list(*keys).annotate(engine=Value(BPMS, output_field=CharField()))
    # Without a projection yet, last on both databases (PostgreSQL would put nulls first descending only).
    return legacy.union(bpms, all=True).order_by(F("projected_end").asc(nulls_last=True), "pk")


def views(rows) -> list[RunView]:
    """The ``RunView`` of each (projected end, pk, engine) row of ``listed``, in order."""
    from governance.bpms_models import ProcessInstance

    wanted = {engine: [pk for _end, pk, kind in rows if kind == engine] for engine in (LEGACY, BPMS)}
    instances = ProcessInstance.objects.select_related("process", "deployment", "unit").in_bulk(wanted[BPMS])
    by_kind = {}
    for instance in instances.values():
        by_kind.setdefault(instance.context, []).append(instance)
    for code, items in by_kind.items():  # their records, one query per kind (``RunView.url``)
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
    found = {**FlowRun.objects.select_related("template", "unit").in_bulk(wanted[LEGACY]), **instances}
    return [RunView(found[pk]) for _end, pk, _kind in rows if pk in found]


def visible_runs(user):
    """Runs the user owns or whose unit the user reads with the flow type's capability, of subjects
    the user may read."""
    condition = Q(owner=user)
    for code, flow_type in flow_types().items():
        scoped = authorized_queryset(
            FlowRun.objects.filter(flow_type=code),
            user,
            field="unit_id",
            capability=flow_type.operate_capability,
        )
        condition |= Q(pk__in=scoped.values("pk"))
    return subject_visible_runs(user).filter(condition)
