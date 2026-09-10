"""Project planning, measurable outcomes and management records."""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from core.models import TimeStampedUUIDModel


class CalendarException(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="calendar_exceptions")
    date = models.DateField("Data")
    working = models.BooleanField("Dia de trabalho", default=False)
    label = models.CharField("Descrição", max_length=160)

    class Meta:
        ordering = ["date"]
        constraints = [models.UniqueConstraint(fields=["project", "date"], name="work_calendar_date_unique")]


class TaskDependency(TimeStampedUUIDModel):
    class Type(models.TextChoices):
        FS = "FS", "Término → início"
        SS = "SS", "Início → início"
        FF = "FF", "Término → término"
        SF = "SF", "Início → término"

    dependency_type = models.CharField("Tipo", max_length=2, choices=Type.choices, default=Type.FS)

    predecessor = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="outgoing_dependencies",
        verbose_name="Predecessora",
    )
    successor = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, related_name="incoming_dependencies", verbose_name="Sucessora"
    )
    lag = models.PositiveIntegerField("Intervalo (dias úteis)", default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["predecessor", "successor", "dependency_type"], name="work_dependency_type_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(dependency_type__in=["FS", "SS", "FF", "SF"]),
                name="work_dependency_valid_type",
            ),
            models.CheckConstraint(
                condition=~models.Q(predecessor=models.F("successor")), name="work_dependency_not_self"
            ),
        ]

    def clean(self):
        from .project_services import validate_dependency

        validate_dependency(self)


class ScheduleBaseline(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="schedule_baselines")
    title = models.CharField("Título", max_length=160)
    justification = models.TextField("Justificativa")
    snapshot = models.JSONField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Linhas de base são imutáveis.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Linhas de base são imutáveis.")


class OKRCycle(TimeStampedUUIDModel):
    class State(models.TextChoices):
        DRAFT = "DRAFT", "Rascunho"
        ACTIVE = "ACTIVE", "Ativo"
        CLOSED = "CLOSED", "Encerrado"

    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="okr_cycles")
    title = models.CharField("Ciclo", max_length=160)
    start_date = models.DateField("Início")
    end_date = models.DateField("Término")
    state = models.CharField(max_length=10, choices=State.choices, default=State.DRAFT)
    final_assessment = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-start_date", "title"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gte=models.F("start_date")), name="work_okr_cycle_dates"
            )
        ]

    def __str__(self):
        return self.title

    def clean(self):
        if self.project.approach == "TRADITIONAL":
            raise ValidationError("Selecione a abordagem Tradicional + OKR ou SCRUM/Ágil no projeto.")
        if (
            self.start_date
            and self.end_date
            and not (
                self.project.planned_start <= self.start_date <= self.end_date <= self.project.planned_end
            )
        ):
            raise ValidationError("O ciclo deve estar dentro do período do projeto.")


class OKRObjective(TimeStampedUUIDModel):
    cycle = models.ForeignKey(
        OKRCycle, on_delete=models.PROTECT, related_name="objectives", verbose_name="Ciclo"
    )
    title = models.CharField("Objetivo", max_length=220)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Responsável")
    original = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="copies"
    )

    def __str__(self):
        return self.title

    def clean(self):
        validate_owner(self.cycle.project, self.owner_id)

    @property
    def progress(self):
        values = [result.progress for result in self.key_results.all()]
        return round(sum(value or 0 for value in values) / len(values), 2) if values else None

    @property
    def measurement_coverage(self):
        results = list(self.key_results.all())
        return round(sum(r.progress is not None for r in results) * 100 / len(results)) if results else 0


def validate_owner(project, owner_id):
    if not project.memberships.filter(user_id=owner_id, user__is_active=True).exists():
        raise ValidationError("O responsável deve ser um membro ativo do projeto.")


class KeyResult(TimeStampedUUIDModel):
    class Direction(models.TextChoices):
        INCREASE = "INCREASE", "Aumentar"
        DECREASE = "DECREASE", "Reduzir"

    objective = models.ForeignKey(
        OKRObjective, on_delete=models.PROTECT, related_name="key_results", verbose_name="Objetivo"
    )
    title = models.CharField("Resultado-chave", max_length=220)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name="Responsável")
    unit_of_measure = models.ForeignKey(
        "governance.ReferenceValue",
        on_delete=models.PROTECT,
        verbose_name="Unidade de medida",
        limit_choices_to={"kind": "INDICATOR_UNIT"},
    )
    initial_value = models.DecimalField("Valor inicial", max_digits=20, decimal_places=4)
    target_value = models.DecimalField("Meta", max_digits=20, decimal_places=4)
    direction = models.CharField("Direção", max_length=10, choices=Direction.choices)
    due_date = models.DateField("Prazo")
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Indicador de referência",
    )

    def __str__(self):
        return self.title

    def clean(self):
        cycle = self.objective.cycle
        validate_owner(cycle.project, self.owner_id)
        if self.initial_value is not None and self.target_value is not None:
            difference = self.target_value - self.initial_value
            if difference == 0 or (difference > 0) != (self.direction == self.Direction.INCREASE):
                raise ValidationError("A meta deve diferir do valor inicial na direção escolhida.")
        if self.due_date and not cycle.start_date <= self.due_date <= cycle.end_date:
            raise ValidationError("O prazo deve estar dentro do ciclo.")

    @property
    def progress(self):
        cached = getattr(self, "_prefetched_objects_cache", {}).get("checkins")
        checkin = (
            max(cached, key=lambda row: (row.date, row.created_at, str(row.pk)), default=None)
            if cached is not None
            else self.checkins.order_by("-date", "-created_at", "-pk").first()
        )
        if checkin is None:
            return None
        value = (checkin.value - self.initial_value) * 100 / (self.target_value - self.initial_value)
        return round(max(Decimal(0), min(Decimal(100), value)), 2)


class OKRCheckIn(TimeStampedUUIDModel):
    key_result = models.ForeignKey(
        KeyResult, on_delete=models.PROTECT, related_name="checkins", verbose_name="Resultado-chave"
    )
    date = models.DateField("Data", default=timezone.localdate)
    value = models.DecimalField("Valor observado", max_digits=20, decimal_places=4)
    comment = models.TextField("Comentário")
    evidence_reference = models.CharField("Referência da evidência", max_length=500, blank=True)
    attachment = models.ForeignKey(
        "work.TaskAttachment", on_delete=models.PROTECT, null=True, blank=True, verbose_name="Anexo da tarefa"
    )
    corrects = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="correction",
        verbose_name="Corrige registro",
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-date", "-created_at"]

    def clean(self):
        cycle = self.key_result.objective.cycle
        if cycle.state != OKRCycle.State.ACTIVE:
            raise ValidationError("Check-ins exigem ciclo ativo.")
        if not cycle.start_date <= self.date <= min(timezone.localdate(), cycle.end_date):
            raise ValidationError("A data deve pertencer ao ciclo e não pode ser futura.")
        if not (self.evidence_reference.strip() or self.attachment_id):
            raise ValidationError("Informe uma referência ou anexo como evidência.")
        if self.attachment_id and (
            not self.attachment.available or self.attachment.task.project_id != cycle.project_id
        ):
            raise ValidationError("O anexo deve estar disponível e pertencer ao projeto.")
        if self.corrects_id and (
            self.corrects.key_result_id != self.key_result_id or self.corrects.date != self.date
        ):
            raise ValidationError("A correção deve ter o mesmo resultado-chave e data do registro original.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Registre uma correção; check-ins são imutáveis.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Check-ins são imutáveis.")


class KRContribution(TimeStampedUUIDModel):
    key_result = models.ForeignKey(
        KeyResult, on_delete=models.PROTECT, related_name="contributions", verbose_name="Resultado-chave"
    )
    task = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        related_name="okr_contributions",
        verbose_name="Atividade / entrega",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["key_result", "task"], name="work_kr_contribution_unique")
        ]

    def clean(self):
        if self.task.project_id != self.key_result.objective.cycle.project_id:
            raise ValidationError("A contribuição deve pertencer ao mesmo projeto.")


class ProjectCharter(TimeStampedUUIDModel):
    project = models.OneToOneField("work.Project", on_delete=models.PROTECT, related_name="charter")
    justification = models.TextField("Justificativa")
    scope = models.TextField("Escopo")
    sponsor = models.CharField("Patrocinador", max_length=220)
    success_criteria = models.TextField("Critérios de sucesso")
    acceptance = models.TextField("Aceite de encerramento", blank=True)
    lessons_learned = models.TextField("Lições aprendidas", blank=True)


class ProjectStakeholder(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="stakeholders")
    name = models.CharField("Nome", max_length=220)
    role = models.CharField("Participação", max_length=220)
    expectations = models.TextField("Expectativas")


class ProjectCost(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="costs")
    delivery = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, related_name="costs", verbose_name="Entrega"
    )
    description = models.CharField("Descrição", max_length=220)
    estimated = models.DecimalField(
        "Estimado (R$)", max_digits=20, decimal_places=2, validators=[MinValueValidator(0)]
    )
    actual = models.DecimalField(
        "Realizado (R$)", max_digits=20, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )

    def clean(self):
        if self.delivery.project_id != self.project_id or self.delivery.structure_type != "PACKAGE":
            raise ValidationError("Selecione uma entrega ou um pacote de trabalho deste projeto.")


class ProjectRisk(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="project_risks")
    title = models.CharField("Risco", max_length=220)
    assessment = models.TextField("Avaliação de probabilidade e impacto")
    response = models.TextField("Resposta")
    institutional_risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name="Risco institucional",
    )

    @property
    def owner(self):
        return self.project.manager

    @property
    def owner_id(self):
        return self.project.manager_id


class ProjectChange(TimeStampedUUIDModel):
    project = models.ForeignKey("work.Project", on_delete=models.PROTECT, related_name="change_requests")
    title = models.CharField("Solicitação", max_length=220)
    justification = models.TextField("Justificativa")
    scope_impact = models.TextField("Impacto no escopo")
    schedule_impact = models.TextField("Impacto no prazo")
    cost_impact = models.TextField("Impacto no custo")
    proposed_scope = models.TextField("Novo escopo", blank=True)
    planned_start = models.DateField("Novo início do projeto", null=True, blank=True)
    planned_end = models.DateField("Novo término do projeto", null=True, blank=True)
    cost = models.ForeignKey(
        ProjectCost, on_delete=models.PROTECT, null=True, blank=True, verbose_name="Item de custo"
    )
    proposed_estimated = models.DecimalField(
        "Novo custo estimado (R$)",
        max_digits=20,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    state = models.CharField(
        max_length=12,
        choices=[("PENDING", "Pendente"), ("APPROVED", "Aprovada"), ("REJECTED", "Rejeitada")],
        default="PENDING",
    )
    decision_note = models.TextField(blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="project_change_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="project_change_requests"
    )

    def clean(self):
        if self.cost_id and self.cost.project_id != self.project_id:
            raise ValidationError("O item de custo deve pertencer ao projeto.")
        if bool(self.cost_id) != (self.proposed_estimated is not None):
            raise ValidationError("Informe o item e o novo custo juntos.")
        if not (self.proposed_scope.strip() or self.planned_start or self.planned_end or self.cost_id):
            raise ValidationError("Informe ao menos uma alteração concreta.")
