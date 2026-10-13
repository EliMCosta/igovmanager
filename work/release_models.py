"""Project contributions and explicit release delivery acceptance."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from governance.release_models import ValidatedRecord
from work.models import TaskStructure


class VersionProject(ValidatedRecord):
    version = models.ForeignKey(
        "governance.ItemVersion",
        on_delete=models.PROTECT,
        related_name="project_links",
        verbose_name=gettext_lazy("GLPI version"),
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

    @transaction.atomic
    def save(self, *args, **kwargs):
        from work.catalog_links import lock_catalog_links

        lock_catalog_links()
        result = super().save(*args, **kwargs)
        for field in ("product", "service"):
            target_id = getattr(self.version, field + "_id")
            if target_id:
                getattr(self.project, field + "s").add(target_id)
        return result

    def clean(self):
        previous = type(self).objects.filter(pk=self.pk).first()
        if previous and (previous.version_id != self.version_id or previous.project_id != self.project_id):
            raise ValidationError(
                gettext("The link between project and version is immutable; register another contribution.")
            )


class ProjectReleaseLink(ValidatedRecord):
    contribution = models.ForeignKey(VersionProject, on_delete=models.PROTECT, related_name="release_links")
    item = models.ForeignKey("governance.ReleaseItem", on_delete=models.PROTECT, related_name="project_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["contribution", "item"], name="project_release_link_unique")
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        from governance.services.releases import lock_releases

        lock_releases()
        return super().save(*args, **kwargs)

    def clean(self):
        from governance.release_models import ReleaseItem

        contribution_version = (
            VersionProject.objects.filter(pk=self.contribution_id)
            .values_list("version_id", flat=True)
            .first()
        )
        item_version = (
            ReleaseItem.objects.filter(pk=self.item_id).values_list("version_id", flat=True).first()
        )
        if contribution_version and item_version and contribution_version != item_version:
            raise ValidationError(gettext("Select a release containing the contribution version."))
        old = type(self).objects.filter(pk=self.pk).first()
        if old and (old.contribution_id != self.contribution_id or old.item_id != self.item_id):
            raise ValidationError(gettext("Remove the existing release link before adding another."))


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

    @transaction.atomic
    def save(self, *args, **kwargs):
        from work.catalog_links import ensure_delivery_link, lock_catalog_links

        lock_catalog_links()
        result = super().save(*args, **kwargs)
        ensure_delivery_link(self)
        return result

    def clean(self):
        if not self.task_id or not self.contribution_id:
            return
        if self.task.project_id != self.contribution.project_id or self.task.structure_type not in {
            TaskStructure.PACKAGE,
            TaskStructure.MILESTONE,
        }:
            raise ValidationError(gettext("Select a delivery or milestone of the contributing project."))
        if self.stage_id and not self.stage.items.filter(version=self.contribution.version).exists():
            raise ValidationError(gettext("The delivery version does not integrate the stage."))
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
