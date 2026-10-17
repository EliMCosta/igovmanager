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
from .flow_types import flow_types, get_flow_type
from .models import TERMINAL_TASK_STATUSES, Task, TaskStatus
from .project_services import WorkCalendar, lock_graph

logger = logging.getLogger(__name__)

SOURCE_TYPE = "work.flowrun"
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
) -> dict[str, tuple[date, date]]:
    """Start and end of every step; O(steps + dependencies)."""
    actuals = actuals or {}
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


@transaction.atomic
def save_template(template: FlowTemplate, rows: list[dict], *, deleted=()) -> FlowTemplate:
    """Persist a template and its steps; ``rows`` carry ``instance`` and raw ``predecessors``."""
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
    """Open steps the closed ``task`` made ready: every step they wait for is closed."""
    if task.status not in TERMINAL_TASK_STATUSES or task.source_type != SOURCE_TYPE:
        return []
    step = FlowRunStep.objects.filter(task=task).first()
    if step is None:
        return []
    steps = list(step.run.steps.select_related("task").order_by("position"))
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
    if task.source_type != SOURCE_TYPE or task.status not in TERMINAL_TASK_STATUSES:
        return None
    run = FlowRun.objects.filter(pk=task.source_object_id).first()
    return completed_run_next(run, user) if run else None


def completed_run_next(run: FlowRun, user) -> dict | None:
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


def require_flow_order(task: Task) -> None:
    """A flow step starts or finishes only after the steps it depends on are closed."""
    if pending := list(pending_flow_steps(task).values_list("title", flat=True)):
        raise ValidationError(
            gettext("Finish the previous flow steps first: {steps}.").format(steps=", ".join(pending))
        )


def default_template(flow_type: str) -> FlowTemplate | None:
    return FlowTemplate.objects.filter(flow_type=flow_type, is_default=True, active=True).first()


def step_statistics(template: FlowTemplate, *, limit: int = 2000) -> dict[str, dict]:
    """Median and 80th percentile of the actual working days of each step code in finished runs."""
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


def running_run(flow_type_code: str, subject_id) -> FlowRun | None:
    return FlowRun.objects.filter(
        flow_type=flow_type_code, subject_id=str(subject_id), state=FlowRunState.RUNNING
    ).first()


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
def start_run(*, actor, flow_type_code, subject, template=None, target_date=None, today=None) -> FlowRun:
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
    run = running_run(flow_type_code, subject_id)
    return cancel_run(run, actor=actor, reason=reason) if run else False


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


def start_deadline(flow_type, template, subject, calendar) -> date | None:
    target = flow_type.target_date(subject)
    if target is None:
        return None
    days = longest_path_days(template_definitions(template))
    return latest_start(target, days, template.safety_margin_days, calendar)


def start_alerts(*, today=None) -> dict:
    """Warn the people responsible for subjects that must start a flow soon (or already should have)."""
    from core.review import notify

    today = today or timezone.localdate()
    calendar = WorkCalendar.institutional()
    created = 0
    for code, flow_type in flow_types().items():
        template = default_template(code)
        if template is None:
            continue
        days = longest_path_days(template_definitions(template))
        horizon = calendar.add(today, days + template.safety_margin_days + max(START_ALERT_DAYS))
        subjects = flow_type.pending_start(horizon)
        if subjects is None:
            continue
        running = FlowRun.objects.filter(flow_type=code, state=FlowRunState.RUNNING).values_list(
            "subject_id", flat=True
        )
        for subject in subjects.exclude(pk__in=list(running)).iterator(chunk_size=BATCH_SIZE):
            target = flow_type.target_date(subject)
            if target is None:
                continue
            deadline = latest_start(target, days, template.safety_margin_days, calendar)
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
                key = f"work:flow-start:{code}:{subject.pk}:{deadline}:{milestone}:{person.pk}"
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
                        value1=template.safety_margin_days,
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
        template = default_template(code)
        if template is None:
            continue
        days = longest_path_days(template_definitions(template))
        horizon = calendar.add(today, days + template.safety_margin_days)
        subjects = flow_type.pending_start(horizon)
        if subjects is None:
            continue
        running = FlowRun.objects.filter(flow_type=code, state=FlowRunState.RUNNING).values_list(
            "subject_id", flat=True
        )
        for subject in subjects.exclude(pk__in=list(running)).iterator(chunk_size=BATCH_SIZE):
            target = flow_type.target_date(subject)
            if target is None:
                continue
            deadline = latest_start(target, days, template.safety_margin_days, calendar)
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


def subject_visible_runs(user):
    """Runs whose subject the user may read (the flow type's ``visible_subjects``)."""
    postgres = connection.vendor == "postgresql"
    condition = Q(pk__in=[])
    for code, flow_type in flow_types().items():
        subjects = flow_type.visible_subjects(user)
        if postgres:  # uuid::varchar is str(uuid), so the database compares them
            match = Q(subject_id__in=subjects.annotate(_subject=Cast("pk", CharField())).values("_subject"))
        else:  # SQLite stores UUIDs as their hex digits, without dashes
            match = Q(_subject_hex__in=subjects.values("pk"))
        condition |= Q(flow_type=code) & match
    runs = FlowRun.objects.all()
    if not postgres:
        runs = runs.annotate(_subject_hex=Replace("subject_id", Value("-"), Value("")))
    return runs.filter(condition)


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
