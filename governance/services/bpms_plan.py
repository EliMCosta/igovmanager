"""Planned steps of a list-of-steps instance (``ProcessInstance.planned``): every step's task exists from the
start, dated by the plan, and the instance's end is projected against its target date.

The scheduling rule is the configurable flows' (``work.flows.plan``): finish to start, in working days of the
project's calendar for a project instance, else the institutional one; a step lasts its planned duration (one
day without one), a done step keeps its actual dates and an open one starts no earlier than today. Each step's
task exists from the start unless its performer can't be resolved yet: its token's arrival makes that one.
"""

import logging

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy

from core.localization import localized_date
from core.models import Notification, NotificationSeverity
from governance.bpms_models import OPEN_STATES, ProcessInstance
from governance.services.bpm_steps import step_predecessors
from work.adapters import PROJECT_DATES
from work.flow_models import ScheduleStatus
from work.flows import (
    BATCH_SIZE,
    START_ALERT_DAYS,
    StepActual,
    StepDefinition,
    latest_start,
    longest_path_days,
    plan,
    schedule_status,
)
from work.models import TERMINAL_TASK_STATUSES, Task, TaskStatus
from work.project_services import WorkCalendar, lock_graph

logger = logging.getLogger(__name__)
SOURCE = "governance.processtoken"


def definitions(graph):
    """The steps of a list-of-steps graph as the flows plan them."""
    nodes = graph["nodes"]
    return [
        StepDefinition(ident, max(nodes[ident].get("duration") or 1, 1), tuple(before))
        for ident, before in step_predecessors(graph).items()
    ]


def calendar(instance):
    return WorkCalendar(instance.project) if instance.project_id else WorkCalendar.institutional()


def first_day(instance):
    """The day its first steps may start: its start, not before its project's."""
    day = timezone.localdate(instance.started_at)
    if instance.project_id and instance.project.planned_start:
        day = max(day, instance.project.planned_start)
    return day


def tasks(instance):
    """{step id: its latest task} (a retried step has a new task)."""
    found = Task.objects.filter(source_type=SOURCE, source_snapshot__instance=str(instance.pk))
    return {task.source_key.rsplit(":", 1)[-1]: task for task in found.order_by("created_at", "pk")}


def _actual(task, today):
    if task is None or task.status == TaskStatus.TODO:
        return StepActual()
    if task.status in TERMINAL_TASK_STATUSES:
        closed = timezone.localdate(task.closed_at) if task.closed_at else today
        return StepActual(min(task.start_date or closed, closed), closed)
    return StepActual(min(task.start_date or today, today))


def dates(instance, found=None, *, today=None):
    """{step id: (start, end)} of the plan as of ``today``."""
    today = today or timezone.localdate()
    found = tasks(instance) if found is None else found
    return plan(
        definitions(instance.deployment.graph),
        start=first_day(instance),
        today=today,
        calendar=calendar(instance),
        actuals={ident: _actual(task, today) for ident, task in found.items()},
        # The dates its project planned for a step not started yet hold, and the steps after it follow them.
        fixed={
            ident: (task.start_date, task.due_date)
            for ident, task in found.items()
            if task.status == TaskStatus.TODO
            and task.source_snapshot.get(PROJECT_DATES)
            and task.start_date
            and task.due_date
        },
    )


def _apply_plan(task, start, due):
    """Moves a planned task to its planned dates; True when they changed. The one place reprojection dates a
    task: never one whose project planned its dates."""
    if task.source_snapshot.get(PROJECT_DATES) or (task.start_date, task.due_date) == (start, due):
        return False
    task.start_date, task.due_date = start, due
    return True


def _project(instance, planned):
    instance.projected_end = max((end for _start, end in planned.values()), default=None)
    instance.schedule_status = schedule_status(
        instance.projected_end,
        instance.target_date,
        instance.deployment.graph.get("margin") or 0,  # at risk within its safety margin
        calendar(instance),
    )


def started(instance, planned):
    """The baseline and first projection of an instance whose steps were just planned (``planned``)."""
    _project(instance, planned)
    instance.baseline_end = instance.projected_end
    instance.save(update_fields=["baseline_end", "projected_end", "schedule_status", "updated_at"])


def finished(instance):
    """A completed instance ends on its last day, against its target."""
    if instance.state == ProcessInstance.State.COMPLETED:
        instance.projected_end = timezone.localdate(instance.ended_at)
        instance.schedule_status = schedule_status(
            instance.projected_end, instance.target_date, 0, calendar(instance)
        )
        instance.save(update_fields=["projected_end", "schedule_status", "updated_at"])


def reproject(instance_id, *, today=None):
    """Re-dates the tasks of the steps a running planned instance has not reached (a reached step's task keeps
    the dates its arrival gave: its Due in, else its planned end) and projects its end; writes only what
    changed."""
    today = today or timezone.localdate()
    with transaction.atomic():
        lock_graph()  # graph, then the instance, as the engine
        instance = (
            ProcessInstance.objects.select_for_update()
            .select_related("deployment", "project")
            .filter(pk=instance_id, planned=True, state=ProcessInstance.State.RUNNING)
            .first()
        )
        if instance is None:
            return None
        found = tasks(instance)
        planned = dates(instance, found, today=today)
        changed = [
            task
            for ident, task in found.items()
            if task.source_snapshot.get("planned") and ident in planned and _apply_plan(task, *planned[ident])
        ]
        if changed:
            Task.objects.bulk_update(changed, ["start_date", "due_date"])
        previous = (instance.projected_end, instance.schedule_status)
        _project(instance, planned)
        if (instance.projected_end, instance.schedule_status) != previous:
            instance.save(update_fields=["projected_end", "schedule_status", "updated_at"])
        if instance.context and SEVERITY[instance.schedule_status] > SEVERITY.get(previous[1], 0):
            _notify_status(instance)
    return instance


SEVERITY = {ScheduleStatus.ON_TRACK: 0, ScheduleStatus.AT_RISK: 1, ScheduleStatus.LATE: 2}


def _notify_status(instance):
    """An instance run for a record got at risk or late: its starter and the record's people are told, as of a
    configurable flow (once per status and projected end)."""
    from core.review import notify
    from governance.services.bpms_engine import context_subject, context_type

    flow_type, subject = context_type(instance), context_subject(instance)
    if subject is None:
        return
    late = instance.schedule_status == ScheduleStatus.LATE
    title = format_lazy(
        gettext_lazy("Flow late: {value0}") if late else gettext_lazy("Flow at risk: {value0}"),
        value0=instance.title,
    )
    message = format_lazy(
        gettext_lazy("Projected end {value0}; target {value1}."),
        value0=localized_date(instance.projected_end),
        value1=localized_date(instance.target_date) if instance.target_date else "—",
    )
    people = {instance.started_by, *flow_type.recipients(subject)} - {None}
    for person in people:
        notify(
            person,
            key=f"bpms:context:{instance.pk}:{instance.schedule_status}:{instance.projected_end}:{person.pk}",
            title=title,
            message=message,
            link=flow_type.url(subject),
            severity=NotificationSeverity.CRITICAL if late else NotificationSeverity.WARNING,
        )


def context_start_alerts(*, today=None):
    """Warn the people of the records that must start their flow soon (30, 7 and 0 days before the latest start,
    and once late), when a process runs for their kind by default: its longest path of steps and its safety
    margin before the record's target, as ``work.flows.start_alerts`` does with a default flow template."""
    from core.review import notify
    from governance.services.bpms_engine import default_process, live_deployment
    from work.flow_models import FlowRun, FlowRunState
    from work.flow_types import flow_types

    today = today or timezone.localdate()
    institutional = WorkCalendar.institutional()
    created = 0
    for code, flow_type in flow_types().items():
        process = default_process(code)
        if process is None:
            continue
        graph = live_deployment(process).graph
        days, margin = longest_path_days(definitions(graph)), graph.get("margin") or 0
        subjects = flow_type.pending_start(institutional.add(today, days + margin + max(START_ALERT_DAYS)))
        if subjects is None:
            continue
        running = {  # a flow of either engine runs for these
            *ProcessInstance.objects.filter(context=code, state__in=OPEN_STATES).values_list(
                "subject_id", flat=True
            ),
            *FlowRun.objects.filter(flow_type=code, state=FlowRunState.RUNNING).values_list(
                "subject_id", flat=True
            ),
        }
        for subject in subjects.iterator(chunk_size=BATCH_SIZE):
            target = flow_type.target_date(subject)
            if str(subject.pk) in running or target is None:
                continue
            deadline = latest_start(target, days, margin, institutional)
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


def schedule_reprojection(instance_id):
    """Reprojects once the saving transaction commits; the daily job catches a failure up."""

    def run():
        try:
            reproject(instance_id)
        except Exception:
            logger.exception("Process instance reprojection failed: %s", instance_id)

    transaction.on_commit(run)


def reproject_all():
    """The daily bpms.reproject job: every running planned instance, as today moves the open steps."""
    result = {"projected": 0, "failures": 0}
    running = ProcessInstance.objects.filter(planned=True, state=ProcessInstance.State.RUNNING)
    for pk in running.order_by("pk").values_list("pk", flat=True).iterator():
        try:
            reproject(pk)
            result["projected"] += 1
        except Exception:
            logger.exception("Process instance reprojection failed: %s", pk)
            result["failures"] += 1
    return result


def forecast(project, *, today=None):
    """The steps not reached yet of the running instances of ``project`` that plan no tasks (not lists of steps),
    with their forecast dates, read only: [(instance, step id, start, end)]."""
    found = []
    running = ProcessInstance.objects.filter(project=project, planned=False, state__in=OPEN_STATES)
    for instance in running.select_related("deployment", "process", "project").order_by("started_at", "pk"):
        tokens = [str(pk) for pk in instance.tokens.values_list("pk", flat=True)]
        reached = {
            task.source_key.rsplit(":", 1)[-1]: task
            for task in Task.objects.filter(source_type=SOURCE, source_object_id__in=tokens).order_by(
                "created_at", "pk"
            )
        }
        try:
            planned = dates(instance, reached, today=today)
        except (KeyError, ValidationError):  # an old graph, or a model that loops back: no order to forecast
            continue
        found += [(instance, ident, *planned[ident]) for ident in planned if ident not in reached]
    return found
