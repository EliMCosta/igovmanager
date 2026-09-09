"""Institutional risk management and periodic internal reporting."""

import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from core.models import TimeStampedUUIDModel


def grc_upload(instance, filename):
    return f"grc/{instance.pk}/{uuid.uuid4()}{Path(filename).suffix.lower()}"


class RiskManagementProgram(TimeStampedUUIDModel):
    code = models.CharField(max_length=40, unique=True, default="RISCOS-TI")
    name = models.CharField(max_length=220, default="Programa Institucional de Gestão de Riscos de TI")

    def __str__(self):
        return self.name


class RiskInstitutionalOrigin(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        "governance.GovernanceRisk", on_delete=models.PROTECT, related_name="institutional_origins"
    )
    finding = models.ForeignKey(
        "compliance.ComplianceFinding", on_delete=models.PROTECT, related_name="institutional_origins"
    )
    confirmed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["risk", "finding"], name="unique_institutional_risk_origin")
        ]


class RiskTreatmentReferral(TimeStampedUUIDModel):
    risk = models.ForeignKey("governance.GovernanceRisk", on_delete=models.PROTECT, related_name="referrals")
    authority = models.CharField("Instância destinatária", max_length=220)
    reference = models.CharField("Protocolo", max_length=120)
    sent_on = models.DateField("Data do envio", default=timezone.localdate)
    expected_on = models.DateField("Retorno esperado")
    sent_document = models.FileField("Documento enviado (PDF)", upload_to=grc_upload, blank=True)
    sent_document_name = models.CharField(max_length=255, blank=True)
    sent_sha256 = models.CharField(max_length=64, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    treatment_snapshot = models.JSONField(default=dict, editable=False)
    treatment_hash = models.CharField(max_length=64, editable=False)
    outcome = models.CharField(
        max_length=12,
        default="PENDING",
        choices=[
            ("PENDING", "Aguardando retorno externo"),
            ("APPROVED", "Aprovado"),
            ("RETURNED", "Devolvido para ajustes"),
            ("REJECTED", "Rejeitado"),
        ],
    )
    decided_on = models.DateField("Data da decisão", null=True, blank=True)
    notes = models.TextField("Orientação recebida", blank=True)
    document = models.FileField("Documento PDF", upload_to=grc_upload, blank=True)
    document_name = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="recorded_risk_returns"
    )

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.outcome != "PENDING":
                raise ValidationError("O retorno registrado é imutável. Registre novo encaminhamento.")
            for field in (
                "risk_id",
                "authority",
                "reference",
                "sent_on",
                "sent_document",
                "sent_document_name",
                "sent_sha256",
                "treatment_hash",
                "treatment_snapshot",
                "recorded_by_id",
            ):
                if getattr(old, field) != getattr(self, field):
                    raise ValidationError("O encaminhamento enviado é imutável.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve o histórico de encaminhamentos.")


class RiskTreatmentAction(TimeStampedUUIDModel):
    risk = models.ForeignKey(
        "governance.GovernanceRisk", on_delete=models.PROTECT, related_name="treatment_actions"
    )
    task = models.OneToOneField("work.Task", on_delete=models.PROTECT, related_name="risk_treatment_action")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class GRCReportProfile(TimeStampedUUIDModel):
    program = models.ForeignKey(
        RiskManagementProgram, on_delete=models.PROTECT, null=True, blank=True, related_name="report_profiles"
    )
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT, null=True, blank=True)
    kind = models.CharField(
        max_length=16,
        choices=[("RISKS", "Gestão institucional de riscos"), ("PERFORMANCE", "Conformidade e desempenho")],
        default="RISKS",
    )
    name = models.CharField("Nome do modelo", max_length=220)
    cadence = models.CharField(
        "Periodicidade",
        max_length=12,
        choices=[("MONTHLY", "Mensal"), ("QUARTERLY", "Trimestral"), ("ANNUAL", "Anual")],
        default="QUARTERLY",
    )
    recipients = models.CharField("Destinatários institucionais", max_length=500, default="DIGER")
    columns = models.JSONField(default=list)
    filters = models.JSONField(default=dict, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class GRCReport(TimeStampedUUIDModel):
    program = models.ForeignKey(
        RiskManagementProgram, on_delete=models.PROTECT, null=True, blank=True, related_name="reports"
    )
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT, null=True, blank=True)
    profile = models.ForeignKey(GRCReportProfile, on_delete=models.PROTECT, null=True, blank=True)
    kind = models.CharField(
        max_length=16, choices=GRCReportProfile._meta.get_field("kind").choices, default="RISKS"
    )
    cadence = models.CharField(
        max_length=12, choices=GRCReportProfile._meta.get_field("cadence").choices, default="QUARTERLY"
    )
    period_start = models.DateField("Início do período")
    period_end = models.DateField("Fim do período")
    as_of = models.DateField("Data-base", default=timezone.localdate)
    due_date = models.DateField("Prazo de preparação")
    recipients = models.CharField("Destinatários", max_length=500, default="DIGER")
    columns = models.JSONField(default=list)
    filters = models.JSONField(default=dict, blank=True)
    layout = models.CharField(
        max_length=12,
        choices=[("AUTO", "Automático"), ("TABLE", "Tabela paisagem"), ("CARDS", "Fichas")],
        default="AUTO",
    )
    state = models.CharField(
        max_length=12,
        choices=[
            ("DRAFT", "Rascunho"),
            ("REVIEW", "Em revisão"),
            ("RETURNED", "Devolvido"),
            ("VALIDATED", "Validado"),
        ],
        default="DRAFT",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="grc_reports"
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="grc_report_reviews",
    )
    review_notes = models.TextField(blank=True)
    snapshot = models.JSONField(default=dict, blank=True, editable=False)
    content_hash = models.CharField(max_length=64, blank=True, editable=False)
    validated_at = models.DateTimeField(null=True, editable=False)
    predecessor = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    csv_file = models.FileField(upload_to=grc_upload, blank=True)
    pdf_file = models.FileField(upload_to=grc_upload, blank=True)
    generation_state = models.CharField(max_length=12, default="PENDING")
    error = models.TextField(blank=True)
    file_hashes = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-period_end", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["profile", "period_start", "version"], name="unique_scheduled_grc_report"
            )
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.state in {"REVIEW", "VALIDATED"}:
                fields = (
                    "program_id",
                    "profile_id",
                    "predecessor_id",
                    "due_date",
                    "unit_id",
                    "kind",
                    "cadence",
                    "period_start",
                    "period_end",
                    "as_of",
                    "recipients",
                    "columns",
                    "filters",
                    "layout",
                    "snapshot",
                    "content_hash",
                    "created_by_id",
                    "reviewer_id",
                    "version",
                )
                if any(getattr(old, f) != getattr(self, f) for f in fields):
                    raise ValidationError("O conteúdo submetido é imutável; devolva ou crie nova versão.")
            if old.state == "VALIDATED" and any(
                getattr(old, field) != getattr(self, field)
                for field in ("state", "review_notes", "validated_at")
            ):
                raise ValidationError("Relatório validado é imutável.")
            if old.generation_state == "READY" and any(
                getattr(old, field) != getattr(self, field)
                for field in ("pdf_file", "csv_file", "file_hashes", "generation_state")
            ):
                raise ValidationError("Os arquivos validados são imutáveis; crie nova versão.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve o histórico dos relatórios.")


class GRCReportCorrespondence(TimeStampedUUIDModel):
    report = models.ForeignKey(GRCReport, on_delete=models.PROTECT, related_name="correspondence")
    direction = models.CharField(max_length=8, choices=[("SENT", "Envio"), ("RECEIVED", "Retorno")])
    authority = models.CharField("Instância", max_length=220)
    reference = models.CharField("Protocolo", max_length=120)
    occurred_on = models.DateField("Data", default=timezone.localdate)
    notes = models.TextField("Orientações", blank=True)
    document = models.FileField(upload_to=grc_upload, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    task = models.ForeignKey("work.Task", on_delete=models.PROTECT, null=True, blank=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Correspondência registrada é imutável.")
        super().save(*args, **kwargs)
