"""Optional Scrum planning artifacts; execution remains in Task."""

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models
from django.utils.translation import gettext, gettext_lazy

from core.models import TimeStampedUUIDModel
from work.models import TaskStructure


class BacklogState(models.TextChoices):
    PENDING = "PENDING", gettext_lazy("Pending")
    DONE = "DONE", gettext_lazy("Completed")
    ARCHIVED = "ARCHIVED", gettext_lazy("Archived")


class BacklogItem(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="backlog_items",
        verbose_name=gettext_lazy("Project"),
    )
    delivery = models.OneToOneField(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="backlog_entry",
        verbose_name=gettext_lazy("Delivery"),
    )
    position = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Position"))
    state = models.CharField(
        max_length=12,
        choices=BacklogState.choices,
        default=BacklogState.PENDING,
        verbose_name=gettext_lazy("Status"),
    )
    story_points = models.PositiveSmallIntegerField(
        gettext_lazy("Story points"),
        null=True,
        blank=True,
        validators=[MaxValueValidator(1000)],
        help_text=gettext_lazy("Relative size estimate; drives sprint capacity, burndown and velocity."),
    )
    completed_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Accepted at")
    )

    class Meta:
        verbose_name = gettext_lazy("Backlog item")
        verbose_name_plural = gettext_lazy("Backlog items")
        ordering = ["position", "created_at", "pk"]

    @property
    def title(self):
        return self.delivery.title

    @property
    def description(self):
        return self.delivery.description

    @property
    def acceptance_criteria(self):
        return self.delivery.acceptance_criteria

    @property
    def tasks(self):
        from .models import Task
        from .scrum_services import descendant_ids

        parents = dict(Task.objects.filter(project_id=self.project_id).values_list("pk", "parent_id"))
        return Task.objects.filter(
            pk__in=descendant_ids(parents, self.delivery_id), structure_type="ACTIVITY"
        )

    def clean(self):
        if self.delivery_id and (
            self.delivery.project_id != self.project_id
            or self.delivery.structure_type != TaskStructure.PACKAGE
        ):
            raise ValidationError(gettext("Backlog requires delivery of the same project."))

    def __str__(self):
        return self.title


class SprintState(models.TextChoices):
    PLANNED = "PLANNED", gettext_lazy("Planned")
    ACTIVE = "ACTIVE", gettext_lazy("Active")
    CLOSED = "CLOSED", gettext_lazy("Closed")
    CANCELLED = "CANCELLED", gettext_lazy("Cancelled")


class Sprint(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, related_name="sprints", verbose_name=gettext_lazy("Project")
    )
    title = models.CharField(gettext_lazy("Title"), max_length=160)
    goal = models.TextField(gettext_lazy("Objective"), blank=True)
    start_date = models.DateField(gettext_lazy("Start"))
    end_date = models.DateField(gettext_lazy("End"))
    state = models.CharField(
        max_length=12,
        choices=SprintState.choices,
        default=SprintState.PLANNED,
        verbose_name=gettext_lazy("Status"),
    )
    closed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Closing date"))
    cancellation_reason = models.TextField(blank=True, verbose_name=gettext_lazy("Cancellation reason"))
    capacity_points = models.PositiveSmallIntegerField(
        gettext_lazy("Capacity (story points)"),
        null=True,
        blank=True,
        validators=[MaxValueValidator(10000)],
        help_text=gettext_lazy("Optional. How many story points the team expects to complete."),
    )

    class Meta:
        verbose_name = gettext_lazy("Sprint")
        verbose_name_plural = gettext_lazy("Sprints")
        ordering = ["-start_date", "created_at", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")), name="work_sprint_dates"
            ),
            models.UniqueConstraint(
                fields=["project"], condition=models.Q(state="ACTIVE"), name="work_one_active_sprint"
            ),
        ]

    def __str__(self):
        return self.title

    def clean(self):
        if (
            self.project_id
            and self.start_date
            and self.end_date
            and not (
                self.project.planned_start <= self.start_date <= self.end_date <= self.project.planned_end
            )
        ):
            raise ValidationError(gettext("Sprint should be within the project period."))
        if (
            self.project_id
            and self.start_date
            and self.end_date
            and self.state != SprintState.CANCELLED
            and Sprint.objects.filter(
                project_id=self.project_id, start_date__lte=self.end_date, end_date__gte=self.start_date
            )
            .exclude(pk=self.pk)
            .exclude(state=SprintState.CANCELLED)
            .exists()
        ):
            raise ValidationError(gettext("Sprints of the same project cannot overlap."))


class SprintItem(TimeStampedUUIDModel):
    sprint = models.ForeignKey(
        Sprint, on_delete=models.PROTECT, related_name="items", verbose_name=gettext_lazy("Sprint")
    )
    item = models.ForeignKey(
        BacklogItem,
        on_delete=models.PROTECT,
        related_name="sprint_entries",
        verbose_name=gettext_lazy("Item"),
    )
    position = models.PositiveIntegerField(default=0, verbose_name=gettext_lazy("Position"))
    allocated = models.BooleanField(default=True, verbose_name=gettext_lazy("Allocated"))
    # Snapshot preserved after the Sprint ends, without restricted task data.
    result = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Result"))

    class Meta:
        verbose_name = gettext_lazy("Sprint item")
        verbose_name_plural = gettext_lazy("Sprint items")
        ordering = ["position", "created_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["sprint", "item"], name="work_sprint_item_unique"),
            models.UniqueConstraint(
                fields=["item"], condition=models.Q(allocated=True), name="work_item_one_allocation"
            ),
        ]

    def clean(self):
        if self.sprint_id and self.item_id and self.sprint.project_id != self.item.project_id:
            raise ValidationError(gettext("The item must belong to the same Sprint project."))
