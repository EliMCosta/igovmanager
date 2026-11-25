"""Calendar-driven recurring tasks. State changes and emission share the routine lock."""

import logging
from calendar import monthrange
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.models import BackgroundJob, CapabilityCode
from core.permissions import has_action_capability, scope_queryset
from core.review import record_transition

from .models import Routine, RoutineOccurrence, RoutinePause, RoutineSchedule, Task
from .project_services import lock_graph

logger = logging.getLogger(__name__)


def today_for(routine):
    return timezone.now().astimezone(ZoneInfo(routine.time_zone)).date()


def visible_routines(actor):
    return scope_queryset(
        Routine.objects.select_related("unit", "owner", "assignee"),
        actor,
        capability=CapabilityCode.TASKS_MANAGE,
    )


def validate_assignment(routine):
    from .services import _require_assignable

    draft = Task(
        title=routine.title,
        unit=routine.unit,
        assignee=routine.assignee,
        required_role=routine.required_role,
        required_capability=routine.required_capability,
    )
    draft.clean()
    _require_assignable(draft)


def require(actor, routine, action="update"):
    if not has_action_capability(actor, CapabilityCode.TASKS_MANAGE, action, unit_id=str(routine.unit_id)):
        raise PermissionDenied(_("You cannot manage routines in this unit."))


def calendar_dates(schedule, start, end):
    """Inclusive dates, anchored to the original day rather than the previous clamped date."""
    anchor = schedule.start_date
    start = max(start, anchor, schedule.effective_from)
    end = min(end, schedule.end_date or date.max)
    if start > end:
        return
    interval = schedule.interval
    if schedule.frequency in {"DAILY", "WEEKLY"}:
        current = start
        anchor_week = anchor - timedelta(days=anchor.weekday())
        while current <= end:
            delta = (current - anchor).days
            if (schedule.frequency == "DAILY" and delta % interval == 0) or (
                schedule.frequency == "WEEKLY"
                and current.weekday() in schedule.weekdays
                and ((current - anchor_week).days // 7) % interval == 0
            ):
                yield current
            if current == date.max:
                break
            current += timedelta(days=1)
    else:
        step = interval * (12 if schedule.frequency == "YEARLY" else 1)
        anchor_month = anchor.year * 12 + anchor.month - 1
        first_month = start.year * 12 + start.month - 1
        offset = max(0, (first_month - anchor_month) // step)
        while True:
            year, month = divmod(anchor_month + offset * step, 12)
            month += 1
            if year > 9999:
                break
            current = date(year, month, min(anchor.day, monthrange(year, month)[1]))
            if current > end:
                break
            if current >= start:
                yield current
            offset += 1


def expected_dates(routine, start, end):
    schedules = list(routine.schedules.order_by("effective_from"))
    pauses = list(routine.pauses.all())
    if routine.closed_on:
        end = min(end, routine.closed_on - timedelta(days=1))
    for index, schedule in enumerate(schedules):
        until = end
        if index + 1 < len(schedules):
            until = min(until, schedules[index + 1].effective_from - timedelta(days=1))
        for day in calendar_dates(schedule, start, until):
            if not any(p.start_date <= day and (p.end_date is None or day <= p.end_date) for p in pauses):
                yield day, schedule


def _safe_due_date(day: date, due_after_days: int) -> date:
    if day > date.max - timedelta(days=due_after_days):
        return date.max
    return day + timedelta(days=due_after_days)


def preview(routine):
    today = today_for(routine)
    first = routine.schedules.order_by("effective_from").first()
    if first is None:
        return {"pending": 0, "pending_dates": [], "next_dates": []}
    start = (
        (routine.processed_through + timedelta(days=1)) if routine.processed_through else first.effective_from
    )
    pending, pending_dates = 0, []
    for day, _schedule in expected_dates(routine, start, today):
        pending += 1
        if len(pending_dates) < 20:
            pending_dates.append(day)
    future = []
    if routine.state in {"PAUSED", "CLOSED"}:
        return {"pending": pending, "pending_dates": pending_dates, "next_dates": future}
    for day, schedule in expected_dates(routine, max(start, today), date.max):
        future.append({"date": day, "due_date": _safe_due_date(day, schedule.due_after_days)})
        if len(future) == 10:
            break
    return {"pending": pending, "pending_dates": pending_dates, "next_dates": future}


@transaction.atomic
def save_routine(actor, values, *, routine=None, schedule_values=None):
    values = dict(values)
    services, processes = values.pop("services", None), values.pop("processes", None)
    lock_graph()  # graph -> routine row, as linking it to a plan action does
    if routine:
        routine = Routine.objects.select_for_update().get(pk=routine.pk)
        require(actor, routine)
        if routine.state == "CLOSED":
            raise ValidationError(_("Closed routines are read-only."))
        if routine.state != "DRAFT" and any(
            name in values and values[name] != getattr(routine, name) for name in ("unit", "time_zone")
        ):
            raise ValidationError(_("Preserve the unit and time zone of an activated routine."))
    else:
        routine = Routine(created_by=actor)
    for field, value in values.items():
        setattr(routine, field, value)
    require(actor, routine, "create" if routine._state.adding else "update")
    routine.full_clean()
    validate_assignment(routine)
    require(routine.owner, routine, "create")
    routine.save()
    for field, values_ in (("services", services), ("processes", processes)):
        if values_ is not None:
            relation = getattr(routine, field)
            items = list(values_)
            visible = scope_queryset(relation.model.objects.all(), actor)
            requested = {item.pk for item in items}
            if requested - set(visible.filter(pk__in=requested).values_list("pk", flat=True)):
                raise PermissionDenied(_("The execution item is outside the authorized scope."))
            # Preserve links outside the editor's read scope instead of silently deleting them.
            relation.remove(*relation.filter(pk__in=visible.values("pk")).exclude(pk__in=requested))
            relation.add(*items)
    if schedule_values:
        schedule = RoutineSchedule(routine=routine, created_by=actor, **schedule_values)
        if routine.state != "DRAFT" and schedule.effective_from <= today_for(routine):
            raise ValidationError(_("Schedule changes must take effect on a future date."))
        if routine.schedules.filter(effective_from__gte=schedule.effective_from).exists():
            raise ValidationError(_("Add the schedule after the last version's effective date."))
        schedule.save()
    record_transition(routine, actor, "ROUTINE_SAVED")
    return routine


@transaction.atomic
def change_state(actor, routine, operation, *, reason=""):
    lock_graph()  # graph -> routine row, as linking it to a plan action does
    routine = Routine.objects.select_for_update().get(pk=routine.pk)
    require(actor, routine, "execute")
    today = today_for(routine)
    if operation == "activate" and routine.state == "DRAFT":
        if not routine.schedules.exists():
            raise ValidationError(_("Define a schedule before activation."))
        routine.full_clean()
        validate_assignment(routine)
        require(routine.owner, routine, "create")
        routine.state, routine.activated_at = "ACTIVE", timezone.now()
    elif operation == "pause" and routine.state == "ACTIVE":
        if not reason.strip():
            raise ValidationError(_("Explain the pause."))
        RoutinePause.objects.create(routine=routine, start_date=today, reason=reason, created_by=actor)
        routine.state = "PAUSED"
    elif operation == "resume" and routine.state == "PAUSED":
        pause = routine.pauses.get(end_date__isnull=True)
        # The pause includes today; emission resumes tomorrow, without backfilling the pause.
        pause.end_date = today
        pause.save(update_fields=["end_date", "updated_at"])
        routine.state = "ACTIVE"
    elif operation == "close" and routine.state in {"DRAFT", "ACTIVE", "PAUSED"}:
        if not reason.strip():
            raise ValidationError(_("Explain the closure."))
        routine.state, routine.closed_on = "CLOSED", today
    else:
        raise ValidationError(_("Invalid routine transition."))
    routine.save()
    record_transition(routine, actor, f"ROUTINE_{operation.upper()}", metadata={"reason": reason})
    if operation in {"activate", "resume"}:
        BackgroundJob.enqueue(
            "work.routines",
            {"routine_id": str(routine.pk)},
            unique_key=f"routine:{routine.pk}:{routine.updated_at.isoformat()}",
        )
    return routine


@transaction.atomic
def generate(routine_id, *, limit=100):
    from .services import create_task

    # Graph -> routine row, as linking it to a plan action does: its tasks take the graph anyway.
    lock_graph()
    routine = (
        Routine.objects.select_for_update(of=("self",))
        .select_related("owner", "unit", "assignee")
        .get(pk=routine_id)
    )
    if routine.activated_at is None or routine.state == "CLOSED":
        return {"generated": 0, "pending": False}
    routine.full_clean()
    validate_assignment(routine)
    require(routine.owner, routine, "create")
    first = routine.schedules.order_by("effective_from").first()
    if first is None:
        return {"generated": 0, "pending": False}
    today = today_for(routine)
    start = (
        routine.processed_through + timedelta(days=1) if routine.processed_through else first.effective_from
    )
    generated, pending = 0, False
    for day, schedule in expected_dates(routine, start, today):
        if generated >= limit:
            pending = True
            break
        if not routine.occurrences.filter(nominal_date=day).exists():
            task = create_task(
                actor=routine.owner,
                title=routine.title,
                description=routine.description,
                unit=routine.unit,
                assignee=routine.assignee,
                required_role=routine.required_role,
                required_capability=routine.required_capability,
                priority=routine.priority,
                estimated_hours=routine.estimated_hours,
                start_date=day,
                due_date=_safe_due_date(day, schedule.due_after_days),
                origin="RECURRING",
                template=routine.template,
                custom_values=routine.custom_values,
                enforce_required=False,
            )
            RoutineOccurrence.objects.create(
                routine=routine,
                schedule=schedule,
                nominal_date=day,
                task=task,
                definition_snapshot={
                    "title": routine.title,
                    "description": routine.description,
                    "time_zone": routine.time_zone,
                    "schedule": str(schedule.pk),
                    "template": str(routine.template_id or ""),
                },
            )
            generated += 1
        routine.processed_through = day
    if not pending:
        routine.processed_through = today
    routine.last_success_at, routine.last_error = timezone.now(), ""
    routine.save(update_fields=["processed_through", "last_success_at", "last_error", "updated_at"])
    return {"generated": generated, "pending": pending}


def generate_all(routine_id=None):
    rows = Routine.objects.filter(activated_at__isnull=False).exclude(state="CLOSED")
    if routine_id:
        rows = rows.filter(pk=routine_id)
    result = {"generated": 0, "pending": 0, "failures": 0}
    for routine in rows.only("pk", "processed_through", "closed_on", "time_zone").iterator():
        pk, done = routine.pk, routine.processed_through
        # Up-to-date and closed routines have nothing to emit; skip locking and validating them.
        if done and (done >= today_for(routine) or routine.closed_on and done >= routine.closed_on):
            continue
        try:
            # The worker's language, whoever triggers the run: refusals raised inside are eager text.
            with translation.override(settings.LANGUAGE_CODE):
                outcome = generate(pk)
            result["generated"] += outcome["generated"]
            result["pending"] += int(outcome["pending"])
            if outcome["pending"]:
                cursor = Routine.objects.get(pk=pk).processed_through
                BackgroundJob.enqueue(
                    "work.routines", {"routine_id": str(pk)}, unique_key=f"routine-catchup:{pk}:{cursor}"
                )
        except Exception as exc:
            from core.localization import freeze_text, render_text
            from governance.services.releases import refusal_recipe

            logger.exception("Routine emission failed: %s", pk)
            # A recipe, read in each reader's language rather than the worker's (R3-PROC-08).
            recipe = (
                refusal_recipe(exc)
                if isinstance(exc, ValidationError)
                else freeze_text(
                    gettext_lazy("Generation failed. Review permissions and the processing log.")
                )
            )
            # ``last_error`` is the worker's text, whoever triggers the run (the API exposes it).
            with translation.override(settings.LANGUAGE_CODE):
                text = render_text(recipe, str(exc))
            Routine.objects.filter(pk=pk).update(last_error=text, last_error_i18n=recipe)
            result["failures"] += 1
    return result


def occurrence_summary(actor, routine, start, end):
    from .permissions import task_queryset_for_user

    occurrences = routine.occurrences.filter(
        nominal_date__range=(start, end), task__in=task_queryset_for_user(actor)
    )
    tasks = Task.objects.filter(routine_occurrence__in=occurrences)
    expected = {day for day, _schedule in expected_dates(routine, start, end)}
    expected.update(occurrences.values_list("nominal_date", flat=True))
    return {
        "expected": len(expected),
        "generated": occurrences.count(),
        "completed": tasks.filter(status="DONE").count(),
        "cancelled": tasks.filter(status="CANCELLED").count(),
        "overdue": tasks.exclude(status__in=["DONE", "CANCELLED"])
        .filter(due_date__lt=min(today_for(routine), end))
        .count(),
    }
