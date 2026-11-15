"""Recurring operational work and independent planning execution links."""

from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from core.localization import default_time_zone
from core.models import TimeStampedUUIDModel
from work.models import TaskStructure


class Routine(TimeStampedUUIDModel):
    title = models.CharField(gettext_lazy("Title"), max_length=240)
    description = models.TextField(gettext_lazy("Description"), blank=True)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=gettext_lazy("Unit")
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_routines",
        verbose_name=gettext_lazy("Owner"),
    )
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="routine_assignments",
        verbose_name=gettext_lazy("Assignee"),
    )
    required_role = models.ForeignKey(
        "core.AccessRole",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Required role"),
    )
    required_capability = models.ForeignKey(
        "core.Capability",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Required capability"),
    )
    priority = models.CharField(
        gettext_lazy("Priority"),
        max_length=12,
        default="NORMAL",
        choices=[
            ("LOW", gettext_lazy("Low")),
            ("NORMAL", gettext_lazy("Normal")),
            ("HIGH", gettext_lazy("High")),
            ("URGENT", gettext_lazy("Urgent")),
        ],
    )
    estimated_hours = models.DecimalField(
        gettext_lazy("Estimated effort (hours)"),
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    template = models.ForeignKey(
        "work.TaskTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="routines",
        verbose_name=gettext_lazy("Task template"),
    )
    # Values the generated tasks start with; their executor fills in the rest.
    custom_values = models.JSONField(gettext_lazy("Custom field presets"), default=dict, blank=True)
    time_zone = models.CharField(gettext_lazy("Time zone"), max_length=64, default=default_time_zone)
    state = models.CharField(
        gettext_lazy("Status"),
        max_length=12,
        default="DRAFT",
        choices=[
            ("DRAFT", gettext_lazy("Draft")),
            ("ACTIVE", gettext_lazy("Active")),
            ("PAUSED", gettext_lazy("Paused")),
            ("CLOSED", gettext_lazy("Closed")),
        ],
    )
    activated_at = models.DateTimeField(null=True, blank=True, editable=False)
    closed_on = models.DateField(null=True, blank=True, editable=False)
    processed_through = models.DateField(null=True, blank=True, editable=False)
    last_success_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_error = models.TextField(blank=True, editable=False)
    # Recipe of the error (core.localization.freeze_text): read in the reader's language; last_error is the worker's text.
    last_error_i18n = models.JSONField(default=dict, blank=True, editable=False)
    services = models.ManyToManyField("governance.Service", blank=True, verbose_name=gettext_lazy("Services"))
    processes = models.ManyToManyField(
        "governance.ITProcess", blank=True, verbose_name=gettext_lazy("Processes")
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_routines"
    )

    class Meta:
        ordering = ["title", "pk"]
        verbose_name = gettext_lazy("Routine")
        verbose_name_plural = gettext_lazy("Routines")

    def __str__(self):
        return self.title

    @property
    def display_last_error(self):
        """The last generation error in the reader's language ("" once a generation succeeds)."""
        from core.localization import render_text, stored_text

        # A success clears last_error only: the stale recipe is never read without it.
        return render_text(self.last_error_i18n, stored_text(self.last_error)) if self.last_error else ""

    def clean_fields(self, exclude=None):
        from .custom_fields import clean_presets

        # Normalized (dates to ISO text) before the JSON field validates them.
        self.custom_values = clean_presets(self.custom_values, self.template)
        super().clean_fields(exclude=exclude)

    def clean(self):
        try:
            ZoneInfo(self.time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValidationError({"time_zone": _("Select a valid time zone.")}) from None
        if (
            sum(
                bool(getattr(self, field))
                for field in ("assignee_id", "required_role_id", "required_capability_id")
            )
            != 1
        ):
            raise ValidationError(_("Select one executor, role or capability."))
        if self.unit_id and not self.unit.active:
            raise ValidationError({"unit": _("Select an active unit.")})
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": _("Select an active owner.")})
        if self.assignee_id and not self.assignee.is_active:
            raise ValidationError({"assignee": _("Select an active assignee.")})


class RoutineSchedule(TimeStampedUUIDModel):
    routine = models.ForeignKey(Routine, on_delete=models.PROTECT, related_name="schedules")
    effective_from = models.DateField(gettext_lazy("Effective from"))
    start_date = models.DateField(gettext_lazy("Start date"))
    end_date = models.DateField(gettext_lazy("End date"), null=True, blank=True)
    frequency = models.CharField(
        gettext_lazy("Frequency"),
        max_length=8,
        choices=[
            ("DAILY", gettext_lazy("Daily")),
            ("WEEKLY", gettext_lazy("Weekly")),
            ("MONTHLY", gettext_lazy("Monthly")),
            ("YEARLY", gettext_lazy("Yearly")),
        ],
    )
    interval = models.PositiveIntegerField(
        gettext_lazy("Interval"), default=1, validators=[MinValueValidator(1)]
    )
    weekdays = models.JSONField(gettext_lazy("Weekdays"), default=list, blank=True)
    due_after_days = models.PositiveIntegerField(gettext_lazy("Days to complete"), default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["effective_from"]
        constraints = [
            models.UniqueConstraint(
                fields=["routine", "effective_from"], name="routine_schedule_effective_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(interval__gte=1), name="routine_schedule_positive_interval"
            ),
        ]

    @property
    def interval_label(self):
        """How often it repeats, in the reader's language: "every 2 weeks"."""
        count = self.interval
        return {
            "DAILY": ngettext("every %(count)s day", "every %(count)s days", count),
            "WEEKLY": ngettext("every %(count)s week", "every %(count)s weeks", count),
            "MONTHLY": ngettext("every %(count)s month", "every %(count)s months", count),
            "YEARLY": ngettext("every %(count)s year", "every %(count)s years", count),
        }[self.frequency] % {"count": count}

    def clean(self):
        # Bounded here, not as field validators (no migration): huge values overflow the due date or make
        # the occurrence walk crawl to date.max.
        for name, limit in (("interval", 1000), ("due_after_days", 3650)):
            if isinstance(value := getattr(self, name), int) and value > limit:
                raise ValidationError({name: MaxValueValidator.message % {"limit_value": limit}})
        if (
            self.start_date
            and isinstance(self.due_after_days, int)
            and self.due_after_days >= 0
            and self.start_date > date.max - timedelta(days=self.due_after_days)
        ):
            raise ValidationError(
                {"start_date": _("The start date is too close to the maximum supported date.")}
            )
        if self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": _("The end cannot precede the beginning.")})
        if not isinstance(self.weekdays, list) or any(
            type(day) is not int or day not in range(7) for day in self.weekdays
        ):
            raise ValidationError({"weekdays": _("Select valid weekdays.")})
        if self.frequency == "WEEKLY" and not self.weekdays:
            raise ValidationError({"weekdays": _("Select at least one weekday.")})

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(_("Preserve schedule history; create a future version."))
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Schedule history cannot be deleted."))


class RoutinePauseQuerySet(models.QuerySet):
    def delete(self):
        now = timezone.now()
        for pause in self.select_related("routine"):
            today = now.astimezone(ZoneInfo(pause.routine.time_zone)).date()
            if pause.start_date <= today or (pause.end_date is not None and pause.end_date <= today):
                raise ValidationError(_("Historical pause records cannot be deleted."))
        return super().delete()


class RoutinePause(TimeStampedUUIDModel):
    objects = RoutinePauseQuerySet.as_manager()

    routine = models.ForeignKey(Routine, on_delete=models.PROTECT, related_name="pauses")
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    reason = models.TextField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    def clean(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": _("The end cannot precede the beginning.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        today = timezone.now().astimezone(ZoneInfo(self.routine.time_zone)).date()
        if self.start_date <= today or (self.end_date is not None and self.end_date <= today):
            raise ValidationError(_("Historical pause records cannot be deleted."))
        return super().delete(*args, **kwargs)


class RoutineOccurrence(TimeStampedUUIDModel):
    routine = models.ForeignKey(Routine, on_delete=models.PROTECT, related_name="occurrences")
    schedule = models.ForeignKey(RoutineSchedule, on_delete=models.PROTECT, related_name="occurrences")
    nominal_date = models.DateField()
    task = models.OneToOneField("work.Task", on_delete=models.PROTECT, related_name="routine_occurrence")
    definition_snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ["nominal_date"]
        constraints = [
            models.UniqueConstraint(fields=["routine", "nominal_date"], name="routine_occurrence_date_unique")
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(_("Occurrence identity cannot be changed."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Cancel the task; preserve the occurrence."))


class PlanningActionTaskLink(TimeStampedUUIDModel):
    scope_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="task_links"
    )
    task = models.ForeignKey("work.Task", on_delete=models.PROTECT, related_name="planning_action_links")
    kind = models.CharField(
        max_length=10,
        default="EXECUTION",
        choices=[("EXECUTION", gettext_lazy("Execution")), ("CONTEXT", gettext_lazy("Context"))],
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["action", "task"], name="planning_action_task_unique")]

    def clean(self):
        if self.task_id and (
            self.task.project_id
            or self.task.structure_type != TaskStructure.ACTIVITY
            or RoutineOccurrence.objects.filter(task_id=self.task_id).exists()
        ):
            raise ValidationError(
                _(
                    "Link a standalone activity; project tasks and occurrences contribute through their parent."
                )
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class PlanningActionRoutineLink(TimeStampedUUIDModel):
    scope_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="routine_links"
    )
    routine = models.ForeignKey(Routine, on_delete=models.PROTECT, related_name="planning_action_links")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["action", "routine"], name="planning_action_routine_unique")
        ]
