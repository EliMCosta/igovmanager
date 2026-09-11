"""Management portfolios, programs and their executive records."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from core.models import TimeStampedUUIDModel

STATUSES = [
    (v, label)
    for v, label in (
        ("PLANNED", "Planejado"),
        ("ACTIVE", "Ativo"),
        ("PAUSED", "Pausado"),
        ("COMPLETED", "Concluído"),
        ("CANCELLED", "Cancelado"),
    )
]


class ManagementGroup(TimeStampedUUIDModel):
    code = models.CharField("Código", max_length=40, unique=True)
    title = models.CharField("Nome", max_length=220)
    description = models.TextField("Descrição")
    objective = models.TextField("Objetivo")
    unit = models.ForeignKey(
        "core.OrganizationUnit", verbose_name="Unidade", on_delete=models.PROTECT, null=True, blank=True
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="Responsável",
        on_delete=models.PROTECT,
        related_name="managed_%(class)ss",
    )
    planned_start = models.DateField("Início planejado")
    planned_end = models.DateField("Término planejado")
    status = models.CharField("Situação", max_length=12, choices=STATUSES, default="PLANNED")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_%(class)ss"
    )

    class Meta:
        abstract = True
        ordering = ["code"]
        constraints = [
            models.CheckConstraint(
                condition=Q(planned_end__gte=models.F("planned_start")), name="%(class)s_date_order"
            )
        ]

    def __str__(self):
        return f"{self.code} — {self.title}"

    def clean(self):
        self.code = self.code.strip().upper()
        if self.planned_start and self.planned_end and self.planned_end < self.planned_start:
            raise ValidationError({"planned_end": "O término deve ser posterior ou igual ao início."})

    def delete(self, *args, **kwargs):
        raise ValidationError("Encerre o registro; o histórico deve ser preservado.")


class Program(ManagementGroup):
    pass


class ManagementPortfolio(ManagementGroup):
    title = models.CharField("Nome", max_length=255)
    planning_plan = models.OneToOneField(
        "governance.ICTPlan",
        verbose_name="PDTI",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_portfolio",
    )

    def clean(self):
        super().clean()
        if self.planning_plan_id and self.planning_plan.kind not in {"PDTI", "CONSOLIDATED"}:
            raise ValidationError({"planning_plan": "Associe um PDTI ou plano PETI/PDTI consolidado."})


class ManagementMembership(TimeStampedUUIDModel):
    portfolio = models.ForeignKey(
        ManagementPortfolio, on_delete=models.PROTECT, null=True, blank=True, related_name="memberships"
    )
    program = models.ForeignKey(
        Program, on_delete=models.PROTECT, null=True, blank=True, related_name="memberships"
    )
    project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, null=True, blank=True, related_name="management_memberships"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(portfolio__isnull=False, program__isnull=False, project__isnull=True)
                    | Q(portfolio__isnull=False, program__isnull=True, project__isnull=False)
                    | Q(portfolio__isnull=True, program__isnull=False, project__isnull=False)
                ),
                name="ppm_membership_pair",
            ),
            models.UniqueConstraint(
                fields=["portfolio", "program"],
                condition=Q(project__isnull=True),
                name="ppm_portfolio_program_unique",
            ),
            models.UniqueConstraint(
                fields=["portfolio", "project"],
                condition=Q(program__isnull=True),
                name="ppm_portfolio_project_unique",
            ),
            models.UniqueConstraint(
                fields=["program", "project"],
                condition=Q(portfolio__isnull=True),
                name="ppm_program_project_unique",
            ),
        ]

    @property
    def parent(self):
        return self.portfolio or self.program

    @property
    def child(self):
        return self.project or self.program


class ManagementRelation(TimeStampedUUIDModel):
    kind = models.CharField(
        "Relação", max_length=10, choices=[("RELATED", "Relacionado a"), ("DEPENDS", "Depende de")]
    )
    source_project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_out",
    )
    source_program = models.ForeignKey(
        Program, on_delete=models.PROTECT, null=True, blank=True, related_name="management_relations_out"
    )
    target_project = models.ForeignKey(
        "work.Project",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="management_relations_in",
    )
    target_program = models.ForeignKey(
        Program, on_delete=models.PROTECT, null=True, blank=True, related_name="management_relations_in"
    )
    justification = models.TextField("Justificativa")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(source_project__isnull=False, source_program__isnull=True)
                    | Q(source_project__isnull=True, source_program__isnull=False)
                ),
                name="ppm_relation_source",
            ),
            models.CheckConstraint(
                condition=(
                    Q(target_project__isnull=False, target_program__isnull=True)
                    | Q(target_project__isnull=True, target_program__isnull=False)
                ),
                name="ppm_relation_target",
            ),
            *[
                models.UniqueConstraint(
                    fields=[f"source_{left}", f"target_{right}", "kind"], name=f"ppm_relation_{left}_{right}"
                )
                for left in ("project", "program")
                for right in ("project", "program")
            ],
        ]

    @property
    def source(self):
        return self.source_project or self.source_program

    @property
    def target(self):
        return self.target_project or self.target_program


class ExecutiveReport(TimeStampedUUIDModel):
    project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, null=True, blank=True, related_name="executive_reports"
    )
    program = models.ForeignKey(
        Program, on_delete=models.PROTECT, null=True, blank=True, related_name="executive_reports"
    )
    portfolio = models.ForeignKey(
        ManagementPortfolio, on_delete=models.PROTECT, null=True, blank=True, related_name="executive_reports"
    )
    comment = models.TextField("Comentário")
    health = models.CharField(
        "Avaliação do gestor",
        max_length=12,
        choices=[("ON_TRACK", "Em dia"), ("ATTENTION", "Atenção"), ("CRITICAL", "Crítico")],
    )
    next_steps = models.TextField("Próximos passos", blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(project__isnull=False, program__isnull=True, portfolio__isnull=True)
                    | Q(project__isnull=True, program__isnull=False, portfolio__isnull=True)
                    | Q(project__isnull=True, program__isnull=True, portfolio__isnull=False)
                ),
                name="ppm_report_subject",
            )
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Publique um novo informe para corrigir o anterior.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Informes são históricos e não podem ser excluídos.")
