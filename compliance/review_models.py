from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext, gettext_lazy

from core.models import TimeStampedUUIDModel
from core.semver import BusinessVersionMixin, version_field
from core.semver import constraints as semver_constraints


class ControlTestRevision(BusinessVersionMixin, TimeStampedUUIDModel):
    semver = version_field()
    semver_scope = ("test_id",)

    test = models.ForeignKey(
        "compliance.ControlTest",
        on_delete=models.PROTECT,
        related_name="revisions",
        verbose_name=gettext_lazy("Test"),
    )
    version = models.PositiveIntegerField(verbose_name=gettext_lazy("GLPI Version"))
    name = models.CharField(max_length=240, verbose_name=gettext_lazy("Name"))
    objective = models.TextField(verbose_name=gettext_lazy("Objective"))
    procedure = models.TextField(verbose_name=gettext_lazy("Procedure"))
    expected_result = models.TextField(verbose_name=gettext_lazy("Expected result"))
    state = models.CharField(
        max_length=12,
        choices=[
            ("LEGACY", gettext_lazy("Prior to revision flow")),
            ("DRAFT", gettext_lazy("Draft")),
            ("REVIEW", gettext_lazy("In revision")),
            ("RETURNED", gettext_lazy("Returned")),
            ("APPROVED", gettext_lazy("Approved")),
        ],
        default="DRAFT",
        verbose_name=gettext_lazy("Status"),
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="authored_control_tests",
        verbose_name=gettext_lazy("Author"),
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        related_name="reviewed_control_tests",
        verbose_name=gettext_lazy("Reviewer"),
    )
    approved_at = models.DateTimeField(null=True, verbose_name=gettext_lazy("Approved at"))
    notes = models.TextField(blank=True, verbose_name=gettext_lazy("Notes"))

    class Meta:
        verbose_name = gettext_lazy("Control test revision")
        verbose_name_plural = gettext_lazy("Control test revisions")
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["test", "version"], name="unique_control_test_revision")
        ] + semver_constraints("controltest", ["test"])

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.state in {"APPROVED", "LEGACY"}:
                raise ValidationError(gettext("The published revision is immutable; create a new revision."))
            if old.state == "REVIEW" and any(
                getattr(old, f) != getattr(self, f)
                for f in (
                    "name",
                    "objective",
                    "procedure",
                    "expected_result",
                    "test_id",
                    "author_id",
                    "reviewer_id",
                    "version",
                )
            ):
                raise ValidationError(gettext("The procedure submitted is immutable."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Preserve procedure history."))


class FindingDisposition(TimeStampedUUIDModel):
    finding = models.OneToOneField(
        "compliance.ComplianceFinding",
        on_delete=models.PROTECT,
        related_name="disposition",
        verbose_name=gettext_lazy("Finding"),
    )
    decision = models.CharField(
        max_length=12,
        choices=[
            ("PENDING", gettext_lazy("Analyze need for adjustment")),
            ("CORRECT", gettext_lazy("Correct execution")),
            ("REPLAN", gettext_lazy("Review Planning")),
            ("KEEP", gettext_lazy("Keep Planning")),
        ],
        default="PENDING",
        verbose_name=gettext_lazy("Decision"),
    )
    rationale = models.TextField(blank=True, verbose_name=gettext_lazy("Reason"))
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, verbose_name=gettext_lazy("Decided by")
    )
    action = models.ForeignKey(
        "compliance.FindingAction",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Plan action"),
    )
    baseline = models.ForeignKey(
        "compliance.BaselineRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Baseline"),
    )
    task = models.OneToOneField(
        "work.Task", on_delete=models.PROTECT, null=True, blank=True, verbose_name=gettext_lazy("Task")
    )

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk).exclude(decision="PENDING").exists()
        ):
            raise ValidationError(gettext("The registered destination is immutable."))
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Finding disposition")
        verbose_name_plural = gettext_lazy("Finding dispositions")
