"""Planning commitments and their periodic management review."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from core.models import TimeStampedUUIDModel
from governance.models import ICTPlanRevisionContent, PlanningMonitoringPeriod


class PlanningAnnex(ICTPlanRevisionContent):
    title = models.CharField("Título", max_length=220)
    purpose = models.TextField("Finalidade")

    def __str__(self):
        return self.title

    def clean(self):
        if self.pk:
            excluded = {"PUBLIC": [], "INTERNAL": ["PUBLIC"], "RESTRICTED": ["PUBLIC", "INTERNAL"]}[
                self.visibility
            ]
            if self.actions.filter(visibility__in=excluded).exists():
                raise ValidationError(
                    {"visibility": "Ajuste a visibilidade das ações antes de restringir o anexo."}
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class PlanningManagementCommitment(ICTPlanRevisionContent):
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="management_commitments",
        verbose_name="Ação planejada",
    )
    baseline = models.ForeignKey(
        "compliance.BaselineRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_commitments",
        verbose_name="Linha de base de controles",
    )
    continuity_plan = models.ForeignKey(
        "governance.ContinuityPlan",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_commitments",
        verbose_name="Plano de continuidade",
    )
    scope = models.TextField("Escopo")
    expected_result = models.TextField("Resultado esperado")
    verification_method = models.TextField("Como avaliar o resultado")
    resources = models.TextField("Recursos ou justificativa de dispensa")

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(baseline__isnull=False, continuity_plan__isnull=True)
                    | models.Q(baseline__isnull=True, continuity_plan__isnull=False)
                ),
                name="planning_commitment_one_target",
            ),
            models.UniqueConstraint(
                fields=["plan_revision", "baseline"], name="planning_commitment_baseline_unique"
            ),
            models.UniqueConstraint(
                fields=["plan_revision", "continuity_plan"], name="planning_commitment_continuity_unique"
            ),
        ]

    def clean(self):
        if bool(self.baseline_id) == bool(self.continuity_plan_id):
            raise ValidationError("Selecione uma linha de base ou um plano de continuidade.")
        if not self.plan_revision_id or not self.action_id:
            return
        if self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": "A ação deve pertencer à mesma revisão."})
        if self.plan_revision.plan.kind == "PETI":
            raise ValidationError("Compromissos de execução pertencem ao PDTI ou plano consolidado.")
        unit_id = self.baseline.program.unit_id if self.baseline_id else self.continuity_plan.unit_id
        cycle = self.plan_revision.plan.cycle
        if cycle.scope != "INSTITUTIONAL" and (
            unit_id is None or not cycle.covered_units.filter(pk=unit_id).exists()
        ):
            raise ValidationError("O compromisso está fora da abrangência do ciclo.")
        if self.visibility == "PUBLIC":
            raise ValidationError(
                {"visibility": "O detalhamento de controles e continuidade deve ser interno ou restrito."}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.action.code} — {self.baseline or self.continuity_plan}"


class PlanningExecutionAuthorization(TimeStampedUUIDModel):
    action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="execution_authorizations"
    )
    justification = models.TextField("Justificativa da urgência")
    scope = models.TextField("Escopo autorizado")
    regularize_by = models.DateField("Regularizar até")
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="requested_planning_authorizations"
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="recorded_planning_authorizations",
    )
    reference = models.CharField("Referência da deliberação", max_length=180, blank=True)
    evidence_url = models.URLField("Evidência da deliberação", blank=True)
    decided_at = models.DateTimeField(null=True, blank=True, editable=False)
    snapshot = models.JSONField(default=dict, editable=False)
    decision = models.CharField(
        max_length=12,
        choices=[("PENDING", "Pendente"), ("APPROVED", "Autorizado"), ("REJECTED", "Recusado")],
        default="PENDING",
        editable=False,
    )

    def clean(self):
        if self.recorded_by_id and self.recorded_by_id == self.requested_by_id:
            raise ValidationError("O registrador deve ser diferente do solicitante.")
        if self._state.adding and self.regularize_by and self.regularize_by < timezone.localdate():
            raise ValidationError({"regularize_by": "O prazo de regularização já venceu."})

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk).exclude(decision="PENDING").exists()
        ):
            raise ValidationError("Autorizações deliberadas são imutáveis.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve o histórico das autorizações.")


class PlanningManagementReview(TimeStampedUUIDModel):
    period = models.ForeignKey(
        "governance.PlanningMonitoringPeriod", on_delete=models.PROTECT, related_name="management_reviews"
    )
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="management_reviews",
        verbose_name="Ação planejada",
    )
    analysis = models.TextField("Análise dos resultados e evidências")
    has_deviation = models.BooleanField("Há desvio", default=False)
    disposition = models.CharField(
        "Decisão",
        max_length=12,
        blank=True,
        choices=[
            ("KEEP", "Manter"),
            ("CORRECT", "Corrigir"),
            ("REPLAN", "Replanejar"),
            ("CLOSE", "Encerrar"),
        ],
    )
    rationale = models.TextField("Justificativa da decisão", blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["period", "action"], name="planning_management_review_unique")
        ]

    def clean(self):
        if self.period_id and self.action_id and self.period.plan_revision_id != self.action.plan_revision_id:
            raise ValidationError("A ação deve pertencer à revisão acompanhada.")

    @transaction.atomic
    def save(self, *args, **kwargs):
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.period_id)
        if period.state not in {"OPEN", "RETURNED"}:
            raise ValidationError("A análise só pode ser alterada em período aberto ou devolvido.")
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.period_id)
        if period.state not in {"OPEN", "RETURNED"}:
            raise ValidationError("A análise deste período é imutável.")
        return super().delete(*args, **kwargs)


class PlanningImprovement(TimeStampedUUIDModel):
    review = models.ForeignKey(
        PlanningManagementReview, on_delete=models.PROTECT, related_name="improvements"
    )
    description = models.TextField("Correção ou proposta de melhoria")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_improvements",
        verbose_name="Responsável",
    )
    due_date = models.DateField("Prazo")
    task = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_improvements",
        verbose_name="Tarefa de execução",
    )
    verification = models.TextField("Verificação do resultado", blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="verified_planning_improvements",
        editable=False,
    )
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)

    def clean(self):
        if self.owner_id and not self.owner.is_active:
            raise ValidationError({"owner": "Selecione um responsável ativo."})
        if self.task_id and self.review_id:
            cycle = self.review.period.plan_revision.plan.cycle
            if (
                cycle.scope != "INSTITUTIONAL"
                and not cycle.covered_units.filter(pk=self.task.unit_id).exists()
            ):
                raise ValidationError({"task": "A tarefa está fora da abrangência do ciclo."})
        if self.completed_at and (not self.verification.strip() or not self.verified_by_id):
            raise ValidationError("A conclusão exige verificação do resultado.")

    @transaction.atomic
    def save(self, *args, **kwargs):
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.review.period_id)
        previous = type(self).objects.filter(pk=self.pk).first() if not self._state.adding else None
        if period.state not in {"OPEN", "RETURNED"}:
            frozen = ("review_id", "description", "owner_id", "due_date")
            if period.state == "REVIEW":
                frozen += ("task_id",)
            if previous is None or any(getattr(previous, f) != getattr(self, f) for f in frozen):
                raise ValidationError(
                    "A destinação submetida é imutável; registre nova deliberação para replanejar."
                )
        if previous and previous.completed_at:
            raise ValidationError("A verificação concluída é imutável.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve o histórico das melhorias.")


class PlanningImprovementProposal(ICTPlanRevisionContent):
    improvement = models.ForeignKey(
        PlanningImprovement,
        on_delete=models.PROTECT,
        related_name="planning_proposals",
        verbose_name="Melhoria de origem",
    )
    description = models.TextField("Proposta recebida")
    disposition = models.CharField(
        "Destinação",
        max_length=12,
        choices=[
            ("PENDING", "Reavaliar"),
            ("INCLUDE", "Incluir no plano"),
            ("DEFER", "Adiar"),
            ("DISMISS", "Não incluir"),
        ],
        default="PENDING",
    )
    rationale = models.TextField("Justificativa", blank=True)
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="improvement_proposals",
        verbose_name="Ação que atenderá a melhoria",
    )

    def clean(self):
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError("A ação deve pertencer à mesma revisão.")
        if (
            self.improvement_id
            and self.plan_revision_id
            and self.improvement.review.period.plan_revision.plan_id != self.plan_revision.plan_id
        ):
            raise ValidationError("A melhoria deve pertencer ao mesmo plano.")
        if self.disposition == "INCLUDE" and not self.action_id:
            raise ValidationError({"action": "Indique a ação que atenderá a melhoria."})
        if self.disposition != "PENDING" and not self.rationale.strip():
            raise ValidationError({"rationale": "Justifique a destinação da proposta."})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Preserve a proposta de melhoria e registre sua destinação com justificativa.")

    def __str__(self):
        return self.description
