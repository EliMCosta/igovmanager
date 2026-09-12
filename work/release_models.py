"""Project contributions and explicit release delivery acceptance."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from governance.release_models import ValidatedRecord


class VersionProject(ValidatedRecord):
    version = models.ForeignKey(
        "governance.ItemVersion",
        on_delete=models.PROTECT,
        related_name="project_links",
        verbose_name=gettext_lazy("GLPI Version"),
    )
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        related_name="version_links",
        verbose_name=gettext_lazy("Project"),
    )

    class Meta:
        verbose_name = gettext_lazy("Version project")
        verbose_name_plural = gettext_lazy("Version projects")
        constraints = [models.UniqueConstraint(fields=["version", "project"], name="version_project_unique")]

    def __str__(self):
        return f"{self.project.code} · {self.version}"

    def clean(self):
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and (previous.version_id != self.version_id or previous.project_id != self.project_id):
            raise ValidationError(
                gettext("The link between project and version is immutable; register another contribution.")
            )


class ReleaseDelivery(ValidatedRecord):
    contribution = models.ForeignKey(
        VersionProject,
        on_delete=models.PROTECT,
        related_name="deliveries",
        verbose_name=gettext_lazy("Contribution"),
    )
    task = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="release_deliveries",
        verbose_name=gettext_lazy("Task"),
    )
    stage = models.ForeignKey(
        "governance.ReleaseStage",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="deliveries",
        verbose_name=gettext_lazy("Stage"),
    )
    required = models.BooleanField(gettext_lazy("Mandatory"), default=True)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Accepted by"),
    )
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Accepted at"))
    acceptance_notes = models.TextField(blank=True, verbose_name=gettext_lazy("Acceptance notes"))
    accepted_task_snapshot = models.JSONField(
        default=dict, blank=True, verbose_name=gettext_lazy("Accepted task snapshot")
    )

    class Meta:
        verbose_name = gettext_lazy("Release delivery")
        verbose_name_plural = gettext_lazy("Release deliveries")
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
            raise ValidationError(gettext("Select a delivery or milestone of the contributing project."))
        if self.stage_id and not self.stage.items.filter(version=self.contribution.version).exists():
            raise ValidationError(gettext("The delivery version does not integrate the step."))
        old = type(self).objects.filter(pk=self.pk).first()
        if (
            old
            and old.accepted_at
            and any(
                getattr(self, f) != getattr(old, f)
                for f in ("contribution_id", "task_id", "stage_id", "required")
            )
        ):
            raise ValidationError(gettext("An accepted delivery keeps its ties; register another delivery."))
