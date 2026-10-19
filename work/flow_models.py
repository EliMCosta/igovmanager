"""The institutional calendar and the states flows of records are read in (``work.flows``)."""

from django.db import models
from django.utils.translation import gettext_lazy

from core.models import TimeStampedUUIDModel


class CalendarDay(TimeStampedUUIDModel):
    """Institutional calendar exception applied to every flow (project calendars stay separate)."""

    date = models.DateField(gettext_lazy("Date"), unique=True)
    working = models.BooleanField(gettext_lazy("Working day"), default=False)
    label = models.CharField(gettext_lazy("Description"), max_length=160)

    class Meta:
        verbose_name = gettext_lazy("Institutional calendar day")
        verbose_name_plural = gettext_lazy("Institutional calendar")
        ordering = ["date"]

    def __str__(self):
        return f"{self.date:%Y-%m-%d} {self.label}"


class FlowRunState(models.TextChoices):
    RUNNING = "RUNNING", gettext_lazy("Running")
    COMPLETED = "COMPLETED", gettext_lazy("Completed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class ScheduleStatus(models.TextChoices):
    ON_TRACK = "ON_TRACK", gettext_lazy("On track")
    AT_RISK = "AT_RISK", gettext_lazy("At risk")
    LATE = "LATE", gettext_lazy("Late")
