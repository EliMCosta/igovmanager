"""Executable process models: a compiled, immutable deployment of an approved TO BE and how it starts."""

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from core.models import TimeStampedUUIDModel


class ProcessDeployment(TimeStampedUUIDModel):
    """The graph an approved executable TO BE compiled to; it runs while its revision is the baseline."""

    revision = models.OneToOneField(
        "governance.ProcessModelRevision", on_delete=models.PROTECT, related_name="deployment"
    )
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, related_name="deployments")
    graph = models.JSONField()
    digest = models.CharField(max_length=64)

    class Meta:
        verbose_name = _("Process deployment")
        verbose_name_plural = _("Process deployments")
        ordering = ["-created_at", "pk"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Process deployments are immutable; approve a new model instead."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Process deployments cannot be deleted."))

    @property
    def is_live(self):
        from governance.services.bpm import latest_baseline

        return latest_baseline(self.process) == self.revision


class ProcessStartTrigger(TimeStampedUUIDModel):
    class Kind(models.TextChoices):
        NONE = "none", _("Started by a person")
        MESSAGE = "message", _("Message")
        TIMER = "timer", _("Timer")
        TASK_CREATED = "task.created", _("Task created")
        RECORD_CREATED = "record.created", _("Record created")
        RECORD_UPDATED = "record.updated", _("Record updated")

    deployment = models.ForeignKey(ProcessDeployment, on_delete=models.PROTECT, related_name="triggers")
    element_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    object_type = models.CharField(max_length=100, blank=True)
    filter = models.JSONField(default=dict, blank=True)
    condition = models.TextField(blank=True)
    message_name = models.CharField(max_length=255, blank=True)
    # First due time of a timer start; the runtime moves it forward.
    next_due = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Process start trigger")
        verbose_name_plural = _("Process start triggers")
        ordering = ["deployment", "element_id"]
        indexes = [models.Index(fields=["kind", "object_type"], name="bpms_trigger_kind_type")]
        constraints = [
            models.UniqueConstraint(fields=["deployment", "element_id"], name="uniq_bpms_trigger_element")
        ]
