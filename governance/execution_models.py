"""Observed executions of instrumented platform processes.

Events are derived from audited business operations; executions and activity
occurrences are a projection rebuilt from those events. None of these records
drive the business workflow.
"""

import uuid
from datetime import date, datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from core.identity import ImmutableIdentityModel
from core.models import TimeStampedUUIDModel


class ProcessDefinition(ImmutableIdentityModel):
    """One catalog process as instrumented: catalog version plus event mapping version."""

    key = models.CharField(_("Process key"), max_length=80)
    catalog_version = models.CharField(_("Catalog version"), max_length=20)
    mapping_version = models.PositiveSmallIntegerField(_("Instrumentation version"))
    name = models.CharField(_("Name"), max_length=240)
    activities = models.JSONField(_("Activities"), default=list)
    digest = models.CharField(_("Digest"), max_length=64)
    created_at = models.DateTimeField(_("Created at"), auto_now_add=True)

    class Meta:
        verbose_name = _("Process definition version")
        verbose_name_plural = _("Process definition versions")
        constraints = [
            models.UniqueConstraint(
                fields=["key", "catalog_version", "mapping_version"], name="uniq_process_definition_version"
            )
        ]

    def __str__(self):
        return f"{self.key} {self.catalog_version}/{self.mapping_version}"


class ExecutionState(models.TextChoices):
    RUNNING = "RUNNING", _("In progress")
    COMPLETED = "COMPLETED", _("Completed")
    CANCELLED = "CANCELLED", _("Cancelled")


class ExecutionCoverage(models.TextChoices):
    FULL = "FULL", _("Complete history")
    PARTIAL = "PARTIAL", _("Partial history")


class ProcessExecution(ImmutableIdentityModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    definition = models.ForeignKey(
        ProcessDefinition, on_delete=models.PROTECT, related_name="executions", verbose_name=_("Definition")
    )
    process_key = models.CharField(_("Process key"), max_length=80)
    subject_type = models.CharField(_("Record type"), max_length=160)
    subject_id = models.CharField(_("Record"), max_length=64)
    cycle = models.PositiveSmallIntegerField(
        _("Cycle"), default=1
    )  # a record that starts over gets a new one
    subject_label = models.CharField(_("Record"), max_length=200)
    predecessor = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", verbose_name=_("Previous")
    )
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, null=True, blank=True, verbose_name=_("Unit")
    )
    state = models.CharField(_("Status"), max_length=12, choices=ExecutionState.choices)
    outcome = models.CharField(_("Outcome"), max_length=20, blank=True)
    path = models.CharField(_("Path"), max_length=20, blank=True)
    started_at = models.DateTimeField(_("Started at"), null=True, blank=True)
    ended_at = models.DateTimeField(_("Ended at"), null=True, blank=True)
    first_event_at = models.DateTimeField(_("First event"), null=True, blank=True)
    last_event_at = models.DateTimeField(_("Last event"), null=True, blank=True)
    coverage = models.CharField(_("Coverage"), max_length=8, choices=ExecutionCoverage.choices)
    rework_count = models.PositiveIntegerField(_("Returns"), default=0)
    withdrawal_count = models.PositiveIntegerField(_("Withdrawals"), default=0)
    divergence = models.CharField(_("Divergence"), max_length=240, blank=True)
    needs_rebuild = models.BooleanField(_("Projection pending"), default=False)
    updated_at = models.DateTimeField(_("Updated at"), auto_now=True)

    class Meta:
        verbose_name = _("Process execution")
        verbose_name_plural = _("Process executions")
        ordering = ["-first_event_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["process_key", "subject_type", "subject_id", "cycle"],
                name="uniq_process_execution_subject_cycle",
            )
        ]
        indexes = [
            models.Index(fields=["process_key", "state"], name="process_exec_key_state"),
            models.Index(fields=["process_key", "ended_at"], name="process_exec_key_ended"),
            models.Index(fields=["process_key", "started_at"], name="process_exec_key_started"),
            models.Index(
                fields=["needs_rebuild"], name="process_exec_rebuild", condition=models.Q(needs_rebuild=True)
            ),
        ]

    def __str__(self):
        return self.subject_label

    @property
    def cycle_time(self):
        if (
            self.state == ExecutionState.COMPLETED
            and self.coverage == ExecutionCoverage.FULL
            and self.ended_at is not None
            and self.started_at is not None
        ):
            return self.ended_at - self.started_at
        return None

    @property
    def cycle_days(self):
        return self.cycle_time.total_seconds() / 86400 if self.cycle_time else None

    @property
    def divergence_display(self):
        from governance.services.process_execution import divergence_text

        return divergence_text(self)


class ActivityOccurrence(ImmutableIdentityModel):
    """One stay in an activity; rebuilt from the execution's events."""

    execution = models.ForeignKey(
        ProcessExecution, on_delete=models.CASCADE, related_name="occurrences", verbose_name=_("Execution")
    )
    activity = models.CharField(_("Activity"), max_length=60)
    attempt = models.PositiveSmallIntegerField(_("Attempt"))
    entered_at = models.DateTimeField(_("Entered at"))
    exited_at = models.DateTimeField(_("Exited at"), null=True, blank=True)
    responsible = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Responsible"),
    )

    class Meta:
        verbose_name = _("Activity occurrence")
        verbose_name_plural = _("Activity occurrences")
        ordering = ["entered_at", "pk"]
        indexes = [models.Index(fields=["activity", "exited_at"], name="process_occ_activity_exit")]

    @property
    def stay(self):
        return (self.exited_at or timezone.now()) - self.entered_at

    @property
    def stay_days(self):
        return self.stay.total_seconds() / 86400


class EventIngestion(models.TextChoices):
    LIVE = "LIVE", _("Recorded with the operation")
    RECOVERED = "RECOVERED", _("Recovered from the audit log")
    BACKFILL = "BACKFILL", _("Reconstructed from history")
    CORRECTION = "CORRECTION", _("Correction")


class ProcessEvent(ImmutableIdentityModel):
    """Append-only fact about an execution, with the audit event as evidence."""

    id = models.BigAutoField(primary_key=True)
    execution = models.ForeignKey(
        ProcessExecution, on_delete=models.PROTECT, related_name="events", verbose_name=_("Execution")
    )
    definition = models.ForeignKey(ProcessDefinition, on_delete=models.PROTECT, verbose_name=_("Definition"))
    code = models.CharField(_("Event"), max_length=40)
    occurred_at = models.DateTimeField(_("Occurred at"))
    recorded_at = models.DateTimeField(_("Recorded at"), default=timezone.now)
    source = models.CharField(_("Origin"), max_length=32)
    ingestion = models.CharField(_("Collection"), max_length=12, choices=EventIngestion.choices)
    # One audited operation can move one execution of each process (e.g. approving the work plan ends the
    # planning foundation and opens the needs inventory).
    audit_event = models.ForeignKey(
        "core.AuditEvent",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="process_events",
        verbose_name=_("Audit evidence"),
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Actor"),
    )
    responsible = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Responsible"),
    )
    corrects = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="correction",
        verbose_name=_("Corrects"),
    )
    attributes = models.JSONField(_("Attributes"), default=dict, blank=True)

    class Meta:
        verbose_name = _("Process event")
        verbose_name_plural = _("Process events")
        ordering = ["occurred_at", "id"]
        indexes = [models.Index(fields=["execution", "occurred_at"], name="process_event_exec_time")]
        constraints = [
            models.UniqueConstraint(fields=["audit_event", "execution"], name="uniq_process_event_evidence")
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Process events are immutable; record a correction instead."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Process events cannot be deleted."))

    @property
    def late(self):
        return (self.recorded_at - self.occurred_at).total_seconds() > 3600

    @property
    def original_occurred_at(self):
        value = self.attributes.get("original_occurred_at")
        return datetime.fromisoformat(value) if value else None

    @property
    def decided_on(self):
        value = self.attributes.get("decided_on")
        return date.fromisoformat(value) if value else None


class OperationalEvent(ImmutableIdentityModel):
    """Append-only count of one audited operation of a workflow observed by volume (it has no cases)."""

    id = models.BigAutoField(primary_key=True)
    process_key = models.CharField(_("Process key"), max_length=80)
    task_key = models.CharField(_("Task"), max_length=120)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, null=True, blank=True, verbose_name=_("Unit")
    )
    occurred_at = models.DateTimeField(_("Occurred at"))
    recorded_at = models.DateTimeField(_("Recorded at"), default=timezone.now)
    ingestion = models.CharField(_("Collection"), max_length=12, choices=EventIngestion.choices)
    audit_event = models.ForeignKey(
        "core.AuditEvent",
        on_delete=models.PROTECT,
        related_name="operational_events",
        verbose_name=_("Audit evidence"),
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("Actor"),
    )

    class Meta:
        verbose_name = _("Operational event")
        verbose_name_plural = _("Operational events")
        ordering = ["occurred_at", "id"]
        indexes = [models.Index(fields=["process_key", "occurred_at"], name="operational_event_key_time")]
        constraints = [
            models.UniqueConstraint(
                fields=["audit_event", "process_key"], name="uniq_operational_event_evidence"
            )
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Operational events are immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Operational events cannot be deleted."))


class MeasurementComputation(ImmutableIdentityModel):
    """Frozen calculation behind a measurement prepared from observed executions."""

    measurement = models.OneToOneField(
        "governance.IndicatorMeasurement",
        on_delete=models.PROTECT,
        related_name="computation",
        verbose_name=_("Measurement"),
    )
    process_key = models.CharField(_("Process key"), max_length=80)
    measure = models.CharField(_("Measure"), max_length=40)
    formula = models.TextField(_("Formula"))
    value = models.DecimalField(_("Value"), max_digits=18, decimal_places=4, null=True, blank=True)
    population = models.JSONField(_("Population"), default=list)
    denominator = models.PositiveIntegerField(_("Denominator"))
    excluded = models.PositiveIntegerField(_("Excluded"), default=0)
    coverage = models.JSONField(_("Coverage"), default=dict)
    digest = models.CharField(_("Digest"), max_length=64)
    computed_at = models.DateTimeField(_("Computed at"), default=timezone.now)

    class Meta:
        verbose_name = _("Measurement computation")
        verbose_name_plural = _("Measurement computations")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Measurement computations are immutable."))
        super().save(*args, **kwargs)


class ActivityTarget(TimeStampedUUIDModel):
    """How long an activity, or a whole execution, should take: an observation target, not a domain deadline."""

    process_key = models.CharField(_("Process key"), max_length=80)
    activity = models.CharField(_("Activity"), max_length=60, blank=True)  # "" means the whole execution
    target_days = models.PositiveSmallIntegerField(_("Target (days)"), validators=[MinValueValidator(1)])

    class Meta:
        verbose_name = _("Activity target")
        verbose_name_plural = _("Activity targets")
        constraints = [
            models.UniqueConstraint(fields=["process_key", "activity"], name="uniq_activity_target"),
            models.CheckConstraint(condition=models.Q(target_days__gte=1), name="activity_target_positive"),
        ]


class OperationalMeasure(models.TextChoices):
    STARTED = "STARTED", _("Executions started")
    COMPLETED = "COMPLETED", _("Executions completed")
    CANCELLED = "CANCELLED", _("Executions cancelled")
    CYCLE_MEDIAN = "CYCLE_MEDIAN", _("Median cycle time (days)")
    CYCLE_P90 = "CYCLE_P90", _("90th percentile cycle time (days)")
    REWORK_RATE = "REWORK_RATE", _("Completed executions with returns (%)")
    DEADLINE_COMPLIANCE = "DEADLINE_COMPLIANCE", _("Completed executions within the target (%)")


class IndicatorOperationalSource(ImmutableIdentityModel):
    """Declares that an institutional indicator is prepared from observed executions."""

    workflow_key = models.CharField(max_length=100, blank=True, default="")
    indicator = models.OneToOneField(
        "governance.PerformanceIndicator",
        on_delete=models.CASCADE,
        related_name="operational_source",
        verbose_name=_("Indicator"),
    )
    measure = models.CharField(_("Measure"), max_length=20, choices=OperationalMeasure.choices)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", verbose_name=_("Created by")
    )
    created_at = models.DateTimeField(_("Created at"), auto_now_add=True)

    class Meta:
        verbose_name = _("Operational indicator source")
        verbose_name_plural = _("Operational indicator sources")
