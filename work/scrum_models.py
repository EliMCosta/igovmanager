"""Optional Scrum planning artifacts; execution remains in Task."""

from django.core.exceptions import ValidationError
from django.db import models

from core.models import TimeStampedUUIDModel


class BacklogState(models.TextChoices):
    PENDING = "PENDING", "Pendente"
    DONE = "DONE", "Concluído"
    ARCHIVED = "ARCHIVED", "Arquivado"


class BacklogItem(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="backlog_items")
    delivery = models.OneToOneField("work.Task", on_delete=models.PROTECT, related_name="backlog_entry")
    position = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=12, choices=BacklogState.choices, default=BacklogState.PENDING)

    class Meta:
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
            self.delivery.project_id != self.project_id or self.delivery.structure_type != "PACKAGE"
        ):
            raise ValidationError("O Backlog exige uma entrega do mesmo projeto.")

    def __str__(self):
        return self.title


class SprintState(models.TextChoices):
    PLANNED = "PLANNED", "Planejada"
    ACTIVE = "ACTIVE", "Ativa"
    CLOSED = "CLOSED", "Encerrada"
    CANCELLED = "CANCELLED", "Cancelada"


class Sprint(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="sprints")
    title = models.CharField("Título", max_length=160)
    goal = models.TextField("Objetivo", blank=True)
    start_date = models.DateField("Início")
    end_date = models.DateField("Término")
    state = models.CharField(max_length=12, choices=SprintState.choices, default=SprintState.PLANNED)
    closed_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    class Meta:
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
            raise ValidationError("A Sprint deve estar dentro do período do projeto.")


class SprintItem(TimeStampedUUIDModel):
    sprint = models.ForeignKey(Sprint, on_delete=models.PROTECT, related_name="items")
    item = models.ForeignKey(BacklogItem, on_delete=models.PROTECT, related_name="sprint_entries")
    position = models.PositiveIntegerField(default=0)
    allocated = models.BooleanField(default=True)
    # Snapshot preserved after the Sprint ends, without restricted task data.
    result = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["position", "created_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["sprint", "item"], name="work_sprint_item_unique"),
            models.UniqueConstraint(
                fields=["item"], condition=models.Q(allocated=True), name="work_item_one_allocation"
            ),
        ]

    def clean(self):
        if self.sprint_id and self.item_id and self.sprint.project_id != self.item.project_id:
            raise ValidationError("O item deve pertencer ao mesmo projeto da Sprint.")
