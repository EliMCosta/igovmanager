from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from core.models import TimeStampedUUIDModel


class ControlTestRevision(TimeStampedUUIDModel):
    test = models.ForeignKey("compliance.ControlTest", on_delete=models.PROTECT, related_name="revisions")
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=240)
    objective = models.TextField()
    procedure = models.TextField()
    expected_result = models.TextField()
    state = models.CharField(
        max_length=12,
        choices=[
            ("LEGACY", "Anterior ao fluxo de revisão"),
            ("DRAFT", "Rascunho"),
            ("REVIEW", "Em revisão"),
            ("RETURNED", "Devolvido"),
            ("APPROVED", "Aprovado"),
        ],
        default="DRAFT",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="authored_control_tests"
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="reviewed_control_tests"
    )
    approved_at = models.DateTimeField(null=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["test", "version"], name="unique_control_test_revision")
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.state in {"APPROVED", "LEGACY"}:
                raise ValidationError("A revisão publicada é imutável; crie nova revisão.")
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
                raise ValidationError("O procedimento submetido é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve o histórico de procedimentos.")


class FindingDisposition(TimeStampedUUIDModel):
    finding = models.OneToOneField(
        "compliance.ComplianceFinding", on_delete=models.PROTECT, related_name="disposition"
    )
    decision = models.CharField(
        max_length=12,
        choices=[
            ("PENDING", "Analisar necessidade de ajuste"),
            ("CORRECT", "Corrigir execução"),
            ("REPLAN", "Revisar planejamento"),
            ("KEEP", "Manter planejamento"),
        ],
        default="PENDING",
    )
    rationale = models.TextField(blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    action = models.ForeignKey("compliance.FindingAction", on_delete=models.PROTECT, null=True, blank=True)
    baseline = models.ForeignKey(
        "compliance.BaselineRevision", on_delete=models.PROTECT, null=True, blank=True
    )
    task = models.OneToOneField("work.Task", on_delete=models.PROTECT, null=True, blank=True)

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk).exclude(decision="PENDING").exists()
        ):
            raise ValidationError("A destinação registrada é imutável.")
        super().save(*args, **kwargs)
