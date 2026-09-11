"""Project contributions and explicit release delivery acceptance."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from governance.release_models import ValidatedRecord


class VersionProject(ValidatedRecord):
    version = models.ForeignKey(
        "governance.ItemVersion", on_delete=models.PROTECT, related_name="project_links"
    )
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="version_links")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["version", "project"], name="version_project_unique")]

    def __str__(self):
        return f"{self.project.code} · {self.version}"

    def clean(self):
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and (previous.version_id != self.version_id or previous.project_id != self.project_id):
            raise ValidationError("O vínculo entre projeto e versão é imutável; registre outra contribuição.")


class ReleaseDelivery(ValidatedRecord):
    contribution = models.ForeignKey(VersionProject, on_delete=models.PROTECT, related_name="deliveries")
    task = models.ForeignKey("work.Task", on_delete=models.PROTECT, related_name="release_deliveries")
    stage = models.ForeignKey(
        "governance.ReleaseStage", on_delete=models.PROTECT, null=True, blank=True, related_name="deliveries"
    )
    required = models.BooleanField("Obrigatória", default=True)
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    acceptance_notes = models.TextField(blank=True)
    accepted_task_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["contribution", "task", "stage"],
                condition=Q(stage__isnull=False),
                name="release_delivery_stage_unique",
            ),
            models.UniqueConstraint(
                fields=["contribution", "task"],
                condition=Q(stage__isnull=True),
                name="release_delivery_version_unique",
            ),
        ]

    def clean(self):
        if not self.task_id or not self.contribution_id:
            return
        if self.task.project_id != self.contribution.project_id or self.task.structure_type not in {
            "PACKAGE",
            "MILESTONE",
        }:
            raise ValidationError("Selecione uma entrega ou marco do projeto contribuinte.")
        if self.stage_id and not self.stage.items.filter(version=self.contribution.version).exists():
            raise ValidationError("A versão da entrega não integra a etapa.")
        old = type(self).objects.filter(pk=self.pk).first()
        if (
            old
            and old.accepted_at
            and any(
                getattr(self, f) != getattr(old, f)
                for f in ("contribution_id", "task_id", "stage_id", "required")
            )
        ):
            raise ValidationError("Uma entrega aceita mantém seus vínculos; registre outra entrega.")
